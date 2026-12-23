"""HTTP REST API and static frontend server for ExamFlow — Exam Hall Allocator.

Run with:
    python backend/server.py
Configure port with PORT env var (default 5000).
Disable demo accounts with EXAMFLOW_ENABLE_DEMO=false.
"""

import base64
import csv
import gzip
import io
import json
import mimetypes
import os
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from allocator import (
    allocate_seats,
    analyze_conflicts,
    filter_students_by_branch,
    schedules_overlap,
)
from database import (
    add_log,
    demo_accounts_enabled,
    get_connection,
    hash_password,
    init_db,
    mark_plans_outdated,
    new_session_timestamps,
    verify_password,
)
from excel_utils import (
    MAX_UPLOAD_BYTES,
    analyze_student_rows,
    build_xlsx_bytes,
    extract_tabular_rows,
    sanitize_spreadsheet_cell,
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND_DIR = os.path.normpath(os.path.join(BASE_DIR, "frontend"))

# In-memory rate limiter for failed login attempts: {(ip, email): [timestamps]}
_LOGIN_LOCK = threading.Lock()
_FAILED_LOGINS = {}
MAX_FAILED_LOGINS = 5
LOGIN_WINDOW_SECONDS = 600


def _row_to_dict(row):
    return dict(row) if row is not None else None


def _check_rate_limit(key):
    now = time.time()
    with _LOGIN_LOCK:
        attempts = [t for t in _FAILED_LOGINS.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
        _FAILED_LOGINS[key] = attempts
        if len(attempts) >= MAX_FAILED_LOGINS:
            retry_after = max(1, int(LOGIN_WINDOW_SECONDS - (now - attempts[0])))
            return retry_after
    return 0


def _record_failed_login(key):
    now = time.time()
    with _LOGIN_LOCK:
        attempts = [t for t in _FAILED_LOGINS.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
        attempts.append(now)
        _FAILED_LOGINS[key] = attempts


def _clear_failed_logins(key):
    with _LOGIN_LOCK:
        _FAILED_LOGINS.pop(key, None)


class ExamAllocatorHandler(BaseHTTPRequestHandler):
    """Handles /api/auth/*, protected /api/* endpoints, and frontend/ static files."""

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # Keep console output clean while still logging errors.
        if args and str(args[1]).startswith(("4", "5")):
            super().log_message(fmt, *args)

    def _send_json(self, status_code, payload):
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        use_gzip = len(body) > 1024 and "gzip" in self.headers.get("Accept-Encoding", "").lower()
        if use_gzip:
            body = gzip.compress(body, compresslevel=5)
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, status_code, content_type, data, filename=None):
        self.send_response(status_code)
        self.send_header("Content-Type", content_type)
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self, max_bytes=16 * 1024 * 1024):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError("Invalid Content-Length header.")
        if length < 0 or length > max_bytes:
            raise ValueError(f"Request body exceeds maximum size ({max_bytes // (1024 * 1024)} MB).")
        if length == 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw)

    def _extract_token(self, query=None):
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            return auth_header[7:].strip()
        if query and "token" in query:
            return query["token"][0]
        return None

    def _authenticate(self, conn, query=None):
        token = self._extract_token(query=query)
        if not token:
            self._send_json(401, {"error": "Authentication required. Please sign in."})
            return None

        row = conn.execute(
            """
            SELECT u.id, u.full_name, u.email, u.role, u.student_id, u.student_id_approved, u.is_demo, s.expires_at
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token = ?
            """,
            (token,),
        ).fetchone()
        if not row:
            self._send_json(401, {"error": "Session expired or invalid. Please sign in again."})
            return None

        now_iso = datetime.now(timezone.utc).isoformat()
        if row["expires_at"] and row["expires_at"] < now_iso:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            conn.commit()
            self._send_json(401, {"error": "Session has expired. Please sign in again."})
            return None

        if row["is_demo"] and not demo_accounts_enabled():
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            conn.commit()
            self._send_json(403, {"error": "Demo accounts are disabled by configuration."})
            return None

        user = dict(row)
        user.pop("expires_at", None)
        return user

    def _require_role(self, user, allowed_roles):
        if user["role"] not in allowed_roles:
            self._send_json(403, {"error": f"Permission denied for role '{user['role']}'."})
            return False
        return True

    def _create_session(self, conn, user_id):
        token = secrets.token_urlsafe(32)
        created_at, expires_at = new_session_timestamps()
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, user_id, created_at, expires_at),
        )
        conn.commit()
        return token

    def _serve_static(self, req_path):
        if req_path == "/favicon.ico":
            svg = (
                b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                b'<rect width="32" height="32" rx="7" fill="#2563eb"/>'
                b'<text x="16" y="21" text-anchor="middle" font-family="Arial,sans-serif" '
                b'font-size="14" font-weight="bold" fill="#ffffff">EF</text></svg>'
            )
            self._send_bytes(200, "image/svg+xml", svg)
            return
        rel_path = "index.html" if req_path in ("/", "") else unquote(req_path).lstrip("/")
        safe_path = os.path.normpath(os.path.join(FRONTEND_DIR, rel_path))
        # Never serve outside frontend/ or serve source/db files
        blocked_exts = (".db", ".sqlite", ".py", ".json", ".cs", ".exe", ".bat", ".md")
        if (
            not safe_path.startswith(FRONTEND_DIR + os.sep)
            and safe_path != FRONTEND_DIR
        ) or safe_path.lower().endswith(blocked_exts) or not os.path.isfile(safe_path):
            self._send_json(404, {"error": "File not found."})
            return

        mime_type, _ = mimetypes.guess_type(safe_path)
        with open(safe_path, "rb") as f:
            content = f.read()
        self.send_response(200)
        self.send_header("Content-Type", mime_type or "application/octet-stream")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)

    def _parse_upload_payload(self, data):
        """Extract tabular rows from either base64 file content or pre-parsed SheetJS rows."""
        filename = str(data.get("filename", "")).strip()
        if not filename:
            raise ValueError("Missing filename.")
        pre_rows = data.get("rows")
        if isinstance(pre_rows, list) and pre_rows:
            if len(pre_rows) > 20_001:
                raise ValueError("Row limit exceeded: maximum 20,000 student rows allowed.")
            return [[str(c if c is not None else "").strip() for c in r] for r in pre_rows if isinstance(r, list)]

        b64_content = data.get("content_base64")
        if not b64_content:
            raise ValueError("No file content provided.")
        if len(b64_content) > (MAX_UPLOAD_BYTES * 4 // 3) + 1024:
            raise ValueError("File size exceeds the 10 MB limit.")
        try:
            raw_bytes = base64.b64decode(b64_content)
        except Exception:
            raise ValueError("Corrupt file payload (invalid base64 encoding).")
        return extract_tabular_rows(filename, raw_bytes)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def do_GET(self):
        try:
            self._handle_get()
        except Exception as exc:
            self._send_json(500, {"error": f"Server error: {exc}"})

    def do_POST(self):
        try:
            self._handle_post()
        except Exception as exc:
            self._send_json(500, {"error": f"Server error: {exc}"})

    def do_PUT(self):
        try:
            self._handle_put()
        except Exception as exc:
            self._send_json(500, {"error": f"Server error: {exc}"})

    def do_DELETE(self):
        try:
            self._handle_delete()
        except Exception as exc:
            self._send_json(500, {"error": f"Server error: {exc}"})

    def _handle_get(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        conn = get_connection()
        try:
            if path == "/api/health":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "backend": "python-sqlite",
                        "app": "ExamFlow",
                        "demo_enabled": demo_accounts_enabled(),
                    },
                )
                return

            if path == "/api/students/template.xlsx":
                sample_rows = [
                    ["2026CSE001", "Aarav Sharma", "CSE"],
                    ["2026ECE002", "Diya Patel", "ECE"],
                    ["2026ME003", "Rohan Verma", "ME"],
                    ["2026CIVIL004", "Ananya Nair", "CIVIL"],
                    ["00125", "मीरा कुलकर्णी", "CSE"],
                ]
                xlsx_bytes = build_xlsx_bytes("Students_Sample", ["id", "name", "branch"], sample_rows)
                self._send_bytes(
                    200,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    xlsx_bytes,
                    filename="sample_students.xlsx",
                )
                return

            user = self._authenticate(conn, query=query)
            if not user:
                return

            if path == "/api/auth/me":
                self._send_json(200, {"user": user})

            elif path == "/api/students":
                if user["role"] == "student":
                    if not user["student_id_approved"] or not user["student_id"]:
                        self._send_json(200, {"students": [], "approval_pending": True})
                        return
                    sid = user["student_id"].strip()
                    rows = conn.execute(
                        "SELECT id, prn_no, name, branch, division, semester, subject_code FROM students WHERE UPPER(id) = UPPER(?)",
                        (sid,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT id, prn_no, name, branch, division, semester, subject_code FROM students ORDER BY branch, id"
                    ).fetchall()
                self._send_json(200, {"students": [_row_to_dict(r) for r in rows]})

            elif path == "/api/halls":
                if user["role"] == "student":
                    if not user["student_id_approved"] or not user["student_id"]:
                        self._send_json(200, {"halls": []})
                        return
                    rows = conn.execute(
                        """
                        SELECT DISTINCT h.id, h.room_number, h.rows, h.columns, h.total_capacity, h.room_type, h.status
                        FROM halls h
                        JOIN allocations a ON a.hall_id = h.id
                        WHERE UPPER(a.student_id) = UPPER(?)
                        ORDER BY h.room_number
                        """,
                        (user["student_id"].strip(),),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT id, room_number, rows, columns, total_capacity, room_type, status FROM halls ORDER BY room_number"
                    ).fetchall()
                self._send_json(200, {"halls": [_row_to_dict(r) for r in rows]})

            elif path == "/api/schedules":
                sched_rows = conn.execute(
                    """
                    SELECT id, exam_date, exam_time, duration_minutes, subject, branch, exam_type, plan_outdated, last_allocated_at
                    FROM schedules
                    ORDER BY exam_date, exam_time, id
                    """
                ).fetchall()
                students_list = [_row_to_dict(r) for r in conn.execute("SELECT id, branch FROM students").fetchall()]
                alloc_rows = conn.execute(
                    "SELECT schedule_id, hall_id, COUNT(*) AS cnt FROM allocations GROUP BY schedule_id, hall_id"
                ).fetchall()

                seated_by_sched = {}
                halls_by_sched = {}
                for ar in alloc_rows:
                    seated_by_sched[ar["schedule_id"]] = seated_by_sched.get(ar["schedule_id"], 0) + ar["cnt"]
                    halls_by_sched.setdefault(ar["schedule_id"], set()).add(ar["hall_id"])

                sched_dicts = [_row_to_dict(r) for r in sched_rows]
                for sc in sched_dicts:
                    sc["eligible_count"] = len(filter_students_by_branch(students_list, sc["branch"]))
                    sc["seated_count"] = seated_by_sched.get(sc["id"], 0)
                    # Find hall IDs already occupied by overlapping schedules
                    busy_halls = set()
                    for other in sched_dicts:
                        if other["id"] != sc["id"] and schedules_overlap(sc, other):
                            busy_halls |= halls_by_sched.get(other["id"], set())
                    sc["overlapping_booked_hall_ids"] = sorted(busy_halls)

                self._send_json(200, {"schedules": sched_dicts})

            elif path == "/api/allocations":
                schedule_id = query.get("schedule_id", [None])[0]
                if user["role"] == "student":
                    if not user["student_id_approved"] or not user["student_id"]:
                        self._send_json(200, {"allocations": [], "approval_pending": True})
                        return
                    sid = user["student_id"].strip()
                    sql = """
                        SELECT a.id, a.schedule_id, a.student_id, s.prn_no, s.name AS student_name, s.branch,
                               s.division, s.semester, s.subject_code,
                               a.hall_id, h.room_number, h.rows, h.columns,
                               a.row_num, a.col_num, a.seat_label
                        FROM allocations a
                        JOIN students s ON s.id = a.student_id
                        JOIN halls h ON h.id = a.hall_id
                        WHERE UPPER(a.student_id) = UPPER(?)
                    """
                    params = [sid]
                    if schedule_id:
                        sql += " AND a.schedule_id = ?"
                        params.append(schedule_id)
                    sql += " ORDER BY a.schedule_id"
                    rows = conn.execute(sql, params).fetchall()
                else:
                    sql = """
                        SELECT a.id, a.schedule_id, a.student_id, s.prn_no, s.name AS student_name, s.branch,
                               s.division, s.semester, s.subject_code,
                               a.hall_id, h.room_number, h.rows, h.columns,
                               a.row_num, a.col_num, a.seat_label
                        FROM allocations a
                        JOIN students s ON s.id = a.student_id
                        JOIN halls h ON h.id = a.hall_id
                    """
                    params = []
                    if schedule_id:
                        sql += " WHERE a.schedule_id = ?"
                        params.append(schedule_id)
                    sql += " ORDER BY a.schedule_id, h.room_number, a.row_num, a.col_num"
                    rows = conn.execute(sql, params).fetchall()
                self._send_json(200, {"allocations": [_row_to_dict(r) for r in rows]})

            elif path in ("/api/allocations/csv", "/api/allocations/xlsx"):
                schedule_id = query.get("schedule_id", [None])[0]
                if not schedule_id:
                    self._send_json(400, {"error": "schedule_id query parameter is required."})
                    return

                if user["role"] == "student":
                    if not user["student_id_approved"] or not user["student_id"]:
                        self._send_json(403, {"error": "Your Student Roll/ID is awaiting Admin approval."})
                        return
                    rows = conn.execute(
                        """
                        SELECT h.room_number, a.seat_label, a.row_num, a.col_num,
                               a.student_id, s.name AS student_name, s.branch
                        FROM allocations a
                        JOIN students s ON s.id = a.student_id
                        JOIN halls h ON h.id = a.hall_id
                        WHERE a.schedule_id = ? AND UPPER(a.student_id) = UPPER(?)
                        """,
                        (schedule_id, user["student_id"].strip()),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT h.room_number, a.seat_label, a.row_num, a.col_num,
                               a.student_id, s.name AS student_name, s.branch
                        FROM allocations a
                        JOIN students s ON s.id = a.student_id
                        JOIN halls h ON h.id = a.hall_id
                        WHERE a.schedule_id = ?
                        ORDER BY h.room_number, a.row_num, a.col_num
                        """,
                        (schedule_id,),
                    ).fetchall()

                if path == "/api/allocations/xlsx":
                    xlsx_headers = ["Seat", "Row", "Col", "Student_ID", "Student_Name", "Branch"]
                    xlsx_rows = [
                        [r["seat_label"], r["row_num"], r["col_num"], r["student_id"], r["student_name"], r["branch"]]
                        for r in rows
                    ]
                    xlsx_bytes = build_xlsx_bytes(f"Seating_Plan_{schedule_id}", xlsx_headers, xlsx_rows)
                    self._send_bytes(
                        200,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        xlsx_bytes,
                        filename=f"examflow_seating_plan_{schedule_id}.xlsx",
                    )
                    return

                headers = ["Room_No", "Seat", "Row", "Col", "Student_ID", "Student_Name", "Branch"]

                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow(headers)
                for r in rows:
                    writer.writerow([
                        sanitize_spreadsheet_cell(r["room_number"]),
                        sanitize_spreadsheet_cell(r["seat_label"]),
                        r["row_num"],
                        r["col_num"],
                        sanitize_spreadsheet_cell(r["student_id"]),
                        sanitize_spreadsheet_cell(r["student_name"]),
                        sanitize_spreadsheet_cell(r["branch"]),
                    ])
                self._send_bytes(
                    200,
                    "text/csv; charset=utf-8",
                    buf.getvalue().encode("utf-8"),
                    filename=f"examflow_seating_plan_{schedule_id}.csv",
                )

            elif path == "/api/conflicts":
                if not self._require_role(user, ("admin", "staff")):
                    return
                students = [_row_to_dict(r) for r in conn.execute("SELECT id, name, branch FROM students").fetchall()]
                halls = [_row_to_dict(r) for r in conn.execute("SELECT id, room_number, rows, columns, total_capacity, status FROM halls").fetchall()]
                schedules = [_row_to_dict(r) for r in conn.execute("SELECT id, exam_date, exam_time, duration_minutes, subject, branch, plan_outdated FROM schedules").fetchall()]
                allocs = [
                    _row_to_dict(r)
                    for r in conn.execute(
                        """
                        SELECT a.schedule_id, a.student_id, h.room_number
                        FROM allocations a
                        JOIN halls h ON h.id = a.hall_id
                        """
                    ).fetchall()
                ]
                self._send_json(200, {"conflicts": analyze_conflicts(students, halls, schedules, allocs)})

            elif path in ("/api/logs", "/api/notifications"):
                if not self._require_role(user, ("admin", "staff")):
                    return
                rows = conn.execute(
                    "SELECT id, type, title, message, actor, created_at FROM logs ORDER BY id DESC LIMIT 100"
                ).fetchall()
                items = [_row_to_dict(r) for r in rows]
                self._send_json(200, {"logs": items, "notifications": items})

            elif path == "/api/users":
                if not self._require_role(user, ("admin", "staff")):
                    return
                rows = conn.execute(
                    "SELECT id, full_name, email, role, student_id, student_id_approved, is_demo, created_at FROM users ORDER BY id"
                ).fetchall()
                self._send_json(200, {"users": [_row_to_dict(r) for r in rows]})

            elif path == "/api/backup":
                if not self._require_role(user, ("admin", "staff")):
                    return
                # Never export users' password hashes or session tokens!
                backup = {
                    "app": "ExamFlow",
                    "version": 2,
                    "exported_at": datetime.now(timezone.utc).isoformat(),
                    "students": [_row_to_dict(r) for r in conn.execute("SELECT id, prn_no, name, branch, division, semester, subject_code, extra_info FROM students ORDER BY id").fetchall()],
                    "halls": [_row_to_dict(r) for r in conn.execute("SELECT id, room_number, rows, columns, total_capacity, room_type, status FROM halls ORDER BY id").fetchall()],
                    "schedules": [_row_to_dict(r) for r in conn.execute("SELECT id, exam_date, exam_time, duration_minutes, subject, branch, exam_type, plan_outdated, last_allocated_at FROM schedules ORDER BY id").fetchall()],
                    "allocations": [_row_to_dict(r) for r in conn.execute("SELECT schedule_id, student_id, hall_id, row_num, col_num, seat_label FROM allocations ORDER BY id").fetchall()],
                    "logs": [_row_to_dict(r) for r in conn.execute("SELECT type, title, message, actor, created_at FROM logs ORDER BY id DESC LIMIT 100").fetchall()],
                }
                self._send_json(200, backup)

            else:
                self._send_json(404, {"error": "Endpoint not found."})
        finally:
            conn.close()

    def _handle_post(self):
        path = urlparse(self.path).path
        try:
            data = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": f"Invalid JSON request: {exc}"})
            return

        conn = get_connection()
        try:
            if path == "/api/auth/register":
                # Self-registration creates Student accounts ONLY; Admin approves Student Roll/ID & assigns Staff/Admin.
                full_name = str(data.get("full_name", "")).strip()
                email = str(data.get("email", "")).strip().lower()
                password = str(data.get("password", ""))
                student_id = str(data.get("student_id", "")).strip()

                if not full_name or not email or "@" not in email:
                    self._send_json(400, {"error": "Valid full name and email address are required."})
                    return
                if not student_id:
                    self._send_json(400, {"error": "Student Roll / ID is required for student registration."})
                    return
                if len(password) < 6:
                    self._send_json(400, {"error": "Password must be at least 6 characters."})
                    return

                now = datetime.now(timezone.utc).isoformat()
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO users (full_name, email, role, student_id, student_id_approved, is_demo, password_hash, created_at)
                        VALUES (?, ?, 'student', ?, 0, 0, ?, ?)
                        """,
                        (full_name, email, student_id, hash_password(password), now),
                    )
                    add_log(
                        conn,
                        "info",
                        "Student Account Registered",
                        f"{full_name} ({email}) registered with Roll/ID {student_id} (awaiting Admin approval).",
                        full_name,
                    )
                    conn.commit()
                except sqlite3.IntegrityError:
                    self._send_json(409, {"error": "An account with this email already exists."})
                    return

                user = {
                    "id": cur.lastrowid,
                    "full_name": full_name,
                    "email": email,
                    "role": "student",
                    "student_id": student_id,
                    "student_id_approved": 0,
                    "is_demo": 0,
                }
                token = self._create_session(conn, cur.lastrowid)
                self._send_json(201, {"token": token, "user": user})
                return

            if path == "/api/auth/login":
                email = str(data.get("email", "")).strip().lower()
                password = str(data.get("password", ""))
                selected_role = str(data.get("role", "")).strip().lower()
                client_ip = self.client_address[0] if self.client_address else "unknown"
                rate_key = (client_ip, email)

                retry_after = _check_rate_limit(rate_key)
                if retry_after > 0:
                    self._send_json(
                        429,
                        {"error": f"Too many failed login attempts. Try again in {retry_after} seconds."},
                    )
                    return

                row = conn.execute(
                    "SELECT id, full_name, email, role, student_id, student_id_approved, is_demo, password_hash FROM users WHERE email = ?",
                    (email,),
                ).fetchone()

                if not row or not verify_password(password, row["password_hash"]):
                    _record_failed_login(rate_key)
                    self._send_json(401, {"error": "Invalid email or password."})
                    return

                if row["is_demo"] and not demo_accounts_enabled():
                    self._send_json(403, {"error": "Demo accounts are disabled on this server."})
                    return

                if selected_role and selected_role != row["role"]:
                    _record_failed_login(rate_key)
                    self._send_json(
                        403,
                        {"error": f"Selected role '{selected_role}' does not match this account's role ('{row['role']}')."},
                    )
                    return

                _clear_failed_logins(rate_key)
                token = self._create_session(conn, row["id"])
                user = {
                    "id": row["id"],
                    "full_name": row["full_name"],
                    "email": row["email"],
                    "role": row["role"],
                    "student_id": row["student_id"],
                    "student_id_approved": row["student_id_approved"],
                    "is_demo": row["is_demo"],
                }
                self._send_json(200, {"token": token, "user": user})
                return

            if path == "/api/auth/logout":
                token = self._extract_token()
                if token:
                    conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                    conn.commit()
                self._send_json(200, {"logged_out": True})
                return

            user = self._authenticate(conn)
            if not user:
                return

            if path == "/api/students":
                if not self._require_role(user, ("admin", "staff")):
                    return
                sid = str(data.get("id", "")).strip()
                name = str(data.get("name", "")).strip()
                branch = str(data.get("branch", "")).strip().upper()
                prn_no = str(data.get("prn_no", "")).strip()
                division = (str(data.get("division", "")).strip() or "A").upper()
                semester = str(data.get("semester", "")).strip() or "1"
                subject_code = str(data.get("subject_code", "")).strip().upper()

                if not sid or not name or not branch:
                    self._send_json(400, {"error": "Student ID, Name, and Branch are required."})
                    return

                existing = conn.execute("SELECT id FROM students WHERE id = ?", (sid,)).fetchone()
                if existing:
                    self._send_json(409, {"error": f"Student ID '{sid}' already exists."})
                    return

                conn.execute(
                    """
                    INSERT INTO students (id, prn_no, name, branch, division, semester, subject_code, extra_info)
                    VALUES (?, ?, ?, ?, ?, ?, ?, '')
                    """,
                    (sid, prn_no, name, branch, division, semester, subject_code),
                )
                mark_plans_outdated(conn)
                add_log(conn, "info", "Student Added", f"Added {name} ({sid}, {branch}).", user["full_name"])
                conn.commit()
                self._send_json(
                    201,
                    {
                        "student": {
                            "id": sid,
                            "prn_no": prn_no,
                            "name": name,
                            "branch": branch,
                            "division": division,
                            "semester": semester,
                            "subject_code": subject_code,
                        }
                    },
                )

            elif path == "/api/students/import/preview":
                if not self._require_role(user, ("admin", "staff")):
                    return
                try:
                    rows = self._parse_upload_payload(data)
                    strict_columns = bool(data.get("strict_columns", False))
                    column_map = data.get("column_map")
                    existing_ids = {
                        r["id"].strip().upper()
                        for r in conn.execute("SELECT id FROM students").fetchall()
                    }
                    analysis = analyze_student_rows(
                        rows,
                        existing_ids,
                        column_map=column_map,
                        strict_columns=strict_columns,
                    )
                    self._send_json(200, analysis)
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})

            elif path == "/api/students/import/commit":
                if not self._require_role(user, ("admin", "staff")):
                    return
                try:
                    rows = self._parse_upload_payload(data)
                    strict_columns = bool(data.get("strict_columns", False))
                    duplicate_mode = str(data.get("duplicate_mode", "skip")).strip().lower()
                    if duplicate_mode not in ("skip", "update"):
                        duplicate_mode = "skip"
                    column_map = data.get("column_map")
                    existing_ids = {
                        r["id"].strip().upper()
                        for r in conn.execute("SELECT id FROM students").fetchall()
                    }
                    analysis = analyze_student_rows(
                        rows,
                        existing_ids,
                        column_map=column_map,
                        strict_columns=strict_columns,
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return

                if analysis["needs_mapping"]:
                    self._send_json(400, {"error": "Column mapping is required before import.", "analysis": analysis})
                    return

                if analysis["summary"]["invalid_count"] > 0 and strict_columns:
                    self._send_json(
                        400,
                        {
                            "error": f"Import aborted under strict mode: {analysis['summary']['invalid_count']} invalid row(s) found.",
                            "analysis": analysis,
                        },
                    )
                    return

                to_insert = list(analysis["valid_students"])
                db_dups = [d["record"] for d in analysis["duplicate_rows"] if d["source"] == "database"]

                inserted = 0
                updated = 0
                skipped = len(analysis["duplicate_rows"]) if duplicate_mode == "skip" else len(
                    [d for d in analysis["duplicate_rows"] if d["source"] == "file"]
                )

                try:
                    with conn:
                        if to_insert:
                            conn.executemany(
                                """
                                INSERT INTO students (id, prn_no, name, branch, division, semester, subject_code, extra_info)
                                VALUES (?, ?, ?, ?, ?, ?, ?, '')
                                """,
                                [
                                    (s["id"], s["prn_no"], s["name"], s["branch"], s["division"], s["semester"], s["subject_code"])
                                    for s in to_insert
                                ],
                            )
                            inserted = len(to_insert)

                        if duplicate_mode == "update" and db_dups:
                            conn.executemany(
                                """
                                UPDATE students
                                SET prn_no = ?, name = ?, branch = ?, division = ?, semester = ?, subject_code = ?
                                WHERE UPPER(id) = UPPER(?)
                                """,
                                [
                                    (s["prn_no"], s["name"], s["branch"], s["division"], s["semester"], s["subject_code"], s["id"])
                                    for s in db_dups
                                ],
                            )
                            updated = len(db_dups)

                        if inserted or updated:
                            mark_plans_outdated(conn)
                            add_log(
                                conn,
                                "success",
                                "Student Import Completed",
                                f"Imported {inserted} new, updated {updated}, skipped {skipped} duplicate(s).",
                                user["full_name"],
                            )
                    self._send_json(
                        201,
                        {
                            "inserted": inserted,
                            "updated": updated,
                            "skipped": skipped,
                            "invalid_count": analysis["summary"]["invalid_count"],
                        },
                    )
                except sqlite3.Error as exc:
                    self._send_json(400, {"error": f"Import rolled back cleanly due to database error: {exc}"})

            elif path == "/api/halls":
                if not self._require_role(user, ("admin", "staff")):
                    return
                room_number = str(data.get("room_number", "")).strip()
                room_type = str(data.get("room_type", "Exam Hall")).strip() or "Exam Hall"
                status = str(data.get("status", "available")).strip().lower()
                if status not in ("available", "maintenance"):
                    status = "available"
                try:
                    rows = int(data.get("rows", 0))
                    columns = int(data.get("columns", 0))
                except (TypeError, ValueError):
                    self._send_json(400, {"error": "Rows and Columns must be whole numbers."})
                    return
                if not room_number:
                    self._send_json(400, {"error": "Room number or name is required."})
                    return
                if not (1 <= rows <= 50) or not (1 <= columns <= 50):
                    self._send_json(400, {"error": "Rows and Columns must be between 1 and 50."})
                    return

                cap = rows * columns
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO halls (room_number, rows, columns, total_capacity, room_type, status)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (room_number, rows, columns, cap, room_type, status),
                    )
                    mark_plans_outdated(conn)
                    add_log(conn, "info", "Exam Hall Added", f"{room_number} ({rows}×{columns} = {cap} seats, {room_type}).", user["full_name"])
                    conn.commit()
                    self._send_json(
                        201,
                        {
                            "hall": {
                                "id": cur.lastrowid,
                                "room_number": room_number,
                                "rows": rows,
                                "columns": columns,
                                "total_capacity": cap,
                                "room_type": room_type,
                                "status": status,
                            }
                        },
                    )
                except sqlite3.IntegrityError:
                    self._send_json(409, {"error": f"Exam hall '{room_number}' already exists."})

            elif path == "/api/schedules":
                if not self._require_role(user, ("admin", "staff")):
                    return
                exam_date = str(data.get("exam_date", "")).strip()
                exam_time = str(data.get("exam_time", "")).strip()
                subject = str(data.get("subject", "")).strip()
                branch = str(data.get("branch", "All Branches")).strip() or "All Branches"
                exam_type = str(data.get("exam_type", "Theory")).strip() or "Theory"
                try:
                    duration_minutes = int(data.get("duration_minutes", 180))
                except (TypeError, ValueError):
                    self._send_json(400, {"error": "Duration must be a whole number in minutes."})
                    return
                if not exam_date or not exam_time or not subject or duration_minutes <= 0:
                    self._send_json(400, {"error": "Exam date, start time, positive duration, and subject are required."})
                    return

                cur = conn.execute(
                    """
                    INSERT INTO schedules (exam_date, exam_time, duration_minutes, subject, branch, exam_type, plan_outdated, last_allocated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 0, '')
                    """,
                    (exam_date, exam_time, duration_minutes, subject, branch, exam_type),
                )
                add_log(conn, "info", "Exam Schedule Created", f"{subject} ({exam_date} {exam_time}, {duration_minutes}m, {exam_type}).", user["full_name"])
                conn.commit()
                self._send_json(
                    201,
                    {
                        "schedule": {
                            "id": cur.lastrowid,
                            "exam_date": exam_date,
                            "exam_time": exam_time,
                            "duration_minutes": duration_minutes,
                            "subject": subject,
                            "branch": branch,
                            "exam_type": exam_type,
                            "plan_outdated": 0,
                        }
                    },
                )

            elif path == "/api/seed":
                if not self._require_role(user, ("admin", "staff")):
                    return
                branches = ["CSE", "ECE", "ME", "CIVIL"]
                sample_students = [
                    (f"2026{branches[i % 4]}{i + 1:03d}", f"PRN26{i + 1:04d}", f"Student {i + 1:03d}", branches[i % 4], "A" if i % 2 == 0 else "B", str((i % 4) + 1))
                    for i in range(100)
                ]
                with conn:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO students (id, prn_no, name, branch, division, semester, subject_code, extra_info)
                        VALUES (?, ?, ?, ?, ?, ?, '', '')
                        """,
                        sample_students,
                    )
                    sample_halls = [
                        ("Hall-101", 4, 5, 20, "Exam Hall", "available"),
                        ("Hall-102", 4, 5, 20, "Exam Hall", "available"),
                        ("Hall-103", 4, 5, 20, "Exam Hall", "available"),
                        ("Hall-104", 4, 5, 20, "Exam Hall", "available"),
                        ("Hall-105", 4, 5, 20, "Exam Hall", "available"),
                        ("Lab-201", 5, 6, 30, "Lab", "available"),
                        ("CBT-Center-202", 5, 6, 30, "CBT Center", "available"),
                        ("Viva-301", 2, 5, 10, "Viva Room", "available"),
                    ]
                    for room, r, c, cap, rtype, status in sample_halls:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO halls (room_number, rows, columns, total_capacity, room_type, status)
                            VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (room, r, c, cap, rtype, status),
                        )
                    sample_schedules = [
                        ("2026-12-22", "09:30 AM", 180, "Engineering Mathematics", "All Branches", "Theory"),
                        ("2026-12-23", "02:00 PM", 120, "Programming Lab", "CSE, ECE", "Lab"),
                        ("2026-12-24", "10:00 AM", 180, "GATE Mock Test", "All Branches", "Competitive"),
                    ]
                    for dt, tm, dur, sub, br, etype in sample_schedules:
                        exists = conn.execute(
                            "SELECT id FROM schedules WHERE exam_date = ? AND exam_time = ? AND subject = ?",
                            (dt, tm, sub),
                        ).fetchone()
                        if not exists:
                            conn.execute(
                                """
                                INSERT INTO schedules (exam_date, exam_time, duration_minutes, subject, branch, exam_type)
                                VALUES (?, ?, ?, ?, ?, ?)
                                """,
                                (dt, tm, dur, sub, br, etype),
                            )
                    add_log(conn, "success", "100-Student Demo Loaded", "Seeded 100 students, 8 halls, and 3 schedules without duplicates.", user["full_name"])
                self._send_json(200, {"message": "Loaded 100-student demo data without duplicates."})

            elif path == "/api/allocate":
                if not self._require_role(user, ("admin", "staff")):
                    return
                schedule_id = data.get("schedule_id")
                anti_cheating = bool(data.get("anti_cheating", True))
                avoid_diagonal = bool(data.get("avoid_diagonal", False))
                hall_ids = data.get("hall_ids")

                if not schedule_id:
                    self._send_json(400, {"error": "schedule_id is required."})
                    return

                sched_row = conn.execute(
                    "SELECT id, exam_date, exam_time, duration_minutes, subject, branch, exam_type FROM schedules WHERE id = ?",
                    (schedule_id,),
                ).fetchone()
                if not sched_row:
                    self._send_json(404, {"error": "Exam schedule not found."})
                    return
                sched = dict(sched_row)

                all_students = [
                    _row_to_dict(r)
                    for r in conn.execute("SELECT id, prn_no, name, branch, division, semester, subject_code FROM students").fetchall()
                ]
                eligible_students = filter_students_by_branch(all_students, sched["branch"])

                all_halls = [
                    _row_to_dict(r)
                    for r in conn.execute("SELECT id, room_number, rows, columns, total_capacity, room_type, status FROM halls").fetchall()
                ]
                if isinstance(hall_ids, list) and hall_ids:
                    allowed_ids = {int(x) for x in hall_ids}
                    candidate_halls = [h for h in all_halls if h["id"] in allowed_ids]
                else:
                    candidate_halls = all_halls

                # Exclude halls booked for overlapping exams
                other_schedules = [
                    _row_to_dict(r)
                    for r in conn.execute("SELECT id, exam_date, exam_time, duration_minutes, subject FROM schedules WHERE id != ?", (schedule_id,)).fetchall()
                ]
                overlapping_ids = [o["id"] for o in other_schedules if schedules_overlap(sched, o)]
                booked_hall_ids = set()
                if overlapping_ids:
                    placeholders = ",".join("?" for _ in overlapping_ids)
                    booked_rows = conn.execute(
                        f"SELECT DISTINCT hall_id FROM allocations WHERE schedule_id IN ({placeholders})",
                        overlapping_ids,
                    ).fetchall()
                    booked_hall_ids = {r["hall_id"] for r in booked_rows}

                excluded_booked = [h["room_number"] for h in candidate_halls if h["id"] in booked_hall_ids]
                available_halls = [h for h in candidate_halls if h["id"] not in booked_hall_ids]

                result = allocate_seats(
                    eligible_students,
                    available_halls,
                    anti_cheating=anti_cheating,
                    avoid_diagonal=avoid_diagonal,
                )
                if excluded_booked:
                    result["warnings"].append(
                        f"Excluded {len(excluded_booked)} hall(s) already booked for an overlapping exam: {', '.join(excluded_booked)}."
                    )

                now_iso = datetime.now(timezone.utc).isoformat()
                with conn:
                    conn.execute("DELETE FROM allocations WHERE schedule_id = ?", (schedule_id,))
                    if result["allocations"]:
                        conn.executemany(
                            """
                            INSERT INTO allocations (schedule_id, student_id, hall_id, row_num, col_num, seat_label)
                            VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            [
                                (schedule_id, a["student_id"], a["hall_id"], a["row_num"], a["col_num"], a["seat_label"])
                                for a in result["allocations"]
                            ],
                        )
                    conn.execute(
                        "UPDATE schedules SET plan_outdated = 0, last_allocated_at = ? WHERE id = ?",
                        (now_iso, schedule_id),
                    )
                    add_log(
                        conn,
                        "warning" if result["warnings"] else "success",
                        "Seating Plan Generated",
                        f"{sched['subject']}: {result['stats']['assigned']}/{result['stats']['total_students']} seated across {result['stats']['halls_used']} hall(s).",
                        user["full_name"],
                    )
                self._send_json(200, result)

            elif path == "/api/restore":
                if not self._require_role(user, ("admin", "staff")):
                    return
                students = data.get("students")
                halls = data.get("halls")
                schedules = data.get("schedules")
                allocations = data.get("allocations", [])
                if not isinstance(students, list) or not isinstance(halls, list) or not isinstance(schedules, list) or not isinstance(allocations, list):
                    self._send_json(400, {"error": "Invalid backup format: students, halls, schedules, and allocations lists are required."})
                    return

                # Validate every item BEFORE starting database mutation
                clean_students = []
                seen_stu = set()
                for s in students:
                    if not isinstance(s, dict):
                        self._send_json(400, {"error": "Invalid student entry in backup."})
                        return
                    sid = str(s.get("id", "")).strip()
                    name = str(s.get("name", "")).strip()
                    branch = str(s.get("branch", "")).strip().upper()
                    if not sid or not name or not branch or sid.upper() in seen_stu:
                        self._send_json(400, {"error": f"Invalid or duplicate student in backup: '{sid}'."})
                        return
                    seen_stu.add(sid.upper())
                    clean_students.append((
                        sid,
                        str(s.get("prn_no", "")).strip(),
                        name,
                        branch,
                        (str(s.get("division", "A")).strip() or "A").upper(),
                        str(s.get("semester", "1")).strip() or "1",
                        str(s.get("subject_code", "")).strip().upper(),
                        str(s.get("extra_info", "")).strip(),
                    ))

                clean_halls = []
                hall_id_set = set()
                seen_rooms = set()
                for h in halls:
                    if not isinstance(h, dict):
                        self._send_json(400, {"error": "Invalid hall entry in backup."})
                        return
                    try:
                        hid = int(h["id"])
                        rows_n = int(h["rows"])
                        cols_n = int(h["columns"])
                    except (KeyError, TypeError, ValueError):
                        self._send_json(400, {"error": "Invalid hall dimensions or ID in backup."})
                        return
                    room = str(h.get("room_number", "")).strip()
                    if not room or not (1 <= rows_n <= 50) or not (1 <= cols_n <= 50) or room.lower() in seen_rooms:
                        self._send_json(400, {"error": f"Invalid or duplicate hall in backup: '{room}'."})
                        return
                    seen_rooms.add(room.lower())
                    hall_id_set.add(hid)
                    status = str(h.get("status", "available")).lower()
                    if status not in ("available", "maintenance"):
                        status = "available"
                    clean_halls.append((hid, room, rows_n, cols_n, rows_n * cols_n, str(h.get("room_type", "Exam Hall")), status))

                clean_schedules = []
                sched_id_set = set()
                for sc in schedules:
                    if not isinstance(sc, dict):
                        self._send_json(400, {"error": "Invalid schedule entry in backup."})
                        return
                    try:
                        scid = int(sc["id"])
                        dur = int(sc.get("duration_minutes", 180))
                    except (KeyError, TypeError, ValueError):
                        self._send_json(400, {"error": "Invalid schedule ID or duration in backup."})
                        return
                    dt = str(sc.get("exam_date", "")).strip()
                    tm = str(sc.get("exam_time", "")).strip()
                    sub = str(sc.get("subject", "")).strip()
                    if not dt or not tm or not sub or dur <= 0:
                        self._send_json(400, {"error": f"Incomplete schedule entry in backup: '{sub}'."})
                        return
                    sched_id_set.add(scid)
                    clean_schedules.append((
                        scid,
                        dt,
                        tm,
                        dur,
                        sub,
                        str(sc.get("branch", "All Branches")).strip() or "All Branches",
                        str(sc.get("exam_type", "Theory")).strip() or "Theory",
                        int(sc.get("plan_outdated") or 0),
                        str(sc.get("last_allocated_at", "")),
                    ))

                clean_allocs = []
                for a in allocations:
                    if not isinstance(a, dict):
                        self._send_json(400, {"error": "Invalid allocation entry in backup."})
                        return
                    try:
                        scid = int(a["schedule_id"])
                        hid = int(a["hall_id"])
                        r_num = int(a["row_num"])
                        c_num = int(a["col_num"])
                    except (KeyError, TypeError, ValueError):
                        self._send_json(400, {"error": "Invalid allocation coordinates in backup."})
                        return
                    sid = str(a.get("student_id", "")).strip()
                    if scid not in sched_id_set or hid not in hall_id_set or sid.upper() not in seen_stu:
                        self._send_json(400, {"error": f"Allocation references unknown schedule/hall/student ({scid}, {hid}, {sid})."})
                        return
                    clean_allocs.append((scid, sid, hid, r_num, c_num, str(a.get("seat_label") or f"R{r_num}-C{c_num}")))

                # Restore in a single atomic transaction; keep users & sessions intact!
                try:
                    with conn:
                        conn.execute("DELETE FROM allocations")
                        conn.execute("DELETE FROM schedules")
                        conn.execute("DELETE FROM halls")
                        conn.execute("DELETE FROM students")

                        if clean_students:
                            conn.executemany(
                                "INSERT INTO students (id, prn_no, name, branch, division, semester, subject_code, extra_info) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                clean_students,
                            )
                        if clean_halls:
                            conn.executemany(
                                "INSERT INTO halls (id, room_number, rows, columns, total_capacity, room_type, status) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                clean_halls,
                            )
                        if clean_schedules:
                            conn.executemany(
                                "INSERT INTO schedules (id, exam_date, exam_time, duration_minutes, subject, branch, exam_type, plan_outdated, last_allocated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                clean_schedules,
                            )
                        if clean_allocs:
                            conn.executemany(
                                "INSERT INTO allocations (schedule_id, student_id, hall_id, row_num, col_num, seat_label) VALUES (?, ?, ?, ?, ?, ?)",
                                clean_allocs,
                            )
                        add_log(
                            conn,
                            "success",
                            "Backup Restored",
                            f"Restored {len(clean_students)} students, {len(clean_halls)} halls, {len(clean_schedules)} schedules, and {len(clean_allocs)} seat assignments.",
                            user["full_name"],
                        )
                    self._send_json(200, {"message": "Backup restored cleanly (accounts preserved)."})
                except sqlite3.Error as exc:
                    self._send_json(400, {"error": f"Restore aborted with zero changes: {exc}"})

            else:
                self._send_json(404, {"error": "Endpoint not found."})
        finally:
            conn.close()

    def _handle_put(self):
        path = urlparse(self.path).path
        parts = [unquote(p) for p in path.split("/") if p]
        try:
            data = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": f"Invalid JSON request: {exc}"})
            return

        conn = get_connection()
        try:
            user = self._authenticate(conn)
            if not user:
                return
            if not self._require_role(user, ("admin", "staff")):
                return

            if len(parts) == 3 and parts[:2] == ["api", "students"]:
                sid = parts[2]
                name = str(data.get("name", "")).strip()
                branch = str(data.get("branch", "")).strip().upper()
                prn_no = str(data.get("prn_no", "")).strip()
                division = (str(data.get("division", "")).strip() or "A").upper()
                semester = str(data.get("semester", "")).strip() or "1"
                subject_code = str(data.get("subject_code", "")).strip().upper()
                if not name or not branch:
                    self._send_json(400, {"error": "Name and Branch are required."})
                    return
                cur = conn.execute(
                    """
                    UPDATE students
                    SET prn_no = ?, name = ?, branch = ?, division = ?, semester = ?, subject_code = ?
                    WHERE id = ?
                    """,
                    (prn_no, name, branch, division, semester, subject_code, sid),
                )
                if cur.rowcount == 0:
                    self._send_json(404, {"error": "Student not found."})
                    return
                mark_plans_outdated(conn)
                conn.commit()
                self._send_json(200, {"updated": sid})

            elif len(parts) == 3 and parts[:2] == ["api", "halls"]:
                hid = parts[2]
                room_number = str(data.get("room_number", "")).strip()
                room_type = str(data.get("room_type", "Exam Hall")).strip() or "Exam Hall"
                status = str(data.get("status", "available")).strip().lower()
                if status not in ("available", "maintenance"):
                    status = "available"
                try:
                    rows = int(data.get("rows", 0))
                    columns = int(data.get("columns", 0))
                except (TypeError, ValueError):
                    self._send_json(400, {"error": "Rows and Columns must be whole numbers."})
                    return
                if not room_number or not (1 <= rows <= 50) or not (1 <= columns <= 50):
                    self._send_json(400, {"error": "Room number and valid Rows/Columns (1-50) are required."})
                    return
                cap = rows * columns
                try:
                    cur = conn.execute(
                        """
                        UPDATE halls
                        SET room_number = ?, rows = ?, columns = ?, total_capacity = ?, room_type = ?, status = ?
                        WHERE id = ?
                        """,
                        (room_number, rows, columns, cap, room_type, status, hid),
                    )
                    if cur.rowcount == 0:
                        self._send_json(404, {"error": "Exam hall not found."})
                        return
                    mark_plans_outdated(conn)
                    conn.commit()
                    self._send_json(200, {"updated": int(hid)})
                except sqlite3.IntegrityError:
                    self._send_json(409, {"error": f"Room '{room_number}' already exists."})

            elif len(parts) == 3 and parts[:2] == ["api", "schedules"]:
                scid = parts[2]
                exam_date = str(data.get("exam_date", "")).strip()
                exam_time = str(data.get("exam_time", "")).strip()
                subject = str(data.get("subject", "")).strip()
                branch = str(data.get("branch", "All Branches")).strip() or "All Branches"
                exam_type = str(data.get("exam_type", "Theory")).strip() or "Theory"
                try:
                    duration_minutes = int(data.get("duration_minutes", 180))
                except (TypeError, ValueError):
                    self._send_json(400, {"error": "Duration must be a whole number in minutes."})
                    return
                if not exam_date or not exam_time or not subject or duration_minutes <= 0:
                    self._send_json(400, {"error": "Date, start time, positive duration, and subject are required."})
                    return
                cur = conn.execute(
                    """
                    UPDATE schedules
                    SET exam_date = ?, exam_time = ?, duration_minutes = ?, subject = ?, branch = ?, exam_type = ?
                    WHERE id = ?
                    """,
                    (exam_date, exam_time, duration_minutes, subject, branch, exam_type, scid),
                )
                if cur.rowcount == 0:
                    self._send_json(404, {"error": "Schedule not found."})
                    return
                mark_plans_outdated(conn, schedule_id=int(scid))
                conn.commit()
                self._send_json(200, {"updated": int(scid)})

            elif len(parts) == 3 and parts[:2] == ["api", "users"]:
                target_id = int(parts[2])
                target = conn.execute("SELECT id, role, student_id, student_id_approved FROM users WHERE id = ?", (target_id,)).fetchone()
                if not target:
                    self._send_json(404, {"error": "User not found."})
                    return

                new_role = str(data.get("role", target["role"])).strip().lower()
                if new_role not in ("admin", "staff", "student"):
                    self._send_json(400, {"error": "Role must be admin, staff, or student."})
                    return

                # Never demote the last Admin!
                if target["role"] == "admin" and new_role != "admin":
                    admin_count = conn.execute("SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin'").fetchone()["cnt"]
                    if admin_count <= 1:
                        self._send_json(400, {"error": "Cannot demote the last Admin account."})
                        return

                new_sid = str(data.get("student_id", target["student_id"])).strip()
                approved = int(bool(data.get("student_id_approved", target["student_id_approved"])))
                conn.execute(
                    "UPDATE users SET role = ?, student_id = ?, student_id_approved = ? WHERE id = ?",
                    (new_role, new_sid, approved, target_id),
                )
                add_log(
                    conn,
                    "info",
                    "User Account Updated",
                    f"User #{target_id} updated: role={new_role}, student_id={new_sid or '-'}, approved={bool(approved)}.",
                    user["full_name"],
                )
                conn.commit()
                self._send_json(200, {"updated": target_id})

            else:
                self._send_json(404, {"error": "Endpoint not found."})
        finally:
            conn.close()

    def _handle_delete(self):
        path = urlparse(self.path).path
        parts = [unquote(p) for p in path.split("/") if p]
        conn = get_connection()
        try:
            user = self._authenticate(conn)
            if not user:
                return
            if not self._require_role(user, ("admin", "staff")):
                return

            if parts == ["api", "students"]:
                with conn:
                    conn.execute("DELETE FROM allocations")
                    conn.execute("DELETE FROM students")
                    conn.execute("UPDATE schedules SET plan_outdated = 0")
                    add_log(conn, "warning", "Students Cleared", "All student records were cleared.", user["full_name"])
                self._send_json(200, {"deleted": "all"})

            elif len(parts) == 3 and parts[:2] == ["api", "students"]:
                conn.execute("DELETE FROM students WHERE id = ?", (parts[2],))
                mark_plans_outdated(conn)
                conn.commit()
                self._send_json(200, {"deleted": parts[2]})

            elif len(parts) == 3 and parts[:2] == ["api", "halls"]:
                conn.execute("DELETE FROM halls WHERE id = ?", (parts[2],))
                mark_plans_outdated(conn)
                conn.commit()
                self._send_json(200, {"deleted": parts[2]})

            elif len(parts) == 3 and parts[:2] == ["api", "schedules"]:
                conn.execute("DELETE FROM schedules WHERE id = ?", (parts[2],))
                conn.commit()
                self._send_json(200, {"deleted": parts[2]})

            elif parts in (["api", "logs"], ["api", "notifications"]):
                conn.execute("DELETE FROM logs")
                conn.commit()
                self._send_json(200, {"cleared": True})

            elif len(parts) == 3 and parts[:2] == ["api", "users"]:
                target_id = int(parts[2])
                if target_id == user["id"]:
                    self._send_json(400, {"error": "You cannot remove your own active Admin account."})
                    return
                target = conn.execute("SELECT id, role FROM users WHERE id = ?", (target_id,)).fetchone()
                if not target:
                    self._send_json(404, {"error": "User not found."})
                    return
                if target["role"] == "admin":
                    admin_count = conn.execute("SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin'").fetchone()["cnt"]
                    if admin_count <= 1:
                        self._send_json(400, {"error": "Cannot delete the last Admin account."})
                        return
                conn.execute("DELETE FROM users WHERE id = ?", (target_id,))
                add_log(conn, "warning", "User Removed", f"Removed user account #{target_id}.", user["full_name"])
                conn.commit()
                self._send_json(200, {"deleted": target_id})

            else:
                self._send_json(404, {"error": "Endpoint not found."})
        finally:
            conn.close()


def run_server(host="127.0.0.1", port=None):
    if port is None:
        port = int(os.environ.get("PORT", "5000"))
    init_db()
    server = ThreadingHTTPServer((host, port), ExamAllocatorHandler)
    print(f"ExamFlow — Exam Hall Allocator running at http://{host}:{port}/")
    print(f"Demo accounts enabled: {demo_accounts_enabled()}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down ExamFlow server.")
        server.server_close()


if __name__ == "__main__":
    run_server()
