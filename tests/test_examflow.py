"""Comprehensive automated test suite for ExamFlow (RBAC, security, allocator, uploads, exports, backup/restore)."""

import base64
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.join(ROOT_DIR, "backend")
sys.path.insert(0, BACKEND_DIR)

# Point DB to an isolated temp file before importing database/server
_TMP_DIR = tempfile.TemporaryDirectory()
os.environ["EXAMFLOW_DB_PATH"] = os.path.join(_TMP_DIR.name, "test_examflow.db")
os.environ["EXAMFLOW_ENABLE_DEMO"] = "true"

import allocator  # noqa: E402
import database  # noqa: E402
import excel_utils  # noqa: E402
import server  # noqa: E402


class ExamFlowIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database.init_db()
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.ExamAllocatorHandler)
        cls.port = cls.httpd.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _req(self, method, path, body=None, token=None):
        url = self.base + path
        data = None
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
                ct = resp.headers.get("Content-Type", "")
                if "application/json" in ct:
                    return resp.status, json.loads(raw.decode("utf-8"))
                return resp.status, raw
        except urllib.error.HTTPError as err:
            raw = err.read()
            try:
                return err.code, json.loads(raw.decode("utf-8"))
            except Exception:
                return err.code, raw

    def _login(self, email, password, role):
        code, res = self._req("POST", "/api/auth/login", {"email": email, "password": password, "role": role})
        self.assertEqual(code, 200, f"Login failed for {email}: {res}")
        return res["token"], res["user"]

    def test_01_security_static_guard_and_pbkdf2(self):
        # PBKDF2 >= 600,000 iterations
        h = database.hash_password("MyPass123!")
        self.assertTrue(h.startswith("pbkdf2_sha256$600000$"))
        self.assertTrue(database.verify_password("MyPass123!", h))
        self.assertFalse(database.verify_password("WrongPass", h))

        # Never serve DB or Python source as static content
        for forbidden in ("/backend/server.py", "/backend/exam_allocator.db", "/../backend/database.py"):
            code, _ = self._req("GET", forbidden)
            self.assertEqual(code, 404)

        # Static frontend loads
        code, html = self._req("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b"ExamFlow", html)

    def test_02_auth_rbac_self_register_rate_limit_and_last_admin(self):
        # Self-registration creates Student ONLY even if role='admin' is sent
        code, reg = self._req(
            "POST",
            "/api/auth/register",
            {"full_name": "Meera Nair", "email": "meera@college.edu", "role": "admin", "student_id": "00999", "password": "password123"},
        )
        self.assertEqual(code, 201)
        self.assertEqual(reg["user"]["role"], "student")
        self.assertEqual(reg["user"]["student_id_approved"], 0)

        # Role mismatch on login is rejected
        code, _ = self._req("POST", "/api/auth/login", {"email": "meera@college.edu", "password": "password123", "role": "admin"})
        self.assertEqual(code, 403)

        # Rate-limit failed logins (5 failures -> 429)
        for _ in range(5):
            c, _ = self._req("POST", "/api/auth/login", {"email": "ratecheck@examflow.edu", "password": "bad"})
            self.assertEqual(c, 401)
        c429, _ = self._req("POST", "/api/auth/login", {"email": "ratecheck@examflow.edu", "password": "bad"})
        self.assertEqual(c429, 429)

        # Logout invalidates token
        code, _ = self._req("POST", "/api/auth/logout", {}, token=reg["token"])
        self.assertEqual(code, 200)
        code, _ = self._req("GET", "/api/auth/me", token=reg["token"])
        self.assertEqual(code, 401)

        # Staff & Student RBAC checks via direct API calls
        admin_tok, admin_user = self._login("admin@examflow.edu", "admin123", "admin")
        staff_tok, _ = self._login("staff@examflow.edu", "staff123", "staff")
        stu_tok, _ = self._login("student@examflow.edu", "student123", "student")

        # Student refused admin/staff routes
        for method, ep, body in (
            ("POST", "/api/students", {"id": "S1", "name": "X", "branch": "CSE"}),
            ("POST", "/api/halls", {"room_number": "R1", "rows": 2, "columns": 2}),
            ("POST", "/api/allocate", {"schedule_id": 1}),
            ("GET", "/api/conflicts", None),
            ("GET", "/api/users", None),
            ("GET", "/api/backup", None),
        ):
            c, _ = self._req(method, ep, body, token=stu_tok)
            self.assertEqual(c, 403, f"Student should be forbidden on {method} {ep}")

        # Staff / Invigilator also has full access (conflicts, halls, backup, users)
        c, _ = self._req("GET", "/api/conflicts", token=staff_tok)
        self.assertEqual(c, 200)
        c, staff_hall = self._req("POST", "/api/halls", {"room_number": "R-STAFF", "rows": 2, "columns": 2}, token=staff_tok)
        self.assertEqual(c, 201)
        c, _ = self._req("DELETE", f"/api/halls/{staff_hall['hall']['id']}", token=staff_tok)
        self.assertEqual(c, 200)
        c, _ = self._req("GET", "/api/backup", token=staff_tok)
        self.assertEqual(c, 200)
        c, _ = self._req("GET", "/api/users", token=staff_tok)
        self.assertEqual(c, 200)

        # Cannot demote or delete the last Admin
        c, _ = self._req("PUT", f"/api/users/{admin_user['id']}", {"role": "staff"}, token=admin_tok)
        self.assertEqual(c, 400)
        c, _ = self._req("DELETE", f"/api/users/{admin_user['id']}", token=admin_tok)
        self.assertEqual(c, 400)

    def test_03_uploads_preview_leading_zeros_unicode_and_errors(self):
        admin_tok, _ = self._login("admin@examflow.edu", "admin123", "admin")

        # Clear students first
        c, _ = self._req("DELETE", "/api/students", token=admin_tok)
        self.assertEqual(c, 200)

        # Valid CSV with leading zeros + Hindi Unicode + header variants
        csv_data = "Roll No,Student Name,Department\n00123,आरव शर्मा,cse\n00124,Diya Patel,ece\n".encode("utf-8")
        b64 = base64.b64encode(csv_data).decode("ascii")
        c, prev = self._req("POST", "/api/students/import/preview", {"filename": "list.csv", "content_base64": b64}, token=admin_tok)
        self.assertEqual(c, 200)
        self.assertFalse(prev["needs_mapping"])
        self.assertEqual(prev["summary"]["new_count"], 2)

        c, comm = self._req("POST", "/api/students/import/commit", {"filename": "list.csv", "content_base64": b64, "duplicate_mode": "skip"}, token=admin_tok)
        self.assertEqual(c, 201)
        self.assertEqual(comm["inserted"], 2)

        c, stu_list = self._req("GET", "/api/students", token=admin_tok)
        ids = {s["id"]: s for s in stu_list["students"]}
        self.assertIn("00123", ids)
        self.assertEqual(ids["00123"]["name"], "आरव शर्मा")
        self.assertEqual(ids["00123"]["branch"], "CSE")

        # Duplicate preview + update mode
        csv_dup = "id,name,branch\n00123,Aarav Updated,CSE\n00125,New Student,ME\n".encode("utf-8")
        b64_dup = base64.b64encode(csv_dup).decode("ascii")
        c, prev_dup = self._req("POST", "/api/students/import/preview", {"filename": "dup.csv", "content_base64": b64_dup}, token=admin_tok)
        self.assertEqual(prev_dup["summary"]["duplicate_count"], 1)
        self.assertEqual(prev_dup["summary"]["new_count"], 1)
        c, comm_up = self._req("POST", "/api/students/import/commit", {"filename": "dup.csv", "content_base64": b64_dup, "duplicate_mode": "update"}, token=admin_tok)
        self.assertEqual(comm_up["inserted"], 1)
        self.assertEqual(comm_up["updated"], 1)

        # Unrecognized columns triggers mapping; strict mode rejects it
        weird_csv = base64.b64encode(b"colA,colB,colC\n1,A,CSE\n").decode("ascii")
        c, prev_map = self._req("POST", "/api/students/import/preview", {"filename": "weird.csv", "content_base64": weird_csv}, token=admin_tok)
        self.assertEqual(c, 200)
        self.assertTrue(prev_map["needs_mapping"])
        c, _ = self._req("POST", "/api/students/import/preview", {"filename": "weird.csv", "content_base64": weird_csv, "strict_columns": True}, token=admin_tok)
        self.assertEqual(c, 400)

        # Empty, corrupt, and wrong extension rejected cleanly
        c, _ = self._req("POST", "/api/students/import/preview", {"filename": "empty.csv", "content_base64": ""}, token=admin_tok)
        self.assertEqual(c, 400)
        c, _ = self._req("POST", "/api/students/import/preview", {"filename": "bad.xlsx", "content_base64": base64.b64encode(b"not-a-zip").decode("ascii")}, token=admin_tok)
        self.assertEqual(c, 400)
        c, _ = self._req("POST", "/api/students/import/preview", {"filename": "malware.exe", "content_base64": base64.b64encode(b"MZ").decode("ascii")}, token=admin_tok)
        self.assertEqual(c, 400)

        # Sample XLSX template works
        c, xlsx_raw = self._req("GET", "/api/students/template.xlsx")
        self.assertEqual(c, 200)
        self.assertTrue(xlsx_raw.startswith(b"PK"))

    def test_04_allocator_strict_rules_edge_cases_and_5000_benchmark(self):
        # 1) Single-branch case: MUST leave seats empty, never break adjacency
        one_branch = [{"id": f"CSE{i:03d}", "name": f"S{i}", "branch": "CSE"} for i in range(12)]
        hall_4x5 = [{"id": 1, "room_number": "Hall-101", "rows": 4, "columns": 5, "total_capacity": 20, "status": "available"}]
        res = allocator.allocate_seats(one_branch, hall_4x5, anti_cheating=True, avoid_diagonal=False)
        self.assertEqual(res["stats"]["adjacency_conflicts"], 0)
        self.assertEqual(res["stats"]["assigned"], 10)  # Max checkerboard in 4x5 = 10
        self.assertEqual(len(res["unassigned"]), 2)
        self.assertIn("anti-cheating", res["unassigned"][0]["reason"].lower())
        self.assertIsNotNone(res["suggestion"])

        # 2) Over-capacity multi-branch case
        many = [{"id": f"S{i}", "name": f"N{i}", "branch": ["CSE", "ECE", "ME", "CIVIL"][i % 4]} for i in range(30)]
        res_cap = allocator.allocate_seats(many, hall_4x5, anti_cheating=True)
        self.assertEqual(res_cap["stats"]["assigned"], 20)
        self.assertEqual(len(res_cap["unassigned"]), 10)

        # 3) 5,000-student performance benchmark (< 3.0s)
        students_5k = [{"id": f"2026B{i % 6}{i:05d}", "name": f"Student {i}", "branch": f"BR{i % 6}"} for i in range(5000)]
        halls_5k = [{"id": h + 1, "room_number": f"Hall-{h + 1:03d}", "rows": 5, "columns": 10, "total_capacity": 50, "status": "available"} for h in range(100)]
        t0 = time.perf_counter()
        res_5k = allocator.allocate_seats(students_5k, halls_5k, anti_cheating=True, avoid_diagonal=True)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 3.0, f"5,000-student allocation took {elapsed:.3f}s (must be < 3s)")
        self.assertEqual(res_5k["stats"]["assigned"], 5000)
        self.assertEqual(res_5k["stats"]["adjacency_conflicts"], 0)
        # Verify zero duplicate students or duplicate seats
        seen_students = {a["student_id"] for a in res_5k["allocations"]}
        seen_seats = {(a["hall_id"], a["row_num"], a["col_num"]) for a in res_5k["allocations"]}
        self.assertEqual(len(seen_students), 5000)
        self.assertEqual(len(seen_seats), 5000)

    def test_05_exports_formula_injection_backup_and_restore(self):
        admin_tok, _ = self._login("admin@examflow.edu", "admin123", "admin")

        # Seed formula-like student name to verify export neutralization
        self._req("DELETE", "/api/students", token=admin_tok)
        self._req("POST", "/api/students", {"id": "F001", "name": "=CMD|' /C calc'!A0", "branch": "CSE"}, token=admin_tok)
        self._req("POST", "/api/students", {"id": "F002", "name": "+SUM(1,2)", "branch": "ECE"}, token=admin_tok)
        self._req("POST", "/api/halls", {"room_number": "Export-Hall", "rows": 2, "columns": 2}, token=admin_tok)
        c, sc = self._req("POST", "/api/schedules", {"exam_date": "2026-12-30", "exam_time": "10:00 AM", "duration_minutes": 120, "subject": "Formula Test", "branch": "All Branches", "exam_type": "Theory"}, token=admin_tok)
        sc_id = sc["schedule"]["id"]

        c, alloc = self._req("POST", "/api/allocate", {"schedule_id": sc_id, "anti_cheating": True}, token=admin_tok)
        self.assertEqual(c, 200)
        self.assertEqual(alloc["stats"]["assigned"], 2)

        # CSV export neutralizes leading '=' and '+'
        c, csv_bytes = self._req("GET", f"/api/allocations/csv?schedule_id={sc_id}&token={admin_tok}")
        self.assertEqual(c, 200)
        csv_text = csv_bytes.decode("utf-8")
        self.assertIn("'=CMD", csv_text)
        self.assertIn("'+SUM", csv_text)

        # XLSX export succeeds and excludes Hall / Room_No column
        c, xlsx_bytes = self._req("GET", f"/api/allocations/xlsx?schedule_id={sc_id}&token={admin_tok}")
        self.assertEqual(c, 200)
        self.assertTrue(xlsx_bytes.startswith(b"PK"))
        xlsx_rows = excel_utils._read_xlsx_rows(xlsx_bytes)
        self.assertEqual(xlsx_rows[0], ["Seat", "Row", "Col", "Student_ID", "Student_Name", "Branch"])
        self.assertNotIn("Room_No", xlsx_rows[0])

        # Backup excludes password hashes & tokens
        c, backup = self._req("GET", "/api/backup", token=admin_tok)
        self.assertEqual(c, 200)
        self.assertNotIn("users", backup)
        self.assertNotIn("sessions", backup)
        self.assertNotIn("password_hash", json.dumps(backup))

        # Bad restore is rejected atomically without wiping existing data
        c, _ = self._req("POST", "/api/restore", {"students": "bad", "halls": [], "schedules": []}, token=admin_tok)
        self.assertEqual(c, 400)
        c, stu_after_bad = self._req("GET", "/api/students", token=admin_tok)
        self.assertEqual(len(stu_after_bad["students"]), 2)

        # Clear students, then restore valid backup and confirm recovery + accounts preserved
        self._req("DELETE", "/api/students", token=admin_tok)
        c, _ = self._req("POST", "/api/restore", backup, token=admin_tok)
        self.assertEqual(c, 200)
        c, stu_restored = self._req("GET", "/api/students", token=admin_tok)
        self.assertEqual(len(stu_restored["students"]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
