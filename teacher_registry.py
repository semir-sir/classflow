"""Central approval registry for teacher accounts.

The registry is separate from each teacher's ClassFlow SQLite workspace so
pending and suspended users can never select or write into a teacher database.
"""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
REGISTRY_PATH = BASE_DIR / "data" / "teacher_registry.sqlite3"


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def _connect():
    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(REGISTRY_PATH)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def init_registry():
    with _connect() as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS teachers (
                telegram_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                course_name TEXT NOT NULL,
                phone TEXT NOT NULL DEFAULT '',
                credit_hours_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected','suspended')),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                reviewed_at TEXT
            )
        """)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_teacher_registry_status ON teachers(status, created_at)"
        )


def _account(row):
    if row is None:
        return None
    result = dict(row)
    result["credit_hours"] = json.loads(result.pop("credit_hours_json"))
    return result


def get_teacher(telegram_id):
    with _connect() as connection:
        row = connection.execute(
            "SELECT * FROM teachers WHERE telegram_id = ?", (int(telegram_id),)
        ).fetchone()
    return _account(row)


def add_configured_teacher(telegram_id, name, course_name, credit_hours):
    """Seed code-configured teachers as approved without reactivating revoked accounts."""
    now = _now()
    with _connect() as connection:
        connection.execute("""
            INSERT OR IGNORE INTO teachers
                (telegram_id, name, course_name, phone, credit_hours_json, status,
                 created_at, updated_at, reviewed_at)
            VALUES (?, ?, ?, '', ?, 'approved', ?, ?, ?)
        """, (
            int(telegram_id), str(name), str(course_name),
            json.dumps(credit_hours, sort_keys=True), now, now, now,
        ))
    return get_teacher(telegram_id)


def submit_registration(telegram_id, name, course_name, phone, credit_hours):
    """Create a pending request, or allow a rejected user to submit a fresh request."""
    now = _now()
    payload = (
        str(name).strip(), str(course_name).strip(), str(phone).strip(),
        json.dumps(credit_hours, sort_keys=True),
    )
    with _connect() as connection:
        existing = connection.execute(
            "SELECT status FROM teachers WHERE telegram_id = ?", (int(telegram_id),)
        ).fetchone()
        if existing and existing["status"] != "rejected":
            return existing["status"], get_teacher(telegram_id)
        if existing:
            connection.execute("""
                UPDATE teachers
                SET name=?, course_name=?, phone=?, credit_hours_json=?,
                    status='pending', updated_at=?, reviewed_at=NULL
                WHERE telegram_id=? AND status='rejected'
            """, (*payload, now, int(telegram_id)))
        else:
            connection.execute("""
                INSERT INTO teachers
                    (telegram_id, name, course_name, phone, credit_hours_json, status,
                     created_at, updated_at, reviewed_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, NULL)
            """, (int(telegram_id), *payload, now, now))
    return "pending", get_teacher(telegram_id)


def approve_teacher(telegram_id):
    now = _now()
    with _connect() as connection:
        cursor = connection.execute("""
            UPDATE teachers SET status='approved', updated_at=?, reviewed_at=?
            WHERE telegram_id=? AND status='pending'
        """, (now, now, int(telegram_id)))
        row = connection.execute(
            "SELECT * FROM teachers WHERE telegram_id=?", (int(telegram_id),)
        ).fetchone()
    return cursor.rowcount == 1, _account(row)


def reject_teacher(telegram_id):
    now = _now()
    with _connect() as connection:
        cursor = connection.execute("""
            UPDATE teachers SET status='rejected', updated_at=?, reviewed_at=?
            WHERE telegram_id=? AND status='pending'
        """, (now, now, int(telegram_id)))
        row = connection.execute(
            "SELECT * FROM teachers WHERE telegram_id=?", (int(telegram_id),)
        ).fetchone()
    return cursor.rowcount == 1, _account(row)


def suspend_teacher(telegram_id):
    now = _now()
    with _connect() as connection:
        cursor = connection.execute("""
            UPDATE teachers SET status='suspended', updated_at=?, reviewed_at=?
            WHERE telegram_id=? AND status='approved'
        """, (now, now, int(telegram_id)))
        row = connection.execute(
            "SELECT * FROM teachers WHERE telegram_id=?", (int(telegram_id),)
        ).fetchone()
    return cursor.rowcount == 1, _account(row)


def list_teachers(status):
    if status not in {"pending", "approved", "rejected", "suspended"}:
        raise ValueError("Unsupported teacher account status.")
    with _connect() as connection:
        rows = connection.execute(
            "SELECT * FROM teachers WHERE status=? ORDER BY created_at, name",
            (status,),
        ).fetchall()
    return [_account(row) for row in rows]


def teacher_counts():
    with _connect() as connection:
        rows = connection.execute(
            "SELECT status, COUNT(*) AS total FROM teachers GROUP BY status"
        ).fetchall()
    return {row["status"]: int(row["total"]) for row in rows}
