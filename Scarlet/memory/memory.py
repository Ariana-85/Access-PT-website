"""Local Scarlet memory. Store only structured, non-patient scheduling metadata."""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DATABASE_PATH = Path(__file__).resolve().with_name("scarlet_memory.db")
PERIODS = ("any", "morning", "afternoon")
DURATIONS = (60, 120, 180)
NOTE_CATEGORIES = ("preference", "workflow", "reference", "other")


def connect():
    return sqlite3.connect(DATABASE_PATH, timeout=5)


def init_memory():
    with connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL, role TEXT NOT NULL,
                message TEXT NOT NULL, created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS clinic_preferences (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                period TEXT NOT NULL, duration INTEGER NOT NULL
            )
        """)


def save_message(session_id, role, message):
    with connect() as conn:
        conn.execute(
            "INSERT INTO conversations (session_id, role, message, created_at) VALUES (?, ?, ?, ?)",
            (session_id, role, message, datetime.now(timezone.utc).isoformat()),
        )


def get_conversation(session_id, limit=20):
    with connect() as conn:
        rows = conn.execute(
            "SELECT role, message FROM conversations WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (session_id, max(1, min(int(limit), 100))),
        ).fetchall()
    return [{"role": role, "content": message} for role, message in reversed(rows)]


def clear_conversation(session_id):
    with connect() as conn:
        conn.execute("DELETE FROM conversations WHERE session_id = ?", (session_id,))


def remember_plan(session_id, plan, limit=20):
    # Never store free text, patient identifiers, dates, or clinical fields.
    summary = {"intent": plan["intent"], "source": plan["source"],
               "fields": list(plan["fields"])}
    save_message(session_id, "plan", json.dumps(summary))
    with connect() as conn:
        conn.execute("""
            DELETE FROM conversations WHERE session_id = ? AND id NOT IN (
                SELECT id FROM conversations WHERE session_id = ? ORDER BY id DESC LIMIT ?
            )
        """, (session_id, session_id, max(1, min(int(limit), 100))))


def recent_plans(session_id, limit=5):
    plans = []
    for item in get_conversation(session_id, limit):
        if item["role"] == "plan":
            try:
                plan = json.loads(item["content"])
                if isinstance(plan, dict):
                    plans.append(plan)
            except (ValueError, TypeError):
                continue
    return plans


def get_preferences():
    with connect() as conn:
        row = conn.execute("SELECT period, duration FROM clinic_preferences WHERE id = 1").fetchone()
    if row and row[0] in PERIODS and row[1] in DURATIONS:
        return {"period": row[0], "duration": row[1]}
    return {"period": "any", "duration": 60}


def save_preferences(period, duration):
    if period not in PERIODS or duration not in DURATIONS:
        raise ValueError("Unsupported scheduling preference")
    with connect() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO clinic_preferences (id, period, duration) VALUES (1, ?, ?)
        """, (period, duration))


def init_notes():
    with connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS explicit_notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL, owner TEXT NOT NULL, note TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'other', created_at TEXT NOT NULL
            )
        """)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(explicit_notes)")}
        if "category" not in columns:
            conn.execute("ALTER TABLE explicit_notes ADD COLUMN category TEXT NOT NULL DEFAULT 'other'")


def list_notes(scope, owner):
    with connect() as conn:
        return conn.execute(
            """SELECT id, category, note FROM explicit_notes
               WHERE scope = ? AND owner = ? ORDER BY category, id DESC LIMIT 20""",
            (scope, str(owner)),
        ).fetchall()


def add_note(scope, owner, note, category="other"):
    if scope not in ("personal", "client") or not str(owner):
        raise ValueError("Invalid memory scope")
    if category not in NOTE_CATEGORIES:
        raise ValueError("Choose a supported note category")
    note = note.strip()
    if not note or len(note) > 500:
        raise ValueError("Use a note between 1 and 500 characters")
    with connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM explicit_notes WHERE scope = ? AND owner = ?", (scope, str(owner))
        ).fetchone()[0]
        if count >= 20:
            raise ValueError("This profile already has 20 notes")
        conn.execute(
            """INSERT INTO explicit_notes (scope, owner, note, category, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (scope, str(owner), note, category, datetime.now(timezone.utc).isoformat()),
        )


def delete_note(scope, owner, note_id):
    with connect() as conn:
        conn.execute(
            "DELETE FROM explicit_notes WHERE scope = ? AND owner = ? AND id = ?",
            (scope, str(owner), int(note_id)),
        )
