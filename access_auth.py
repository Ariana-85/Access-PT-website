
import sqlite3
import hashlib
import secrets
import hmac
import os
import re
from pathlib import Path
from datetime import datetime, timedelta, timezone

DB_PATH = Path(__file__).resolve().with_name("accesspt.db")

PBKDF2_ITERATIONS = 600_000
MIN_PASSWORD_LENGTH = 12
VALID_ROLES = {"administrator", "therapist", "patient"}


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA secure_delete = ON")
    return conn


def _utc_now():
    return datetime.now(timezone.utc)


def _hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS
    )
    return (
        "pbkdf2_sha256${}${}${}".format(
            PBKDF2_ITERATIONS,
            salt.hex(),
            digest.hex()
        )
    )


def _verify_password(password, stored):
    try:
        algorithm, iterations, salt_hex, digest_hex = stored.split("$")
        if algorithm != "pbkdf2_sha256":
            return False

        expected = bytes.fromhex(digest_hex)
        actual = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iterations)
        )
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError, AttributeError):
        return False


def _hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def init_auth_db():
    with connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL
                    CHECK(role IN ('administrator', 'therapist', 'patient')),
                patient_id INTEGER,
                therapist_id INTEGER,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                FOREIGN KEY(patient_id) REFERENCES patients(id),
                FOREIGN KEY(therapist_id) REFERENCES therapists(id)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS account_invites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_hash TEXT NOT NULL UNIQUE,
                role TEXT NOT NULL,
                patient_id INTEGER,
                therapist_id INTEGER,
                created_by INTEGER,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                used_at TEXT,
                FOREIGN KEY(created_by) REFERENCES user_accounts(id)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER,
                action TEXT NOT NULL,
                resource_type TEXT NOT NULL,
                resource_id INTEGER,
                outcome TEXT NOT NULL DEFAULT 'success',
                occurred_at TEXT NOT NULL,
                FOREIGN KEY(account_id) REFERENCES user_accounts(id)
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_audit_occurred
            ON audit_events(occurred_at)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_invites_token
            ON account_invites(token_hash)
        """)


def get_account(account_id):
    if account_id is None:
        return None

    with connect() as conn:
        row = conn.execute("""
            SELECT id, username, role, patient_id, therapist_id,
                   is_active, created_at
            FROM user_accounts
            WHERE id = ?
        """, (int(account_id),)).fetchone()

    return dict(row) if row else None


def active_administrator_exists():
    with connect() as conn:
        row = conn.execute("""
            SELECT 1 FROM user_accounts
            WHERE role = 'administrator' AND is_active = 1
            LIMIT 1
        """).fetchone()
    return bool(row)


def authenticate(username, password):
    username = str(username or "").strip()
    password = str(password or "")

    if not username or not password:
        return None, "Enter your username and password."

    with connect() as conn:
        row = conn.execute("""
            SELECT * FROM user_accounts
            WHERE username = ? COLLATE NOCASE
        """, (username,)).fetchone()

    if not row:
        return None, "Invalid username or password."

    if not _verify_password(password, row["password_hash"]):
        return None, "Invalid username or password."

    if not row["is_active"]:
        return None, "This account is disabled. Contact an administrator."

    account = {
        "id": row["id"],
        "username": row["username"],
        "role": row["role"],
        "patient_id": row["patient_id"],
        "therapist_id": row["therapist_id"],
        "is_active": bool(row["is_active"]),
    }

    record_audit(account["id"], "session.login", "session")
    return account, None


def register_with_invite(invite, username, password):
    invite = str(invite or "").strip()
    username = str(username or "").strip()
    password = str(password or "")

    if not invite:
        raise ValueError("Enter an invitation code.")

    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", username):
        raise ValueError(
            "Username must be 3–32 characters and use only letters, numbers, dots, underscores, or hyphens."
        )

    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError("Password must contain at least 12 characters.")

    if len(password) > 256:
        raise ValueError("Password is too long.")

    token_hash = _hash_token(invite)
    now = _utc_now()
    now_text = now.isoformat()

    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")

        invite_row = conn.execute("""
            SELECT * FROM account_invites
            WHERE token_hash = ?
              AND used_at IS NULL
              AND expires_at > ?
        """, (token_hash, now_text)).fetchone()

        if not invite_row:
            raise ValueError("Invitation code is invalid, expired, or already used.")

        if conn.execute(
            "SELECT 1 FROM user_accounts WHERE username = ? COLLATE NOCASE",
            (username,)
        ).fetchone():
            raise ValueError("That username is already taken.")

        role = invite_row["role"]
        patient_id = invite_row["patient_id"]
        therapist_id = invite_row["therapist_id"]

        if role == "patient":
            if not patient_id or not conn.execute(
                "SELECT 1 FROM patients WHERE id = ?", (patient_id,)
            ).fetchone():
                raise ValueError("The linked patient profile no longer exists.")

            if conn.execute(
                "SELECT 1 FROM user_accounts WHERE patient_id = ?",
                (patient_id,)
            ).fetchone():
                raise ValueError("That patient profile already has an account.")

        elif role == "therapist":
            if not therapist_id or not conn.execute(
                "SELECT 1 FROM therapists WHERE id = ?", (therapist_id,)
            ).fetchone():
                raise ValueError("The linked trainer profile no longer exists.")

            if conn.execute(
                "SELECT 1 FROM user_accounts WHERE therapist_id = ?",
                (therapist_id,)
            ).fetchone():
                raise ValueError("That trainer profile already has an account.")

        else:
            raise ValueError("This invitation has an invalid role.")

        cursor = conn.execute("""
            INSERT INTO user_accounts (
                username, password_hash, role,
                patient_id, therapist_id, is_active, created_at
            )
            VALUES (?, ?, ?, ?, ?, 1, ?)
        """, (
            username,
            _hash_password(password),
            role,
            patient_id,
            therapist_id,
            now_text
        ))

        conn.execute("""
            UPDATE account_invites
            SET used_at = ?
            WHERE id = ? AND used_at IS NULL
        """, (now_text, invite_row["id"]))

        account_id = cursor.lastrowid

        conn.execute("""
            INSERT INTO audit_events
                (account_id, action, resource_type, occurred_at)
            VALUES (?, 'account.register', 'account', ?)
        """, (account_id, now_text))

        return account_id


def create_invite(role, profile_id, created_by):
    if role not in {"patient", "therapist"}:
        raise ValueError("Invitations can only be created for patient or therapist accounts.")

    if not profile_id:
        raise ValueError("Select a profile.")

    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")

        admin = conn.execute("""
            SELECT role, is_active FROM user_accounts WHERE id = ?
        """, (int(created_by),)).fetchone()

        if not admin or admin["role"] != "administrator" or not admin["is_active"]:
            raise PermissionError("An active administrator account is required.")

        patient_id = int(profile_id) if role == "patient" else None
        therapist_id = int(profile_id) if role == "therapist" else None

        if role == "patient":
            exists = conn.execute(
                "SELECT 1 FROM patients WHERE id = ?", (patient_id,)
            ).fetchone()
            linked = conn.execute(
                "SELECT 1 FROM user_accounts WHERE patient_id = ?", (patient_id,)
            ).fetchone()
        else:
            exists = conn.execute(
                "SELECT 1 FROM therapists WHERE id = ?", (therapist_id,)
            ).fetchone()
            linked = conn.execute(
                "SELECT 1 FROM user_accounts WHERE therapist_id = ?", (therapist_id,)
            ).fetchone()

        if not exists:
            raise ValueError("That profile does not exist.")

        if linked:
            raise ValueError("That profile already has an account.")

        token = secrets.token_urlsafe(32)
        now = _utc_now()

        conn.execute("""
            INSERT INTO account_invites (
                token_hash, role, patient_id, therapist_id,
                created_by, created_at, expires_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            _hash_token(token),
            role,
            patient_id,
            therapist_id,
            int(created_by),
            now.isoformat(),
            (now + timedelta(days=7)).isoformat()
        ))

        conn.execute("""
            INSERT INTO audit_events
                (account_id, action, resource_type, occurred_at)
            VALUES (?, 'account.invite.create', 'invitation', ?)
        """, (int(created_by), now.isoformat()))

        return token


def write_audit(conn, account_id, action, resource_type, resource_id=None):
    conn.execute("""
        INSERT INTO audit_events (
            account_id, action, resource_type, resource_id,
            outcome, occurred_at
        )
        VALUES (?, ?, ?, ?, 'success', ?)
    """, (
        account_id,
        str(action)[:100],
        str(resource_type)[:100],
        resource_id,
        _utc_now().isoformat()
    ))


def record_audit(account_id, action, resource_type, resource_id=None):
    with connect() as conn:
        write_audit(
            conn,
            account_id,
            action,
            resource_type,
            resource_id
        )


def list_accounts(actor_id):
    with connect() as conn:
        admin = conn.execute("""
            SELECT role, is_active FROM user_accounts WHERE id = ?
        """, (int(actor_id),)).fetchone()

        if not admin or admin["role"] != "administrator" or not admin["is_active"]:
            raise PermissionError("Administrator permission is required.")

        rows = conn.execute("""
            SELECT id, username, role, patient_id, therapist_id,
                   is_active, created_at
            FROM user_accounts
            ORDER BY id
        """).fetchall()

    return [dict(row) for row in rows]


def set_account_active(account_id, is_active, actor_id):
    account_id = int(account_id)
    actor_id = int(actor_id)

    if account_id == actor_id and not is_active:
        raise ValueError("You cannot disable your own account.")

    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")

        admin = conn.execute("""
            SELECT role, is_active FROM user_accounts WHERE id = ?
        """, (actor_id,)).fetchone()

        if not admin or admin["role"] != "administrator" or not admin["is_active"]:
            raise PermissionError("Administrator permission is required.")

        target = conn.execute("""
            SELECT id FROM user_accounts WHERE id = ?
        """, (account_id,)).fetchone()

        if not target:
            raise ValueError("Account not found.")

        conn.execute("""
            UPDATE user_accounts SET is_active = ? WHERE id = ?
        """, (1 if is_active else 0, account_id))

        write_audit(
            conn,
            actor_id,
            "account.enable" if is_active else "account.disable",
            "account",
            account_id
        )


def list_audit_events(actor_id, limit=100):
    limit = max(1, min(int(limit), 500))

    with connect() as conn:
        admin = conn.execute("""
            SELECT role, is_active FROM user_accounts WHERE id = ?
        """, (int(actor_id),)).fetchone()

        if not admin or admin["role"] != "administrator" or not admin["is_active"]:
            raise PermissionError("Administrator permission is required.")

        rows = conn.execute("""
            SELECT
                audit_events.id,
                audit_events.occurred_at,
                user_accounts.username AS actor_username,
                audit_events.action,
                audit_events.resource_type,
                audit_events.resource_id,
                audit_events.outcome
            FROM audit_events
            LEFT JOIN user_accounts
                ON user_accounts.id = audit_events.account_id
            ORDER BY audit_events.id DESC
            LIMIT ?
        """, (limit,)).fetchall()

    return [dict(row) for row in rows]


def secure_database_permissions():
    try:
        if not DB_PATH.exists():
            return False

        os.chmod(DB_PATH, 0o600)

        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(DB_PATH) + suffix)
            if sidecar.exists():
                os.chmod(sidecar, 0o600)

        return True
    except OSError:
        return False
