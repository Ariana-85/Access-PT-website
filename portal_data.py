"""Role-scoped messages and patient-submitted forms for the AccessPT portals."""
import sqlite3
from datetime import datetime, timezone

import access_auth


def init_portal_tables():
    with access_auth.connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS portal_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                patient_id INTEGER NOT NULL,
                sender_account_id INTEGER NOT NULL,
                sender_role TEXT NOT NULL CHECK (sender_role IN ('patient', 'therapist', 'administrator')),
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_portal_messages_patient ON portal_messages(patient_id, id)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS patient_form_submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                patient_id INTEGER NOT NULL,
                submitted_by_account_id INTEGER NOT NULL,
                category TEXT NOT NULL,
                details TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Submitted'
                    CHECK (status IN ('Submitted', 'In review', 'Completed')),
                created_at TEXT NOT NULL,
                reviewed_by_account_id INTEGER,
                reviewed_at TEXT
            )
        """)


def _active_actor(conn, account_id):
    actor = conn.execute(
        "SELECT id, role, patient_id, therapist_id, is_active FROM user_accounts WHERE id = ?",
        (int(account_id),),
    ).fetchone()
    if not actor or not actor["is_active"]:
        raise PermissionError("An active account is required.")
    return actor


def _therapist_name(conn, actor):
    therapist = conn.execute(
        "SELECT id, name FROM therapists WHERE id = ?", (actor["therapist_id"],)
    ).fetchone()
    if not therapist:
        raise PermissionError("The linked trainer profile is unavailable.")
    count = conn.execute("SELECT COUNT(*) FROM therapists WHERE name = ?", (therapist["name"],)).fetchone()[0]
    if count != 1:
        raise PermissionError("Duplicate trainer names must be resolved before accessing patient threads.")
    return therapist["name"]


def _can_access_patient(conn, actor, patient_id):
    patient_id = int(patient_id)
    if not conn.execute("SELECT 1 FROM patients WHERE id = ?", (patient_id,)).fetchone():
        return False
    if actor["role"] == "administrator":
        return True
    if actor["role"] == "patient":
        return actor["patient_id"] == patient_id
    if actor["role"] == "therapist":
        name = _therapist_name(conn, actor)
        return bool(conn.execute(
            "SELECT 1 FROM appointments WHERE patient_id = ? AND therapist = ? LIMIT 1",
            (patient_id, name),
        ).fetchone())
    return False


def visible_patients(account_id):
    with access_auth.connect() as conn:
        actor = _active_actor(conn, account_id)
        if actor["role"] == "administrator":
            rows = conn.execute("SELECT id, name FROM patients ORDER BY name").fetchall()
        elif actor["role"] == "patient":
            rows = conn.execute(
                "SELECT id, name FROM patients WHERE id = ?", (actor["patient_id"],)
            ).fetchall()
        else:
            name = _therapist_name(conn, actor)
            rows = conn.execute("""
                SELECT DISTINCT p.id, p.name
                FROM patients AS p
                JOIN appointments AS a ON a.patient_id = p.id
                WHERE a.therapist = ? ORDER BY p.name
            """, (name,)).fetchall()
        return [dict(row) for row in rows]


def list_messages(account_id, patient_id):
    with access_auth.connect() as conn:
        actor = _active_actor(conn, account_id)
        if not _can_access_patient(conn, actor, patient_id):
            raise PermissionError("This account cannot open that patient conversation.")
        rows = conn.execute("""
            SELECT m.id, m.patient_id, m.sender_account_id, m.sender_role,
                   m.body, m.created_at, u.username AS sender_name
            FROM portal_messages AS m
            JOIN user_accounts AS u ON u.id = m.sender_account_id
            WHERE m.patient_id = ? ORDER BY m.id
        """, (int(patient_id),)).fetchall()
        return [dict(row) for row in rows]


def send_message(account_id, patient_id, body):
    body = str(body or "").strip()
    if not body or len(body) > 2000:
        raise ValueError("Enter a message between 1 and 2,000 characters.")
    with access_auth.connect() as conn:
        actor = _active_actor(conn, account_id)
        if not _can_access_patient(conn, actor, patient_id):
            raise PermissionError("This account cannot send to that patient conversation.")
        conn.execute("""
            INSERT INTO portal_messages (patient_id, sender_account_id, sender_role, body, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (int(patient_id), actor["id"], actor["role"], body,
              datetime.now(timezone.utc).isoformat()))
        access_auth.write_audit(conn, actor["id"], "message.send", "patient_thread", int(patient_id))


def submit_form(account_id, category, details):
    details = str(details or "").strip()
    allowed = {
        "Profile correction", "Accessibility or communication needs",
        "Appointment question", "Other",
    }
    if category not in allowed:
        raise ValueError("Choose one of the available form types.")
    if not details or len(details) > 3000:
        raise ValueError("Enter details between 1 and 3,000 characters.")
    with access_auth.connect() as conn:
        actor = _active_actor(conn, account_id)
        if (actor["role"] != "patient" or not actor["patient_id"]
                or not _can_access_patient(conn, actor, actor["patient_id"])):
            raise PermissionError("Only a patient account can submit this form.")
        conn.execute("""
            INSERT INTO patient_form_submissions
                (patient_id, submitted_by_account_id, category, details, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (actor["patient_id"], actor["id"], category, details,
              datetime.now(timezone.utc).isoformat()))
        access_auth.write_audit(conn, actor["id"], "form.submit", "patient_form", None)


def list_forms(account_id):
    with access_auth.connect() as conn:
        actor = _active_actor(conn, account_id)
        if actor["role"] == "administrator":
            rows = conn.execute("""
                SELECT f.*, p.name AS patient_name
                FROM patient_form_submissions AS f
                JOIN patients AS p ON p.id = f.patient_id
                ORDER BY f.id DESC
            """).fetchall()
        elif actor["role"] == "patient":
            rows = conn.execute("""
                SELECT f.*, p.name AS patient_name
                FROM patient_form_submissions AS f
                JOIN patients AS p ON p.id = f.patient_id
                WHERE f.patient_id = ? ORDER BY f.id DESC
            """, (actor["patient_id"],)).fetchall()
        else:
            name = _therapist_name(conn, actor)
            rows = conn.execute("""
                SELECT DISTINCT f.*, p.name AS patient_name
                FROM patient_form_submissions AS f
                JOIN patients AS p ON p.id = f.patient_id
                JOIN appointments AS a ON a.patient_id = p.id
                WHERE a.therapist = ? ORDER BY f.id DESC
            """, (name,)).fetchall()
        return [dict(row) for row in rows]


def update_form_status(account_id, form_id, status):
    if status not in ("In review", "Completed"):
        raise ValueError("Choose a supported review status.")
    with access_auth.connect() as conn:
        actor = _active_actor(conn, account_id)
        if actor["role"] not in ("therapist", "administrator"):
            raise PermissionError("Staff permission is required to review forms.")
        form = conn.execute(
            "SELECT patient_id FROM patient_form_submissions WHERE id = ?", (int(form_id),)
        ).fetchone()
        if not form or not _can_access_patient(conn, actor, form["patient_id"]):
            raise PermissionError("This account cannot review that form.")
        conn.execute("""
            UPDATE patient_form_submissions
            SET status = ?, reviewed_by_account_id = ?, reviewed_at = ?
            WHERE id = ?
        """, (status, actor["id"], datetime.now(timezone.utc).isoformat(), int(form_id)))
        access_auth.write_audit(conn, actor["id"], "form.update_status", "patient_form", int(form_id))
