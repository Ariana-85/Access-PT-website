"""Local AccessPT accounts, single-use invitations, and password verification."""
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path


DATABASE_PATH = Path(__file__).resolve().with_name("accesspt.db")
ROLES = ("patient", "therapist", "administrator")
PASSWORD_MIN_LENGTH = 12
PBKDF2_ITERATIONS = 600_000
PBKDF2_DKLEN = 32


@contextmanager
def connect():
    conn = sqlite3.connect(DATABASE_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA secure_delete = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def now_utc():
    return datetime.now(timezone.utc)


def init_auth_db():
    with connect() as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('patient', 'therapist', 'administrator')),
                patient_id INTEGER UNIQUE,
                therapist_id INTEGER UNIQUE,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                failed_attempts INTEGER NOT NULL DEFAULT 0,
                locked_until TEXT,
                CHECK (
                    (role = 'patient' AND patient_id IS NOT NULL AND therapist_id IS NULL) OR
                    (role = 'therapist' AND therapist_id IS NOT NULL AND patient_id IS NULL) OR
                    (role = 'administrator' AND patient_id IS NULL AND therapist_id IS NULL)
                )
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS account_invites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_hash TEXT NOT NULL UNIQUE,
                role TEXT NOT NULL CHECK (role IN ('patient', 'therapist')),
                patient_id INTEGER,
                therapist_id INTEGER,
                created_by INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                used_at TEXT,
                CHECK (
                    (role = 'patient' AND patient_id IS NOT NULL AND therapist_id IS NULL) OR
                    (role = 'therapist' AND therapist_id IS NOT NULL AND patient_id IS NULL)
                )
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_accounts_role ON user_accounts(role, is_active)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                occurred_at TEXT NOT NULL,
                actor_id INTEGER,
                action TEXT NOT NULL,
                resource_type TEXT NOT NULL,
                resource_id INTEGER,
                outcome TEXT NOT NULL CHECK (outcome IN ('success', 'failure'))
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_log_time ON audit_log(id DESC)")
    secure_database_permissions()


def secure_database_permissions():
    """Restrict the local SQLite database and sidecar files to the app owner."""
    if os.name != "posix":
        return True
    try:
        for path in (DATABASE_PATH, Path(str(DATABASE_PATH) + "-wal"), Path(str(DATABASE_PATH) + "-shm")):
            if path.exists():
                os.chmod(path, 0o600)
    except OSError:
        return False
    return True


def validate_username(username):
    username = str(username or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", username):
        raise ValueError("Use 3–32 letters, numbers, dots, underscores, or hyphens for the username.")
    return username


def hash_password(password):
    password = str(password or "")
    if len(password) < PASSWORD_MIN_LENGTH:
        raise ValueError(f"Use a password with at least {PASSWORD_MIN_LENGTH} characters.")
    if len(password) > 256:
        raise ValueError("Password is too long.")
    salt = os.urandom(16)
    derived = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS, dklen=PBKDF2_DKLEN
    )
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${derived.hex()}"


def verify_password(password, encoded):
    try:
        password = str(password or "")
        if len(password) > 256:
            return False
        scheme, iterations, salt_hex, expected_hex = encoded.split("$")
        salt, expected = bytes.fromhex(salt_hex), bytes.fromhex(expected_hex)
        if (scheme != "pbkdf2_sha256" or int(iterations) != PBKDF2_ITERATIONS
                or len(salt) != 16 or len(expected) != PBKDF2_DKLEN):
            return False
        derived = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, int(iterations), dklen=len(expected)
        )
        return hmac.compare_digest(derived, expected)
    except (ValueError, TypeError, MemoryError, AttributeError):
        return False


_DUMMY_SALT = bytes(16)
_DUMMY_HASH = f"pbkdf2_sha256${PBKDF2_ITERATIONS}${_DUMMY_SALT.hex()}$" + hashlib.pbkdf2_hmac(
    "sha256", b"unknown-account-placeholder", _DUMMY_SALT,
    PBKDF2_ITERATIONS, dklen=PBKDF2_DKLEN,
).hex()


def _insert_account(conn, username, password, role, patient_id=None, therapist_id=None):
    username = validate_username(username)
    if role not in ROLES:
        raise ValueError("Invalid account role.")
    if role == "patient" and patient_id is None:
        raise ValueError("Patient accounts must link to a patient profile.")
    if role == "therapist" and therapist_id is None:
        raise ValueError("Trainer accounts must link to a trainer profile.")
    if role == "administrator" and (patient_id is not None or therapist_id is not None):
        raise ValueError("Administrator accounts cannot be linked to a patient or trainer profile.")
    password_hash = hash_password(password)
    cursor = conn.execute("""
        INSERT INTO user_accounts (username, password_hash, role, patient_id, therapist_id, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (username, password_hash, role, patient_id, therapist_id, now_utc().isoformat()))
    return cursor.lastrowid


def create_initial_administrator(username, password):
    """Create the first administrator; intended for the local CLI bootstrap only."""
    with connect() as conn:
        exists = conn.execute(
            "SELECT 1 FROM user_accounts WHERE role = 'administrator' LIMIT 1"
        ).fetchone()
        if exists:
            raise ValueError("An administrator already exists.")
        return _insert_account(conn, username, password, "administrator")


def _account_dict(row):
    if not row:
        return None
    keys = ("id", "username", "role", "patient_id", "therapist_id", "is_active", "created_at")
    return {key: row[key] for key in keys if key in row.keys()}


def get_account(account_id):
    if not account_id:
        return None
    with connect() as conn:
        row = conn.execute("""
            SELECT id, username, role, patient_id, therapist_id, is_active, created_at
            FROM user_accounts WHERE id = ?
        """, (int(account_id),)).fetchone()
    return _account_dict(row)


def active_administrator_exists():
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM user_accounts WHERE role = 'administrator' AND is_active = 1 LIMIT 1"
        ).fetchone()
    return bool(row)


def authenticate(username, password):
    username = str(username or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", username):
        verify_password(password, _DUMMY_HASH)
        with connect() as conn:
            write_audit(conn, None, "login", "session", None, "failure")
        return None, "Username or password is incorrect."
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM user_accounts WHERE username = ? COLLATE NOCASE", (username,)
        ).fetchone()
        if row is None:
            verify_password(password, _DUMMY_HASH)
            write_audit(conn, None, "login", "session", None, "failure")
            return None, "Username or password is incorrect."
        if not row["is_active"]:
            verify_password(password, row["password_hash"])
            write_audit(conn, row["id"], "login", "session", None, "failure")
            return None, "Username or password is incorrect."
        if row["locked_until"]:
            try:
                if datetime.fromisoformat(row["locked_until"]) > now_utc():
                    write_audit(conn, row["id"], "login", "session", None, "failure")
                    return None, "Too many attempts. Wait 15 minutes and try again."
            except ValueError:
                pass
        if not verify_password(password, row["password_hash"]):
            failures = int(row["failed_attempts"]) + 1
            locked_until = (now_utc() + timedelta(minutes=15)).isoformat() if failures >= 8 else None
            conn.execute(
                "UPDATE user_accounts SET failed_attempts = ?, locked_until = ? WHERE id = ?",
                (0 if locked_until else failures, locked_until, row["id"]),
            )
            write_audit(conn, row["id"], "login", "session", None, "failure")
            return None, "Too many attempts. Wait 15 minutes and try again." if locked_until else "Username or password is incorrect."
        conn.execute(
            "UPDATE user_accounts SET failed_attempts = 0, locked_until = NULL WHERE id = ?",
            (row["id"],),
        )
        write_audit(conn, row["id"], "login", "session", None, "success")
        return _account_dict(row), None


def write_audit(conn, actor_id, action, resource_type, resource_id=None, outcome="success"):
    """Store security metadata only; never include patient names or message contents."""
    allowed_outcomes = {"success", "failure"}
    if outcome not in allowed_outcomes:
        outcome = "failure"
    conn.execute("""
        INSERT INTO audit_log (occurred_at, actor_id, action, resource_type, resource_id, outcome)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (now_utc().isoformat(), int(actor_id) if actor_id else None,
          str(action)[:64], str(resource_type)[:64],
          int(resource_id) if resource_id is not None else None, outcome))


def record_audit(actor_id, action, resource_type, resource_id=None, outcome="success"):
    with connect() as conn:
        write_audit(conn, actor_id, action, resource_type, resource_id, outcome)


def list_audit_events(account_id, limit=200):
    limit = max(1, min(int(limit), 500))
    with connect() as conn:
        actor = conn.execute(
            "SELECT role, is_active FROM user_accounts WHERE id = ?", (int(account_id),)
        ).fetchone()
        if not actor or not actor["is_active"] or actor["role"] != "administrator":
            raise PermissionError("An active administrator account is required.")
        rows = conn.execute("""
            SELECT a.id, a.occurred_at, a.actor_id, u.username AS actor_username,
                   a.action, a.resource_type, a.resource_id, a.outcome
            FROM audit_log AS a LEFT JOIN user_accounts AS u ON u.id = a.actor_id
            ORDER BY a.id DESC LIMIT ?
        """, (limit,)).fetchall()
        return [dict(row) for row in rows]


def create_invite(role, record_id, created_by, days_valid=7):
    if role not in ("patient", "therapist"):
        raise ValueError("Only patient and trainer invitations can be created.")
    record_id = int(record_id)
    days_valid = max(1, min(int(days_valid), 30))
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = now_utc()
    with connect() as conn:
        creator = conn.execute(
            "SELECT role, is_active FROM user_accounts WHERE id = ?", (int(created_by),)
        ).fetchone()
        if not creator or creator["role"] != "administrator" or not creator["is_active"]:
            raise PermissionError("An active administrator account is required.")
        table, column = ("patients", "id") if role == "patient" else ("therapists", "id")
        if not conn.execute(f"SELECT 1 FROM {table} WHERE {column} = ?", (record_id,)).fetchone():
            raise ValueError("The selected profile does not exist.")
        conn.execute("""
            INSERT INTO account_invites
                (token_hash, role, patient_id, therapist_id, created_by, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (token_hash, role, record_id if role == "patient" else None,
              record_id if role == "therapist" else None, int(created_by),
              now.isoformat(), (now + timedelta(days=int(days_valid))).isoformat()))
        write_audit(conn, created_by, "invite.create", "account_invite", None)
    return token


def register_with_invite(token, username, password):
    token_hash = hashlib.sha256(str(token or "").strip().encode("utf-8")).hexdigest()
    with connect() as conn:
        invite = conn.execute(
            "SELECT * FROM account_invites WHERE token_hash = ?", (token_hash,)
        ).fetchone()
        if not invite or invite["used_at"]:
            raise ValueError("That registration code is invalid or already used.")
        try:
            expires = datetime.fromisoformat(invite["expires_at"])
        except ValueError:
            raise ValueError("That registration code is invalid or expired.") from None
        if expires <= now_utc():
            raise ValueError("That registration code has expired. Ask the clinic for a new one.")
        try:
            account_id = _insert_account(
                conn, username, password, invite["role"], invite["patient_id"], invite["therapist_id"]
            )
        except sqlite3.IntegrityError:
            raise ValueError("That username or linked profile already has an account.") from None
        conn.execute(
            "UPDATE account_invites SET used_at = ? WHERE id = ? AND used_at IS NULL",
            (now_utc().isoformat(), invite["id"]),
        )
        write_audit(conn, account_id, "account.register", "account", account_id)
        return account_id


def list_accounts(account_id):
    with connect() as conn:
        actor = conn.execute("SELECT role, is_active FROM user_accounts WHERE id = ?", (int(account_id),)).fetchone()
        if not actor or not actor["is_active"] or actor["role"] != "administrator":
            raise PermissionError("An active administrator account is required.")
        rows = conn.execute("""
            SELECT id, username, role, patient_id, therapist_id, is_active, created_at
            FROM user_accounts ORDER BY role, username
        """).fetchall()
    return [dict(row) for row in rows]


def set_account_active(account_id, active, changed_by):
    with connect() as conn:
        actor = conn.execute(
            "SELECT role, is_active FROM user_accounts WHERE id = ?", (int(changed_by),)
        ).fetchone()
        target = conn.execute(
            "SELECT role, is_active FROM user_accounts WHERE id = ?", (int(account_id),)
        ).fetchone()
        if not actor or actor["role"] != "administrator" or not actor["is_active"]:
            raise PermissionError("An active administrator account is required.")
        if not active and int(account_id) == int(changed_by):
            raise ValueError("Sign out or use another administrator account before disabling yourself.")
        if not target:
            raise ValueError("Account not found.")
        if not active and target["role"] == "administrator":
            count = conn.execute(
                "SELECT COUNT(*) FROM user_accounts WHERE role = 'administrator' AND is_active = 1"
            ).fetchone()[0]
            if count <= 1:
                raise ValueError("The last active administrator cannot be disabled.")
        conn.execute(
            "UPDATE user_accounts SET is_active = ? WHERE id = ?", (1 if active else 0, int(account_id))
        )
        write_audit(conn, changed_by, "account.enable" if active else "account.disable", "account", account_id)
