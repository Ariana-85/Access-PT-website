
import sqlite3
from pathlib import Path


DB_NAME = Path(__file__).resolve().with_name("accesspt.db")

VALID_FORM_STATUSES = ("Submitted", "In review", "Completed")


def connect_db():
    conn = sqlite3.connect(DB_NAME, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def init_portal_tables():
    conn = connect_db()

    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS portal_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                patient_id INTEGER NOT NULL,
                sender_account_id INTEGER NOT NULL,
                sender_role TEXT NOT NULL,
                sender_name TEXT NOT NULL,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(patient_id) REFERENCES patients(id)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS portal_forms (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                patient_id INTEGER NOT NULL,
                submitted_by INTEGER NOT NULL,
                category TEXT NOT NULL,
                details TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Submitted',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(patient_id) REFERENCES patients(id)
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_portal_messages_patient
            ON portal_messages(patient_id, created_at)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_portal_forms_patient
            ON portal_forms(patient_id, created_at)
        """)

        conn.commit()

    finally:
        conn.close()


def _get_account(conn, account_id):
    if account_id is None:
        raise PermissionError("You must sign in first.")

    account = conn.execute("""
        SELECT id, username, role, patient_id, therapist_id, is_active
        FROM user_accounts
        WHERE id = ?
    """, (int(account_id),)).fetchone()

    if not account or not account["is_active"]:
        raise PermissionError("This account is unavailable.")

    return dict(account)


def _therapist_patient_ids(conn, therapist_id):
    therapist = conn.execute(
        "SELECT name FROM therapists WHERE id = ?",
        (int(therapist_id),)
    ).fetchone()

    if not therapist:
        return []

    rows = conn.execute("""
        SELECT DISTINCT patient_id
        FROM appointments
        WHERE therapist = ?
          AND patient_id IS NOT NULL
    """, (therapist["name"],)).fetchall()

    return [row["patient_id"] for row in rows]


def _can_access_patient(conn, account, patient_id):
    patient_id = int(patient_id)

    if account["role"] == "administrator":
        return True

    if account["role"] == "patient":
        return account["patient_id"] == patient_id

    if account["role"] == "therapist":
        if not account["therapist_id"]:
            return False

        return patient_id in _therapist_patient_ids(
            conn, account["therapist_id"]
        )

    return False


def list_messages(account_id, patient_id):
    conn = connect_db()

    try:
        account = _get_account(conn, account_id)

        if not _can_access_patient(conn, account, patient_id):
            raise PermissionError(
                "You do not have permission to view this conversation."
            )

        rows = conn.execute("""
            SELECT id, patient_id, sender_account_id,
                   sender_role, sender_name, body, created_at
            FROM portal_messages
            WHERE patient_id = ?
            ORDER BY created_at ASC, id ASC
        """, (int(patient_id),)).fetchall()

        return [dict(row) for row in rows]

    finally:
        conn.close()


def send_message(account_id, patient_id, body):
    body = str(body or "").strip()

    if not body:
        raise ValueError("Please enter a message.")

    if len(body) > 2000:
        raise ValueError("Messages cannot exceed 2,000 characters.")

    conn = connect_db()

    try:
        account = _get_account(conn, account_id)

        if account["role"] not in (
            "administrator", "therapist", "patient"
        ):
            raise PermissionError("This account cannot send messages.")

        if not _can_access_patient(conn, account, patient_id):
            raise PermissionError(
                "You do not have permission to message this patient."
            )

        patient = conn.execute(
            "SELECT id FROM patients WHERE id = ?",
            (int(patient_id),)
        ).fetchone()

        if not patient:
            raise ValueError("Patient profile not found.")

        if account["role"] == "patient":
            sender_name = conn.execute(
                "SELECT name FROM patients WHERE id = ?",
                (int(patient_id),)
            ).fetchone()["name"]
        elif account["role"] == "therapist":
            sender_name = conn.execute(
                "SELECT name FROM therapists WHERE id = ?",
                (int(account["therapist_id"]),)
            ).fetchone()["name"]
        else:
            sender_name = account["username"]

        conn.execute("""
            INSERT INTO portal_messages (
                patient_id,
                sender_account_id,
                sender_role,
                sender_name,
                body
            )
            VALUES (?, ?, ?, ?, ?)
        """, (
            int(patient_id),
            int(account_id),
            account["role"],
            sender_name,
            body
        ))

        conn.commit()
        return True

    finally:
        conn.close()


def list_forms(account_id):
    conn = connect_db()

    try:
        account = _get_account(conn, account_id)

        if account["role"] == "administrator":
            rows = conn.execute("""
                SELECT f.*, p.name AS patient_name
                FROM portal_forms f
                JOIN patients p ON p.id = f.patient_id
                ORDER BY f.created_at DESC, f.id DESC
            """).fetchall()

        elif account["role"] == "patient":
            rows = conn.execute("""
                SELECT f.*, p.name AS patient_name
                FROM portal_forms f
                JOIN patients p ON p.id = f.patient_id
                WHERE f.patient_id = ?
                ORDER BY f.created_at DESC, f.id DESC
            """, (int(account["patient_id"]),)).fetchall()

        elif account["role"] == "therapist":
            patient_ids = _therapist_patient_ids(
                conn, account["therapist_id"]
            )

            if not patient_ids:
                return []

            placeholders = ",".join("?" for _ in patient_ids)

            rows = conn.execute(f"""
                SELECT f.*, p.name AS patient_name
                FROM portal_forms f
                JOIN patients p ON p.id = f.patient_id
                WHERE f.patient_id IN ({placeholders})
                ORDER BY f.created_at DESC, f.id DESC
            """, patient_ids).fetchall()

        else:
            raise PermissionError("This account cannot view forms.")

        return [dict(row) for row in rows]

    finally:
        conn.close()


def submit_form(account_id, category, details):
    category = str(category or "").strip()
    details = str(details or "").strip()

    if not category:
        raise ValueError("Choose a form category.")

    if len(category) > 100:
        raise ValueError("The form category is too long.")

    if not details:
        raise ValueError("Please enter the form details.")

    if len(details) > 3000:
        raise ValueError("Form details cannot exceed 3,000 characters.")

    conn = connect_db()

    try:
        account = _get_account(conn, account_id)

        if account["role"] != "patient" or not account["patient_id"]:
            raise PermissionError(
                "Only a patient account can submit a patient form."
            )

        patient = conn.execute(
            "SELECT id FROM patients WHERE id = ?",
            (int(account["patient_id"]),)
        ).fetchone()

        if not patient:
            raise PermissionError("Your linked patient profile is unavailable.")

        conn.execute("""
            INSERT INTO portal_forms (
                patient_id,
                submitted_by,
                category,
                details,
                status
            )
            VALUES (?, ?, ?, ?, 'Submitted')
        """, (
            int(account["patient_id"]),
            int(account_id),
            category,
            details
        ))

        conn.commit()
        return True

    finally:
        conn.close()


def update_form_status(account_id, form_id, status):
    status = str(status or "").strip()

    if status not in VALID_FORM_STATUSES:
        raise ValueError("Choose a valid form status.")

    conn = connect_db()

    try:
        account = _get_account(conn, account_id)

        if account["role"] not in ("administrator", "therapist"):
            raise PermissionError(
                "Only staff can update form statuses."
            )

        form = conn.execute("""
            SELECT id, patient_id
            FROM portal_forms
            WHERE id = ?
        """, (int(form_id),)).fetchone()

        if not form:
            raise ValueError("Form not found.")

        if not _can_access_patient(
            conn, account, form["patient_id"]
        ):
            raise PermissionError(
                "You cannot update this patient's form."
            )

        conn.execute("""
            UPDATE portal_forms
            SET status = ?
            WHERE id = ?
        """, (status, int(form_id)))

        conn.commit()
        return True

    finally:
        conn.close()


def visible_patients(account_id):
    conn = connect_db()

    try:
        account = _get_account(conn, account_id)

        if account["role"] == "administrator":
            rows = conn.execute("""
                SELECT id, name
                FROM patients
                ORDER BY name COLLATE NOCASE
            """).fetchall()

        elif account["role"] == "therapist":
            patient_ids = _therapist_patient_ids(
                conn, account["therapist_id"]
            )

            if not patient_ids:
                return []

            placeholders = ",".join("?" for _ in patient_ids)

            rows = conn.execute(f"""
                SELECT id, name
                FROM patients
                WHERE id IN ({placeholders})
                ORDER BY name COLLATE NOCASE
            """, patient_ids).fetchall()

        else:
            raise PermissionError(
                "This account cannot view the staff patient list."
            )

        return [dict(row) for row in rows]

    finally:
        conn.close()
