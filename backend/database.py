"""Database schema, 600k-iteration PBKDF2 password hashing, sessions, and audit logs for ExamFlow."""

import hashlib
import hmac
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

DB_PATH = os.environ.get(
    "EXAMFLOW_DB_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "exam_allocator.db"),
)

PBKDF2_ITERATIONS = 600_000
SESSION_TTL_HOURS = 12


def demo_accounts_enabled():
    """Return True unless demo accounts are disabled via EXAMFLOW_ENABLE_DEMO."""
    raw = os.environ.get("EXAMFLOW_ENABLE_DEMO", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def get_connection():
    """Return a SQLite connection configured with foreign keys, WAL, and busy timeout."""
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 15000;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    return conn


def hash_password(password, salt=None, iterations=PBKDF2_ITERATIONS):
    """Hash a password using PBKDF2-HMAC-SHA256 with a random 16-byte salt (>=600,000 iterations)."""
    if salt is None:
        salt = secrets.token_hex(16)
    derived = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        iterations,
    )
    return f"pbkdf2_sha256${iterations}${salt}${derived.hex()}"


def verify_password(password, stored_hash):
    """Verify a plaintext password against a stored PBKDF2 hash."""
    if not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) == 4 and parts[0] == "pbkdf2_sha256":
        try:
            iterations = int(parts[1])
        except ValueError:
            return False
        salt, expected_hex = parts[2], parts[3]
        candidate = hash_password(password, salt=salt, iterations=iterations).split("$")[3]
        return hmac.compare_digest(candidate, expected_hex)
    if len(parts) == 2:
        salt, expected_hex = parts
        derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
        return hmac.compare_digest(derived, expected_hex)
    return False


def _ensure_column(conn, table_name, column_name, column_def):
    """Add a column to an existing SQLite table if missing."""
    cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()]
    if column_name not in cols:
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_def}")


def add_log(conn, log_type, title, message, actor="System"):
    """Insert an activity or audit log entry."""
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO logs (type, title, message, actor, created_at) VALUES (?, ?, ?, ?, ?)",
        (log_type, title, message, actor, now),
    )


def mark_plans_outdated(conn, schedule_id=None):
    """Mark affected allocated schedules as outdated when students, halls, or schedules change."""
    if schedule_id is not None:
        conn.execute(
            """
            UPDATE schedules
            SET plan_outdated = 1
            WHERE id = ? AND EXISTS (SELECT 1 FROM allocations a WHERE a.schedule_id = schedules.id)
            """,
            (schedule_id,),
        )
    else:
        conn.execute(
            """
            UPDATE schedules
            SET plan_outdated = 1
            WHERE EXISTS (SELECT 1 FROM allocations a WHERE a.schedule_id = schedules.id)
            """
        )


def new_session_timestamps():
    """Return (created_at, expires_at) ISO timestamps."""
    now = datetime.now(timezone.utc)
    expires = now + timedelta(hours=SESSION_TTL_HOURS)
    return now.isoformat(), expires.isoformat()


def init_db():
    """Create schema, apply migrations, and seed demo accounts if enabled."""
    conn = get_connection()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                full_name TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                role TEXT NOT NULL DEFAULT 'student' CHECK (role IN ('admin', 'staff', 'student')),
                student_id TEXT NOT NULL DEFAULT '',
                student_id_approved INTEGER NOT NULL DEFAULT 0,
                is_demo INTEGER NOT NULL DEFAULT 0,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS students (
                id TEXT PRIMARY KEY,
                prn_no TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL,
                branch TEXT NOT NULL,
                division TEXT NOT NULL DEFAULT 'A',
                semester TEXT NOT NULL DEFAULT '1',
                subject_code TEXT NOT NULL DEFAULT '',
                extra_info TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS halls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_number TEXT UNIQUE NOT NULL,
                rows INTEGER NOT NULL CHECK (rows BETWEEN 1 AND 50),
                columns INTEGER NOT NULL CHECK (columns BETWEEN 1 AND 50),
                total_capacity INTEGER NOT NULL CHECK (total_capacity > 0),
                room_type TEXT NOT NULL DEFAULT 'Exam Hall',
                status TEXT NOT NULL DEFAULT 'available' CHECK (status IN ('available', 'maintenance'))
            );

            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                exam_date TEXT NOT NULL,
                exam_time TEXT NOT NULL,
                duration_minutes INTEGER NOT NULL DEFAULT 180 CHECK (duration_minutes > 0),
                subject TEXT NOT NULL,
                branch TEXT NOT NULL DEFAULT 'All Branches',
                exam_type TEXT NOT NULL DEFAULT 'Theory',
                plan_outdated INTEGER NOT NULL DEFAULT 0,
                last_allocated_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS allocations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                schedule_id INTEGER NOT NULL,
                student_id TEXT NOT NULL,
                hall_id INTEGER NOT NULL,
                row_num INTEGER NOT NULL,
                col_num INTEGER NOT NULL,
                seat_label TEXT NOT NULL,
                FOREIGN KEY (schedule_id) REFERENCES schedules(id) ON DELETE CASCADE,
                FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
                FOREIGN KEY (hall_id) REFERENCES halls(id) ON DELETE CASCADE,
                UNIQUE (schedule_id, student_id),
                UNIQUE (schedule_id, hall_id, row_num, col_num)
            );

            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT NOT NULL DEFAULT 'info',
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                actor TEXT NOT NULL DEFAULT 'System',
                created_at TEXT NOT NULL
            );
            """
        )

        # Lightweight migrations for any older exam_allocator.db
        _ensure_column(conn, "users", "student_id", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "users", "student_id_approved", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "users", "is_demo", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "sessions", "expires_at", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "schedules", "duration_minutes", "INTEGER NOT NULL DEFAULT 180")
        _ensure_column(conn, "schedules", "plan_outdated", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "schedules", "last_allocated_at", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "halls", "room_type", "TEXT NOT NULL DEFAULT 'Exam Hall'")
        _ensure_column(conn, "halls", "status", "TEXT NOT NULL DEFAULT 'available'")

        # Migrate legacy notifications rows into logs once if notifications table exists
        has_notif = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='notifications'"
        ).fetchone()
        log_count = conn.execute("SELECT COUNT(*) AS cnt FROM logs").fetchone()["cnt"]
        if has_notif and log_count == 0:
            conn.execute(
                "INSERT INTO logs (type, title, message, actor, created_at) "
                "SELECT type, title, message, actor, created_at FROM notifications"
            )

        conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);
            CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
            CREATE INDEX IF NOT EXISTS idx_students_branch ON students(branch);
            CREATE INDEX IF NOT EXISTS idx_alloc_schedule_room ON allocations(schedule_id, hall_id, row_num, col_num);
            CREATE INDEX IF NOT EXISTS idx_alloc_student ON allocations(student_id);
            """
        )

        now = datetime.now(timezone.utc).isoformat()
        if demo_accounts_enabled():
            demo_users = [
                ("Exam Administrator", "admin@examflow.edu", "admin", "", 1, 1, "admin123"),
                ("Hall Invigilator", "staff@examflow.edu", "staff", "", 1, 1, "staff123"),
                ("Aarav Sharma (Student)", "student@examflow.edu", "student", "2026CSE001", 1, 1, "student123"),
            ]
            for full_name, email, role, student_id, approved, is_demo, pwd in demo_users:
                existing = conn.execute("SELECT id, password_hash FROM users WHERE email = ?", (email,)).fetchone()
                if not existing:
                    conn.execute(
                        """
                        INSERT INTO users (full_name, email, role, student_id, student_id_approved, is_demo, password_hash, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (full_name, email, role, student_id, approved, is_demo, hash_password(pwd), now),
                    )
                else:
                    conn.execute(
                        "UPDATE users SET is_demo = 1, student_id_approved = ? WHERE id = ?",
                        (approved, existing["id"]),
                    )

        # Clean up expired sessions
        conn.execute("DELETE FROM sessions WHERE expires_at != '' AND expires_at < ?", (now,))

        if conn.execute("SELECT COUNT(*) AS cnt FROM logs").fetchone()["cnt"] == 0:
            add_log(conn, "info", "ExamFlow System Ready", "SQLite database initialized.", "System")

        conn.commit()
    finally:
        conn.close()
