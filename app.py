import streamlit as st
import streamlit.components.v1 as components
import sqlite3
import requests
import time
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))

import access_auth
import portal_data
from Scarlet import ScarletBrain, clinic_now, clinic_today, empathy_prefix, read_day, read_time, read_duration
from clinic_insights import build_insights, cancellation_rate, summarize_insights
from scarlet_reliability import run_reliability_checks
from scarlet_multimodal import extract_attachment, local_vision_models, analyze_attachment, pull_vision_model
from therapist_matching import (
    SPECIALTIES, ACCOMMODATIONS, read_accommodations, encode_accommodations,
    can_fit, match_details, rank_therapists, match_description,
)
from scheduling_rules import (
    SESSION_DURATIONS, OPEN_TIME, CLOSE_TIME, HOURS_LABEL,
    normalize_session_duration, is_valid_session_duration, within_gym_hours,
)
import re
import calendar as pycalendar
import hashlib
import base64
import importlib.util
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

DB_NAME = Path(__file__).resolve().with_name("accesspt.db")
OLLAMA_URL = "http://localhost:11434/api/chat"
MODEL = "llama3.2"

st.set_page_config(
    page_title="AccessPT AI",
    page_icon="♿",
    layout="wide",
    initial_sidebar_state="expanded"
)


def connect_db():
    conn = sqlite3.connect(DB_NAME, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA secure_delete = ON")
    return conn


def _require_admin_write():
    account_id = st.session_state.get("auth_user_id")
    account = access_auth.get_account(account_id)
    if not account or account.get("role") != "administrator" or not account.get("is_active"):
        raise PermissionError("An active administrator account is required.")
    return account


def _clean_text(value, label, maximum, allow_blank=True):
    value = str(value or "").strip()
    if (not allow_blank and not value) or len(value) > maximum or any(ord(char) < 32 and char not in "\n\t" for char in value):
        raise ValueError(f"{label} must be {'1–' if not allow_blank else '0–'}{maximum} characters and contain no control characters.")
    return value


def initialize_database():
    conn = connect_db()
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS patients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            age INTEGER,
            diagnoses TEXT,
            mobility TEXT,
            transfer TEXT,
            wheelchair_type TEXT,
            communication_needs TEXT,
            medical_considerations TEXT,
            appointment_length INTEGER DEFAULT 60,
            equipment_notes TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS therapists (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            specialty TEXT,
            availability TEXT,
            appointment_duration INTEGER DEFAULT 60
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS appointments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id INTEGER,
            appointment_date TEXT NOT NULL,
            appointment_time TEXT NOT NULL,
            therapist TEXT,
            duration INTEGER,
            status TEXT DEFAULT 'Available',
            FOREIGN KEY(patient_id) REFERENCES patients(id)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS scarlet_user_preferences (
            account_id INTEGER PRIMARY KEY,
            preferred_name TEXT NOT NULL DEFAULT '',
            reply_style TEXT NOT NULL DEFAULT 'Preppy and upbeat',
            large_targets INTEGER NOT NULL DEFAULT 0,
            reduce_motion INTEGER NOT NULL DEFAULT 0,
            auto_speak INTEGER NOT NULL DEFAULT 1,
            theme TEXT NOT NULL DEFAULT 'Dark'
        )
    """)

    if not conn.in_transaction:
        cursor.execute("BEGIN IMMEDIATE")
    patient_columns = {
        row["name"] for row in cursor.execute("PRAGMA table_info(patients)")
    }
    for column in ("communication_needs", "requested_specialty", "requested_accommodations"):
        if column not in patient_columns:
            cursor.execute(f"ALTER TABLE patients ADD COLUMN {column} TEXT")
    therapist_columns = {row["name"] for row in cursor.execute("PRAGMA table_info(therapists)")}
    if "supported_accommodations" not in therapist_columns:
        cursor.execute("ALTER TABLE therapists ADD COLUMN supported_accommodations TEXT")
    preference_columns = {row["name"] for row in cursor.execute("PRAGMA table_info(scarlet_user_preferences)")}
    if "theme" not in preference_columns:
        cursor.execute("ALTER TABLE scarlet_user_preferences ADD COLUMN theme TEXT NOT NULL DEFAULT 'Dark'")

    # All trainers share the gym's fixed schedule and session options.
    cursor.execute(
        "UPDATE therapists SET availability = ?, appointment_duration = ?",
        (HOURS_LABEL, max(SESSION_DURATIONS)),
    )
    # This facility offers physical therapy only. Normalize legacy specialties
    # so matching and existing profiles follow the current service scope.
    cursor.execute("UPDATE therapists SET specialty = 'Physical Therapy'")
    cursor.execute(
        "UPDATE patients SET requested_specialty = NULL "
        "WHERE requested_specialty IS NOT NULL AND requested_specialty != 'Physical Therapy'"
    )

    conn.commit()
    conn.close()


initialize_database()
access_auth.init_auth_db()
portal_data.init_portal_tables()


def get_scarlet_user_preferences(account_id):
    defaults = {
        "preferred_name": "", "reply_style": "Preppy and upbeat",
        "large_targets": 0, "reduce_motion": 0, "auto_speak": 1, "theme": "Dark",
    }
    conn = connect_db()
    try:
        row = conn.execute(
            "SELECT preferred_name, reply_style, large_targets, reduce_motion, auto_speak, theme "
            "FROM scarlet_user_preferences WHERE account_id = ?", (int(account_id),)
        ).fetchone()
        if row:
            defaults.update(dict(row))
        return defaults
    finally:
        conn.close()


def save_scarlet_user_preferences(account_id, preferred_name, reply_style,
                                  large_targets, reduce_motion, auto_speak, theme):
    if reply_style not in ("Preppy and upbeat", "Calm and gentle", "Direct and concise"):
        raise ValueError("Choose one of the available reply styles.")
    if theme not in ("Dark", "Light"):
        raise ValueError("Choose Dark or Light appearance.")
    preferred_name = str(preferred_name or "").strip()[:60]
    conn = connect_db()
    try:
        conn.execute("""
            INSERT INTO scarlet_user_preferences
                (account_id, preferred_name, reply_style, large_targets, reduce_motion, auto_speak, theme)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                preferred_name = excluded.preferred_name,
                reply_style = excluded.reply_style,
                large_targets = excluded.large_targets,
                reduce_motion = excluded.reduce_motion,
                auto_speak = excluded.auto_speak,
                theme = excluded.theme
        """, (int(account_id), preferred_name, reply_style, int(bool(large_targets)),
              int(bool(reduce_motion)), int(bool(auto_speak)), theme))
        conn.commit()
    finally:
        conn.close()


def display_value(value):
    return value if value is not None and str(value).strip() else "Not recorded"


def get_patients():
    conn = connect_db()
    patients = conn.execute(
        """
        SELECT id, name, age, diagnoses AS diagnosis, mobility,
               transfer AS transfer_assistance, wheelchair_type AS wheelchair,
               communication_needs, medical_considerations, equipment_notes,
               requested_specialty, requested_accommodations, CAST(appointment_length AS INTEGER) AS appointment_length
        FROM patients ORDER BY name
        """
    ).fetchall()
    conn.close()
    return patients


def get_therapists():
    conn = connect_db()
    therapists = conn.execute(
        "SELECT * FROM therapists ORDER BY name"
    ).fetchall()
    conn.close()
    return therapists


def get_appointments():
    conn = connect_db()
    appointments = conn.execute(
        """
        SELECT a.*, a.appointment_date AS date, a.appointment_time AS time,
               p.name AS patient_name
        FROM appointments AS a
        LEFT JOIN patients AS p ON p.id = a.patient_id
        ORDER BY a.appointment_date, a.appointment_time
        """
    ).fetchall()
    conn.close()
    appointments.sort(key=appointment_sort_key)
    return appointments


def get_patient_portal_data(patient_id):
    """Read only the signed-in patient's own profile and appointment rows."""
    conn = connect_db()
    try:
        patient = conn.execute("""
            SELECT id, name, age, diagnoses AS diagnosis, mobility,
                   transfer AS transfer_assistance, wheelchair_type AS wheelchair,
                   communication_needs, medical_considerations, equipment_notes,
                   appointment_length
            FROM patients WHERE id = ?
        """, (int(patient_id),)).fetchone()
        appointments = conn.execute("""
            SELECT id, appointment_date AS date, appointment_time AS time,
                   therapist, duration, status
            FROM appointments WHERE patient_id = ?
            ORDER BY appointment_date, appointment_time
        """, (int(patient_id),)).fetchall()
        return patient, appointments
    finally:
        conn.close()


def get_therapist_portal_data(therapist_id):
    """Read the therapist profile and only appointments assigned to that profile."""
    conn = connect_db()
    try:
        therapist = conn.execute(
            "SELECT id, name, specialty, availability, appointment_duration FROM therapists WHERE id = ?",
            (int(therapist_id),),
        ).fetchone()
        if not therapist:
            return None, [], False
        same_name_count = conn.execute(
            "SELECT COUNT(*) FROM therapists WHERE name = ?", (therapist["name"],)
        ).fetchone()[0]
        if same_name_count != 1:
            return therapist, [], True
        appointments = conn.execute("""
            SELECT a.id, a.appointment_date AS date, a.appointment_time AS time,
                   a.duration, a.status, p.name AS patient_name,
                   p.diagnoses AS diagnosis, p.mobility,
                   p.communication_needs, p.equipment_notes
            FROM appointments AS a
            LEFT JOIN patients AS p ON p.id = a.patient_id
            WHERE a.therapist = ?
            ORDER BY a.appointment_date, a.appointment_time
        """, (therapist["name"],)).fetchall()
        return therapist, appointments, False
    finally:
        conn.close()


def cancel_patient_appointment(appointment_id, patient_id):
    """Cancel only a booked appointment owned by the signed-in patient."""
    conn = connect_db()
    try:
        cursor = conn.execute(
            "UPDATE appointments SET status = 'Cancelled' "
            "WHERE id = ? AND patient_id = ? AND status = 'Booked' AND EXISTS ("
            "SELECT 1 FROM user_accounts WHERE id = ? AND role = 'patient' "
            "AND patient_id = ? AND is_active = 1)",
            (int(appointment_id), int(patient_id), st.session_state.get("auth_user_id"), int(patient_id)),
        )
        if cursor.rowcount:
            account_id = st.session_state.get("auth_user_id")
            access_auth.write_audit(conn, account_id, "appointment.cancel", "appointment", int(appointment_id))
        conn.commit()
        return cursor.rowcount == 1
    finally:
        conn.close()


def update_therapist_availability_for_account(account_id, therapist_id, availability):
    """Update availability only when the active therapist account owns this profile."""
    conn = connect_db()
    try:
        account = conn.execute("""
            SELECT 1 FROM user_accounts
            WHERE id = ? AND role = 'therapist' AND therapist_id = ? AND is_active = 1
        """, (int(account_id), int(therapist_id))).fetchone()
        if not account:
            return False
        conn.execute("UPDATE therapists SET availability = ?, appointment_duration = ? WHERE id = ?",
                     (HOURS_LABEL, max(SESSION_DURATIONS), int(therapist_id)))
        access_auth.write_audit(conn, account_id, "trainer.schedule.update", "trainer", int(therapist_id))
        conn.commit()
        return True
    finally:
        conn.close()


def render_portal_conversation(account, patient_id, key_prefix):
    messages = portal_data.list_messages(account["id"], patient_id)
    if not messages:
        st.info("No messages in this conversation yet.")
    for message in messages:
        role = "user" if message["sender_role"] == "patient" else "assistant"
        with st.chat_message(role):
            st.caption(f"{message['sender_name']} · {message['created_at'][:16]}")
            st.write(message["body"])
    with st.form(f"{key_prefix}_message_form", clear_on_submit=True):
        body = st.text_area("Write a message", max_chars=2000, key=f"{key_prefix}_message_body")
        submitted = st.form_submit_button("Send message")
    if submitted:
        try:
            portal_data.send_message(account["id"], patient_id, body)
            st.rerun()
        except (ValueError, PermissionError, sqlite3.Error) as exc:
            st.error(str(exc))


def render_staff_patient_communications(account, patient_records, key_prefix):
    if not patient_records:
        st.info("No patient conversations are available to this account.")
        return
    options = {
        f"{item['name']} (ID {item['id']})": item["id"] for item in patient_records
    }
    selected_label = st.selectbox(
        "Patient conversation", list(options), key=f"{key_prefix}_patient_choice"
    )
    patient_id = options[selected_label]
    render_portal_conversation(account, patient_id, key_prefix)
    st.subheader("Submitted forms")
    try:
        forms = [item for item in portal_data.list_forms(account["id"])
                 if item["patient_id"] == patient_id]
    except (PermissionError, sqlite3.Error) as exc:
        st.error(str(exc))
        return
    if not forms:
        st.info("This patient has no submitted forms.")
    for form_item in forms:
        with st.expander(f"{form_item['category']} · {form_item['status']} · {form_item['created_at'][:10]}"):
            st.write(form_item["details"])
            next_status = st.selectbox(
                "Review status", ["Submitted", "In review", "Completed"],
                index=["Submitted", "In review", "Completed"].index(form_item["status"]),
                key=f"{key_prefix}_form_status_{form_item['id']}",
            )
            if next_status != form_item["status"] and st.button(
                "Save form status", key=f"{key_prefix}_form_save_{form_item['id']}"
            ):
                try:
                    portal_data.update_form_status(account["id"], form_item["id"], next_status)
                    st.rerun()
                except (ValueError, PermissionError, sqlite3.Error) as exc:
                    st.error(str(exc))


def save_patient_matching(patient_id, specialty, accommodations):
    _require_admin_write()
    if specialty and specialty not in SPECIALTIES:
        raise ValueError("Choose an available physical therapy specialty.")
    if any(item not in ACCOMMODATIONS for item in accommodations):
        raise ValueError("One or more accommodations are not recognized.")
    conn = connect_db()
    try:
        conn.execute(
            "UPDATE patients SET requested_specialty = ?, requested_accommodations = ? WHERE id = ?",
            (specialty or None, encode_accommodations(accommodations), patient_id),
        )
        account = access_auth.get_account(st.session_state.get("auth_user_id"))
        if account:
            access_auth.write_audit(conn, account["id"], "patient.matching.update", "patient", int(patient_id))
        conn.commit()
    finally:
        conn.close()


def save_therapist_matching(therapist_id, accommodations):
    _require_admin_write()
    if any(item not in ACCOMMODATIONS for item in accommodations):
        raise ValueError("One or more accommodations are not recognized.")
    conn = connect_db()
    try:
        conn.execute(
            "UPDATE therapists SET supported_accommodations = ? WHERE id = ?",
            (encode_accommodations(accommodations), therapist_id),
        )
        account = access_auth.get_account(st.session_state.get("auth_user_id"))
        if account:
            access_auth.write_audit(conn, account["id"], "trainer.matching.update", "trainer", int(therapist_id))
        conn.commit()
    finally:
        conn.close()


def accommodation_defaults(value):
    recorded = read_accommodations(value) or []
    return [item for item in ACCOMMODATIONS if item in recorded]


def add_patient(
    name,
    age,
    diagnosis,
    mobility,
    transfer,
    wheelchair,
    communication,
    medical,
    appointment_length,
    equipment
):
    _require_admin_write()
    name = _clean_text(name, "Patient name", 100, allow_blank=False)
    diagnosis = _clean_text(diagnosis, "Diagnosis notes", 2000)
    mobility = _clean_text(mobility, "Mobility notes", 1000)
    transfer = _clean_text(transfer, "Transfer notes", 1000)
    wheelchair = _clean_text(wheelchair, "Equipment type", 200)
    communication = _clean_text(communication, "Communication needs", 2000)
    medical = _clean_text(medical, "Considerations", 2000)
    equipment = _clean_text(equipment, "Equipment notes", 2000)
    age = int(age) if age not in (None, "") else None
    if age is not None and not 0 <= age <= 120:
        raise ValueError("Age must be between 0 and 120.")
    if not is_valid_session_duration(appointment_length):
        raise ValueError("Session length must be 1, 2, or 3 hours.")
    conn = connect_db()
    conn.execute("""
        INSERT INTO patients (
            name, age, diagnoses, mobility,
            transfer, wheelchair_type,
            communication_needs, medical_considerations,
            appointment_length, equipment_notes
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        name,
        age,
        diagnosis,
        mobility,
        transfer,
        wheelchair,
        communication,
        medical,
        appointment_length,
        equipment
    ))
    account = access_auth.get_account(st.session_state.get("auth_user_id"))
    if account:
        access_auth.write_audit(conn, account["id"], "patient.create", "patient", conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    conn.commit()
    conn.close()


def delete_patient(patient_id):
    account = _require_admin_write()
    conn = connect_db()
    try:
        if conn.execute("SELECT 1 FROM user_accounts WHERE patient_id = ? LIMIT 1", (int(patient_id),)).fetchone():
            raise ValueError("This patient profile is linked to an account. Disable or unlink the account before deleting it.")
        cursor = conn.execute("DELETE FROM patients WHERE id = ?", (int(patient_id),))
        if cursor.rowcount:
            access_auth.write_audit(conn, account["id"], "patient.delete", "patient", int(patient_id))
        conn.commit()
    finally:
        conn.close()


def add_therapist(name, specialty, availability, duration):
    account = _require_admin_write()
    name = _clean_text(name, "Trainer name", 100, allow_blank=False)
    if specialty not in SPECIALTIES:
        raise ValueError("This gym offers physical therapy only.")
    availability = HOURS_LABEL
    duration = max(SESSION_DURATIONS)
    conn = connect_db()
    conn.execute("""
        INSERT INTO therapists (
            name, specialty, availability, appointment_duration
        )
        VALUES (?, ?, ?, ?)
    """, (name, specialty, availability, duration))
    access_auth.write_audit(conn, account["id"], "trainer.create", "trainer", conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    conn.commit()
    conn.close()


def delete_therapist(therapist_id):
    account = _require_admin_write()
    conn = connect_db()
    try:
        if conn.execute("SELECT 1 FROM user_accounts WHERE therapist_id = ? LIMIT 1", (int(therapist_id),)).fetchone():
            raise ValueError("This trainer profile is linked to an account. Disable or unlink the account before deleting it.")
        cursor = conn.execute("DELETE FROM therapists WHERE id = ?", (int(therapist_id),))
        if cursor.rowcount:
            access_auth.write_audit(conn, account["id"], "trainer.delete", "trainer", int(therapist_id))
        conn.commit()
    finally:
        conn.close()


def parse_appointment_start(day, clock):
    """Read both current 24-hour values and older AM/PM appointment times."""
    day = str(day or "").strip()
    clock = str(clock or "").strip()
    try:
        result = datetime.fromisoformat(f"{day}T{clock}")
        if result.tzinfo is not None:
            raise ValueError("Appointment times must use local time.")
        return result
    except ValueError:
        pass
    clock = clock.upper().replace("A.M.", "AM").replace("P.M.", "PM")
    for day_format in ("%Y-%m-%d", "%m/%d/%Y"):
        for clock_format in ("%I:%M %p", "%I:%M%p", "%I %p", "%I:%M:%S %p",
                             "%H:%M:%S", "%H:%M"):
            try:
                return datetime.strptime(f"{day} {clock}", f"{day_format} {clock_format}")
            except ValueError:
                continue
    raise ValueError("Unrecognized appointment date or time.")


def booking_interval(day, clock, duration):
    start = parse_appointment_start(day, clock)
    try:
        minutes = int(duration)
    except (TypeError, ValueError):
        raise ValueError("Invalid appointment duration.") from None
    if minutes <= 0:
        raise ValueError("Invalid appointment duration.")
    return start, start + timedelta(minutes=minutes)


def appointment_sort_key(appointment):
    try:
        return parse_appointment_start(appointment["date"], appointment["time"])
    except (TypeError, ValueError):
        return datetime.max


def render_appointment_month_grid(month_value, calendar_appointments, counterpart):
    by_day = {}
    for item in calendar_appointments:
        try:
            day = date.fromisoformat(str(item["date"])[:10])
        except (ValueError, TypeError):
            continue
        if day.year == month_value.year and day.month == month_value.month:
            by_day.setdefault(day.day, []).append(item)
    for item_list in by_day.values():
        item_list.sort(key=lambda item: str(item["time"]))

    weekday_headers = st.columns(7)
    for column, weekday in zip(weekday_headers, ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")):
        column.markdown(f"**{weekday}**")
    for week in pycalendar.monthcalendar(month_value.year, month_value.month):
        day_columns = st.columns(7)
        for column, day_number in zip(day_columns, week):
            with column:
                with st.container(border=True):
                    if not day_number:
                        st.markdown(" ")
                        continue
                    actual_day = date(month_value.year, month_value.month, day_number)
                    label = f"**{day_number}**"
                    if actual_day == clinic_today():
                        label += " · Today"
                    st.markdown(label)
                    day_items = by_day.get(day_number, [])
                    if not day_items:
                        st.caption("No sessions")
                    for item in day_items[:3]:
                        st.caption(f"{item['time']} · {item[counterpart]}")
                    if len(day_items) > 3:
                        st.caption(f"+{len(day_items) - 3} more")


def render_appointment_week_view(week_start, calendar_appointments):
    """Readable seven-day schedule that stacks naturally on narrow screens."""
    week_end = week_start + timedelta(days=6)
    by_day = {week_start + timedelta(days=offset): [] for offset in range(7)}
    for item in calendar_appointments:
        try:
            day = date.fromisoformat(str(item["date"])[:10])
        except (ValueError, TypeError):
            continue
        if day in by_day and item["status"] == "Booked":
            by_day[day].append(item)
    st.caption(f"{week_start:%b %d} – {week_end:%b %d, %Y}")
    for day, items in by_day.items():
        items.sort(key=lambda item: str(item["time"]))
        with st.container(border=True):
            date_column, agenda_column = st.columns([1, 4])
            with date_column:
                st.markdown(f"**{day:%a}**")
                st.caption(f"{day:%b %d}")
            with agenda_column:
                if not items:
                    st.caption("No sessions")
                for item in items:
                    hours = int(item["duration"] or 0) // 60
                    st.markdown(
                        f"**{item['time']}** · {item['patient_name'] or 'Unlinked patient'} "
                        f"· {item['therapist']} · {hours}-hour session"
                    )


def appointment_matches_time(appointment, day, clock):
    try:
        return parse_appointment_start(appointment["date"], appointment["time"]) == parse_appointment_start(day, clock)
    except (TypeError, ValueError):
        return False


def has_booking_conflict(conn, therapist, start, duration, patient_id=None):
    end = start + timedelta(minutes=duration)
    rows = conn.execute("""
        SELECT patient_id, therapist, appointment_date, appointment_time, duration
        FROM appointments WHERE status = 'Booked'
    """).fetchall()
    for row in rows:
        if row["therapist"] != therapist and (
            patient_id is None or row["patient_id"] != patient_id
        ):
            continue
        try:
            other_start, other_end = booking_interval(
                row["appointment_date"], row["appointment_time"], row["duration"]
            )
        except (ValueError, TypeError):
            return True
        if start < other_end and other_start < end:
            return True
    return False


def therapist_is_available(therapist, appointment_date, appointment_time, duration=60):
    try:
        start = parse_appointment_start(appointment_date, appointment_time)
    except ValueError:
        return False
    if not within_gym_hours(start, duration):
        return False
    conn = connect_db()
    try:
        return not has_booking_conflict(conn, therapist, start, duration)
    finally:
        conn.close()


def create_validated_booking(patient_id, appointment_date, appointment_time, therapist, duration):
    try:
        account = _require_admin_write()
    except PermissionError as exc:
        return False, str(exc)
    try:
        patient_id = int(patient_id)
        if patient_id <= 0:
            raise ValueError
        therapist = _clean_text(therapist, "Trainer name", 100, allow_blank=False)
        start = parse_appointment_start(appointment_date, appointment_time)
        duration = int(duration)
    except (ValueError, TypeError):
        return False, "The date, time, or duration is invalid."
    if not is_valid_session_duration(duration):
        return False, "Sessions are 1, 2, or 3 hours long."
    if not within_gym_hours(start, duration):
        return False, f"Sessions must fit within trainer hours: {HOURS_LABEL}."
    if start <= clinic_now():
        return False, "Choose a future appointment time."
    appointment_date = start.date().isoformat()
    appointment_time = start.strftime("%H:%M")
    conn = connect_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        patient = conn.execute("SELECT id FROM patients WHERE id = ?", (patient_id,)).fetchone()
        trainers = conn.execute(
            "SELECT appointment_duration FROM therapists WHERE name = ?", (therapist,)
        ).fetchall()
        if not patient or len(trainers) != 1:
            conn.rollback()
            return False, "The patient or trainer could not be uniquely identified."
        if has_booking_conflict(conn, therapist, start, duration, patient_id):
            conn.rollback()
            return False, "The patient or trainer has an overlapping booking."
        cursor = conn.execute("""
            INSERT INTO appointments (
                patient_id, appointment_date, appointment_time, therapist, duration, status
            ) VALUES (?, ?, ?, ?, ?, 'Booked')
        """, (patient_id, appointment_date, appointment_time, therapist, duration))
        saved = conn.execute(
            """SELECT patient_id, appointment_date, appointment_time, therapist, duration, status
               FROM appointments WHERE id = ?""", (cursor.lastrowid,)
        ).fetchone()
        expected = (patient_id, appointment_date, appointment_time, therapist, duration, "Booked")
        if saved is None or tuple(saved) != expected:
            conn.rollback()
            return False, "The booking did not match the requested details. No booking was saved."
        access_auth.write_audit(conn, account["id"], "appointment.book", "appointment", cursor.lastrowid)
        conn.commit()
        return True, f"Booked appointment #{cursor.lastrowid}."
    except sqlite3.Error:
        conn.rollback()
        return False, "The booking could not be saved. Please check Appointments."
    finally:
        conn.close()


def book_appointment(
    patient_id, patient_name, appointment_date, appointment_time, therapist, duration
):
    success, _ = create_validated_booking(
        patient_id, appointment_date, appointment_time, therapist, duration
    )
    return success


def cancel_appointment(appointment_id):
    try:
        account = _require_admin_write()
    except PermissionError:
        return False
    conn = connect_db()
    try:
        cursor = conn.execute(
            "UPDATE appointments SET status = 'Cancelled' WHERE id = ? AND status = 'Booked'",
            (appointment_id,)
        )
        if cursor.rowcount != 1:
            conn.rollback()
            return False
        row = conn.execute("SELECT status FROM appointments WHERE id = ?", (appointment_id,)).fetchone()
        if not row or row["status"] != "Cancelled":
            conn.rollback()
            return False
        access_auth.write_audit(conn, account["id"], "appointment.cancel", "appointment", int(appointment_id))
        conn.commit()
        return True
    except sqlite3.Error:
        conn.rollback()
        return False
    finally:
        conn.close()


def get_matching_therapists(duration):
    therapists = get_therapists()

    matching = []

    for therapist in therapists:
        if can_fit(therapist, duration):
            matching.append(therapist)

    return matching


def find_patient(search):
    patients = get_patients()

    search = search.lower().strip()

    for patient in patients:
        if search in patient["name"].lower():
            return patient

    return None


SCARLET_AVATAR = """
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 320">
  <defs>
    <linearGradient id="bg" x2="1" y2="1"><stop stop-color="#d5edff"/><stop offset="1" stop-color="#619aca"/></linearGradient>
    <linearGradient id="hair" x2="1" y2="1"><stop stop-color="#743b31"/><stop offset=".5" stop-color="#b65338"/><stop offset="1" stop-color="#632c29"/></linearGradient>
    <linearGradient id="skin" x2="1" y2="1"><stop stop-color="#ffddbf"/><stop offset="1" stop-color="#d98e70"/></linearGradient>
    <clipPath id="circle"><circle cx="160" cy="160" r="154"/></clipPath>
  </defs>
  <circle cx="160" cy="160" r="158" fill="#e6f4ff"/>
  <g clip-path="url(#circle)">
    <path fill="url(#bg)" d="M0 0h320v320H0z"/>
    <circle cx="245" cy="66" r="45" fill="#9dbde1" opacity=".18"/>
    <path fill="url(#hair)" d="M76 180C56 105 83 42 157 39c74-5 109 52 93 126l-5 91H75z"/>
    <path fill="#214b70" d="M35 325c7-51 43-77 91-89l34-10 36 10c53 11 86 37 94 89z"/>
    <path fill="#d58b70" d="M130 195h59l5 43-34 26-35-26z"/>
    <path fill="#48627e" d="M124 232l36 29 34-29 18 13-29 78h-47l-30-78z"/>
    <path fill="#39698e" d="M113 238l25 78-38-39 10-17-18-8zm95 0-25 78 39-39-10-17 18-8z"/>
    <path fill="url(#skin)" d="M101 112c0-48 116-56 122 0l-4 48c-4 36-31 65-59 65-30 0-55-29-60-65z"/>
    <path fill="url(#hair)" d="M91 139c-9-59 19-95 69-98 55-4 82 38 74 96-14-9-23-27-29-47-21 25-54 41-104 47l-3 34z"/>
    <path d="M115 143q13-9 26-2m37 0q14-9 27 0" fill="none" stroke="#844434" stroke-width="4" stroke-linecap="round"/>
    <ellipse cx="130" cy="153" rx="5" ry="7" fill="#394a4d"/>
    <ellipse cx="192" cy="153" rx="5" ry="7" fill="#394a4d"/>
    <path d="M160 155l-5 22 9 2" fill="none" stroke="#bf785f" stroke-width="3" stroke-linecap="round"/>
    <path d="M141 192q19 16 38-1" fill="none" stroke="#a4544c" stroke-width="4" stroke-linecap="round"/>
    <circle cx="101" cy="176" r="4" fill="#ffe3a3"/>
    <circle cx="218" cy="176" r="4" fill="#ffe3a3"/>
  </g>
</svg>
"""


def show_scarlet_avatar():
    st.image(SCARLET_AVATAR.strip(), width=180)


@st.cache_data(ttl=120)
def select_local_text_model(preferred):
    try:
        base = OLLAMA_URL.rsplit("/api/", 1)[0]
        response = requests.get(base + "/api/tags", timeout=3)
        response.raise_for_status()
        names = [item.get("name", "") for item in response.json().get("models", [])]
        match = next((name for name in names if name.split(":")[0] == preferred), None)
        if match:
            return match
        text_models, compatible = [], []
        for name in names:
            if not name:
                continue
            try:
                details = requests.post(
                    base + "/api/show", json={"model": name}, timeout=4
                )
                if not details.ok:
                    continue
                capabilities = set(details.json().get("capabilities", []))
                if "completion" in capabilities or "tools" in capabilities:
                    (compatible if "vision" in capabilities else text_models).append(name)
            except (requests.RequestException, ValueError, TypeError):
                continue
        return (text_models or compatible or [None])[0]
    except (requests.RequestException, ValueError, TypeError):
        return None

def get_scarlet_brain():
    selected_model = select_local_text_model(MODEL)
    if "scarlet_brain" not in st.session_state:
        st.session_state.scarlet_brain = ScarletBrain(
            model=selected_model or MODEL, ollama_url=OLLAMA_URL
        )
    elif selected_model and st.session_state.scarlet_brain.model != selected_model:
        st.session_state.scarlet_brain.model = selected_model
    return st.session_state.scarlet_brain


def scarlet_date(message):
    """Read an explicit date or a relative day from a request."""
    if re.search(r"\btomorrow\b", message, re.I):
        return clinic_today() + timedelta(days=1)
    if re.search(r"\btoday\b", message, re.I):
        return clinic_today()
    match = re.search(r"\b\d{4}-\d{2}-\d{2}\b", message)
    if match:
        try:
            return date.fromisoformat(match.group())
        except ValueError:
            pass
    return None


PATIENT_FIELDS = {
    "age": ("Age", r"\bage\b|\bhow old\b"),
    "diagnosis": ("Diagnosis", r"\bdiagnos(?:is|es|tic)\b|\binjury\b"),
    "mobility": ("Mobility", r"\bmobility\b|\bwalking\b"),
    "transfer_assistance": ("Transfer assistance", r"\btransfers?\b"),
    "wheelchair": ("Wheelchair information", r"\bwheelchair\b"),
    "communication_needs": ("Communication needs", r"\bcommunication\b"),
    "medical_considerations": ("Medical considerations", r"\bmedical (?:considerations|notes|information)\b"),
    "equipment_notes": ("Equipment notes", r"\bequipment\b"),
    "appointment_length": ("Preferred appointment length", r"\b(?:appointment|session) (?:length|duration)\b"),
}


def scarlet_patient_answer(plan):
    status = plan["patient_status"]
    if status == "ambiguous":
        return "Several profiles match. Please use patient ID to identify one.", "Patient Profiles"
    if status == "not_found":
        return "I couldn't find a matching patient profile.", "Patient Profiles"
    if status != "resolved":
        return "Please give the patient's full name or patient ID.", "Patient Profiles"
    patient = next((p for p in get_patients() if p["id"] == plan["patient_id"]), None)
    if patient is None:
        return "That patient profile is no longer available.", "Patient Profiles"
    fields = plan["fields"] or [
        "age", "mobility", "transfer_assistance", "wheelchair",
        "communication_needs", "appointment_length"
    ]
    lines = [f"Recorded profile for {patient['name']}"]
    for key in fields:
        if key not in PATIENT_FIELDS:
            continue
        label = PATIENT_FIELDS[key][0]
        value = display_value(patient[key])
        unit = " minutes" if key == "appointment_length" and value != "Not recorded" else ""
        lines.append(f"- {label}: {value}{unit}")
    return "\n".join(lines), "Patient Profiles"


def scarlet_appointments(message):
    day = scarlet_date(message)
    if day is None:
        return "Which date? Try today, tomorrow, or YYYY-MM-DD.", None
    matches = [
        a for a in get_appointments()
        if a["date"] == day.isoformat() and a["status"] == "Booked"
    ]
    if not matches:
        return f"There are no booked appointments on {day.isoformat()}.", "Appointments"
    lines = [
        f"- #{a['id']} · {a['time']} · {a['therapist']} · {a['patient_name'] or 'Unlinked patient'}"
        for a in matches
    ]
    return f"Booked appointments on {day.isoformat()}:\n" + "\n".join(lines), "Appointments"


def scarlet_availability(message):
    day = scarlet_date(message)
    time_match = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", message)
    if day is None or time_match is None:
        return "Please give a date and 24-hour time, such as tomorrow at 14:00.", None
    duration = read_duration(message)
    mentioned_duration = re.search(r"\b\d+\s*(?:hours?|hrs?|minutes?|mins?)\b", message, re.I)
    if duration is None and mentioned_duration:
        return "Sessions are 1, 2, or 3 hours long. Please choose one of those lengths.", "Appointments"
    duration = duration or 60
    start = datetime.combine(day, datetime.min.time()).replace(
        hour=int(time_match.group(1)), minute=int(time_match.group(2))
    )
    if not within_gym_hours(start, duration):
        return f"Trainer sessions are available {HOURS_LABEL}; choose a 1-, 2-, or 3-hour session.", "Appointments"
    end = start + timedelta(minutes=duration)
    blocked = set()
    for a in get_appointments():
        if a["status"] != "Booked":
            continue
        try:
            existing = parse_appointment_start(a["date"], a["time"])
            existing_end = existing + timedelta(minutes=int(a["duration"]))
        except (ValueError, TypeError):
            blocked.add(a["therapist"])
            continue
        if existing < end and start < existing_end:
            blocked.add(a["therapist"])
    names = [
        t["name"] for t in get_matching_therapists(duration)
        if t["name"] not in blocked
    ]
    if not names:
        return "I found no trainers without a booking conflict for that time.", "Appointments"
    return (
        f"For a {duration // 60}-hour session at {start:%Y-%m-%d %H:%M}, these trainers have "
        "no recorded booking conflict: " + ", ".join(names) + ".",
        "Appointments"
    )


def clinic_insights_for(start, end):
    return build_insights(get_appointments(), get_patients(), start, end)


def scarlet_insights(message):
    lower = message.casefold()
    if not re.search(
        r"\b(gym insights|clinic insights|appointment trends|booking trends|cancellation rate|"
        r"cancellation trends|therapist workload|trainer workload|busiest therapist|busiest trainer|accessibility coverage|"
        r"gym analytics|clinic analytics|analyze clinic data|show insights|weekly bookings)\b", lower
    ):
        return None
    days_match = re.search(r"\b(last|past|next)\s+(\d+)\s+days?\b", lower)
    days = int(days_match.group(2)) if days_match else 30
    if not 1 <= days <= 366:
        return "Choose a period between 1 and 366 days.", "Gym Insights"
    today = clinic_today()
    date_range = re.search(
        r"\bfrom\s+(\d{4}-\d{2}-\d{2})\s+to\s+(\d{4}-\d{2}-\d{2})\b", lower
    )
    if date_range:
        try:
            start, end = map(date.fromisoformat, date_range.groups())
        except ValueError:
            return "Use valid dates in YYYY-MM-DD format.", "Gym Insights"
        if end < start or (end - start).days > 365:
            return "Choose a date range of up to 366 days.", "Gym Insights"
    elif days_match and days_match.group(1) == "next":
        start, end = today, today + timedelta(days=days - 1)
    else:
        start, end = today - timedelta(days=days - 1), today
    data = clinic_insights_for(start, end)
    if "accessibility coverage" in lower:
        labels = {
            "mobility": "Mobility",
            "transfer_assistance": "Transfer assistance",
            "wheelchair": "Wheelchair information",
            "communication_needs": "Communication needs",
        }
        lines = [
            f"- {label}: {data['coverage'][key]} of {data['patient_count']} profiles recorded"
            for key, label in labels.items()
        ]
        return "Current profile documentation coverage:\n" + "\n".join(lines) + (
            "\nA recorded field does not establish a patient's needs."
        ), "Gym Insights"
    if "workload" in lower or "busiest therapist" in lower or "busiest trainer" in lower:
        rows = [
            f"- {item.get('trainer', item.get('therapist'))}: {item['booked']} booked, "
            f"{item['booked_minutes']} scheduled minutes"
            for item in data["therapists"]
        ]
        return (
            f"Recorded workload, {start} through {end}:\n" +
            ("\n".join(rows) if rows else "No booked or cancelled records.") +
            "\nThis does not measure working hours or completed visits."
        ), "Gym Insights"
    return summarize_insights(data), "Gym Insights"


def scarlet_execute_action(message):
    """Execute only explicit requests with all required identifiers."""
    command = re.sub(r"^please\s+", "", message.strip(), flags=re.I).rstrip(".")
    if re.match(r"^(book|schedule)\s+(?:an?\s+)?appointment\b", command, re.I):
        match = re.fullmatch(
            r"(?:book|schedule)\s+(?:an?\s+)?appointment\s+for\s+(.+?)"
            r"\s+with\s+(.+?)\s+on\s+(\d{4}-\d{2}-\d{2}|today|tomorrow)"
            r"\s+at\s+([01]?\d|2[0-3]):([0-5]\d)\s+for\s+(.+?)\s*(?:session)?",
            command, re.I
        )
        if not match:
            return (
                "To book, use: book appointment for PATIENT with TRAINER "
                "on YYYY-MM-DD at HH:MM for 1 hour (or 2 or 3 hours).",
                None
            )
        patient_name, trainer_name, day_text, hour, minute, length_text = match.groups()
        duration = read_duration(length_text)
        if duration is None:
            return "Sessions are 1, 2, or 3 hours long.", "Appointments"
        day = scarlet_date(day_text)
        if day is None:
            return "That date is invalid. Use YYYY-MM-DD.", None
        patients = [
            p for p in get_patients()
            if p["name"].casefold() == patient_name.strip().casefold()
        ]
        trainers = [
            t for t in get_therapists()
            if t["name"].casefold() == trainer_name.strip().casefold()
        ]
        if len(patients) != 1 or len(trainers) != 1:
            return "Use the exact unique patient and trainer names in AccessPT.", None
        ok, reply = create_validated_booking(
            patients[0]["id"], day.isoformat(), f"{int(hour):02d}:{minute}",
            trainers[0]["name"], duration
        )
        return reply, "Appointments"
    if re.match(r"^cancel\s+(?:an?\s+)?appointment\b", command, re.I):
        match = re.fullmatch(
            r"cancel\s+(?:an?\s+)?appointment\s+(?:id\s*|#\s*)?(\d+)",
            command, re.I
        )
        if not match:
            return "To cancel, use: cancel appointment ID. Find the ID in the appointment list.", "Appointments"
        appointment_id = int(match.group(1))
        if cancel_appointment(appointment_id):
            return f"Cancelled appointment #{appointment_id}.", "Appointments"
        return f"Appointment #{appointment_id} was not found or is already cancelled.", "Appointments"
    return None


def scarlet_action_dialogue(message):
    """Collect explicit booking or cancellation details across turns."""
    brain = get_scarlet_brain()
    text = message.strip().replace("’", "'")
    lower = text.casefold()
    pending = brain.action_context
    if pending and pending.get("mode") == "book" and pending.get("options"):
        choice_text = re.sub(
            r"(?:[\s,.!]+(?:please|thanks|thank you))[\s.!]*$", "", lower
        ).strip(" .!")
        choice = re.fullmatch(
            r"(?:(?:please|book|choose|pick|select|take|go with|"
            r"i(?:'ll| will) (?:take|choose|pick)|i (?:want|choose|prefer|pick)|"
            r"i(?:'d| would) like(?: to (?:book|choose|pick))?|"
            r"(?:can|could|would) you (?:book|choose|select))\s+)*"
            r"(?:(?:the|option|number|#)\s*)*"
            r"(\d+|first|second|third|fourth|fifth|sixth|seventh|eighth|one|two|three|four|five|six|seven|eight)"
            r"(?:\s+(?:one|option))?", choice_text
        )
        if choice:
            ordinals = dict(zip(
                ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth"),
                range(1, 9)
            ))
            ordinals.update(dict(zip(
                ("one", "two", "three", "four", "five", "six", "seven", "eight"),
                range(1, 9)
            )))
            number = ordinals.get(choice.group(1))
            if number is None:
                number = int(choice.group(1))
            options = pending["options"]
            if not 1 <= number <= len(options):
                return f"Please choose a number from 1 to {len(options)}.", "Appointments"
            selected = options[number - 1]
            pending.update(selected)
            pending.pop("options", None)
            if not pending.get("patient_id"):
                brain.action_context = pending
                return "Please give the patient’s name or ID for that slot.", "Patient Profiles"
            brain.action_context = None
            ok, reply = create_validated_booking(
                pending["patient_id"], selected["date"], selected["time"],
                selected["therapist"], selected["duration"]
            )
            if not ok:
                brain.action_context = pending
                reply += "\n\n" + booking_options_message(pending)
            return reply, "Appointments"
    if pending and re.fullmatch(r"(?:never mind|nevermind|stop|cancel|forget it)[.!]?", lower):
        brain.action_context = None
        return "I stopped the request. No appointment was changed.", "Appointments"

    request = re.match(
        r"^(?:(?:please|kindly)\s+|(?:can|could|would) you (?:please )?(?:help me )?|help me "
        r"|i (?:want|need|would like) (?:you )?to\s+|i'd like to\s+"
        r"|i(?:'m| am) trying to\s+)?"
        r"(book|schedule|cancel|make|set up|create|add|arrange)\b", lower
    )
    has_appointment = bool(re.search(r"\b(?:appointment|visit|session|booking)\b", lower))
    wants_appointment = bool(re.match(
        r"^i (?:need|want|would like) (?:an? )?(?:appointment|visit)\b", lower
    ))
    if (request and has_appointment) or wants_appointment:
        if re.search(r"\b(?:not|never|unless|if|maybe|might|don't|do not|hypothetically)\b", lower):
            brain.action_context = None
            return "I haven't changed anything. Please give an unconditional request when ready.", None
        mode = "cancel" if request and request.group(1) == "cancel" else "book"
        draft = {"mode": mode}
    elif pending:
        if re.search(r"\b(?:actually|instead|change|switch)\b", lower):
            draft = {"mode": pending["mode"]}
            if pending.get("patient_id"):
                draft["patient_id"] = pending["patient_id"]
        else:
            draft = dict(pending)
        # A new question should not accidentally complete a pending action.
        if re.search(r"^(?:what|why|when|where|who|how|is|are|does|do|can|could|would|should|tell|show|find)\b", lower) or "?" in text:
            brain.action_context = None
            return None
        if re.search(r"\b(?:not|never|unless|if|maybe|might|don't|do not)\b", lower):
            brain.action_context = None
            return "I stopped the request. No appointment was changed.", "Appointments"
    else:
        return None

    patients = get_patients()
    therapists = get_therapists()
    if pending and pending.get("awaiting_patient_choice"):
        candidates = pending.get("patient_candidates", [])
        if re.fullmatch(r"\s*(?:never mind|nevermind|stop|cancel|forget it)[.!]?\s*", text, re.I):
            brain.action_context = None
            return "I stopped the request. No appointment was changed.", "Appointments"
        choice = re.fullmatch(r"\s*(?:number\s+|option\s+|#)?(\d+)\s*[.!]?\s*", text, re.I)
        if choice and 1 <= int(choice.group(1)) <= len(candidates):
            draft = dict(pending)
            draft.pop("awaiting_patient_choice", None)
            draft.pop("patient_candidates", None)
            draft["patient_id"] = int(candidates[int(choice.group(1)) - 1]["id"])
            brain.action_context = draft
            if draft.get("mode") == "cancel":
                return "Patient selected. Which date and time should I use to find the appointment?", "Appointments"
            return booking_options_message(draft), "Appointments"
        return "Choose one of the numbered patient matches, or say stop to leave this request.", "Patient Profiles"
    if pending and pending.get("awaiting_trainer_choice"):
        candidates = pending.get("trainer_candidates", [])
        if re.fullmatch(r"\s*(?:never mind|nevermind|stop|cancel|forget it)[.!]?\s*", text, re.I):
            brain.action_context = None
            return "I stopped the request. No appointment was changed.", "Appointments"
        choice = re.fullmatch(r"\s*(?:number\s+|option\s+|#)?(\d+)\s*[.!]?\s*", text, re.I)
        if choice and 1 <= int(choice.group(1)) <= len(candidates):
            draft = dict(pending)
            draft.pop("awaiting_trainer_choice", None)
            draft.pop("trainer_candidates", None)
            draft["therapist"] = candidates[int(choice.group(1)) - 1]
            brain.action_context = draft
            return booking_options_message(draft), "Appointments"
        return "Choose one of the numbered trainer matches, or say stop to leave this request.", "Trainers"
    patient_ids = [
        p["id"] for p in patients
        if re.search(r"(?<!\w)" + re.escape(p["name"]) + r"(?!\w)", text, re.I)
    ]
    patient_id = re.search(r"\bpatient\s+(?:id\s*|#\s*)(\d+)\b", text, re.I)
    if patient_id:
        patient_ids = [p["id"] for p in patients if p["id"] == int(patient_id.group(1))]
    therapist_names = [
        t["name"] for t in therapists
        if re.search(r"(?<!\w)" + re.escape(t["name"]) + r"(?!\w)", text, re.I)
    ]
    # Resolve a first name only when it identifies one record.
    boundary = r"(?=\s+(?:today|tomorrow|on|at|for|next|this|morning|afternoon|evening|after|before|with)\b|[,.?!]|$)"
    therapist_ref = re.search(r"\bwith\s+([a-z][a-z' -]*?)" + boundary, text, re.I)
    if not therapist_names and therapist_ref:
        query = therapist_ref.group(1).strip().casefold()
        therapist_names = [
            t["name"] for t in therapists
            if t["name"].casefold().startswith(query + " ") or t["name"].casefold() == query
        ]
        if not therapist_names:
            draft.pop("therapist", None)
            draft.pop("options", None)
            brain.action_context = draft
            names = [t["name"] for t in therapists]
            if not names:
                return "There are no trainers to choose from yet.", "Trainers"
            return "I couldn’t match that trainer. The available trainers are: " + ", ".join(names) + ".", "Trainers"
        if len(therapist_names) > 1:
            candidates = list(dict.fromkeys(therapist_names))
            draft.pop("therapist", None)
            draft["awaiting_trainer_choice"] = True
            draft["trainer_candidates"] = candidates
            brain.action_context = draft
            return "Which trainer did you mean?\n" + "\n".join(
                f"{i}. {name}" for i, name in enumerate(candidates, 1)
            ) + "\nReply with a number.", "Trainers"
    patient_ref = re.search(r"\bfor\s+([a-z][a-z' -]*?)" + boundary, text, re.I)
    if not patient_ids and not patient_id and patient_ref:
        query = patient_ref.group(1).strip().casefold()
        patient_ids = [
            p["id"] for p in patients
            if p["name"].casefold().startswith(query + " ") or p["name"].casefold() == query
        ]
        if not patient_ids:
            draft.pop("patient_id", None)
            draft.pop("options", None)
            brain.action_context = draft
            return "I couldn’t match that patient. Give their full name or patient ID.", "Patient Profiles"
        if len(patient_ids) > 1:
            candidates = [p for p in patients if p["id"] in patient_ids]
            draft.pop("patient_id", None)
            draft["awaiting_patient_choice"] = True
            draft["patient_candidates"] = [{"id": p["id"], "name": p["name"]} for p in candidates]
            brain.action_context = draft
            return "Which patient did you mean?\n" + "\n".join(
                f"{i}. {p['name']} (ID {p['id']})" for i, p in enumerate(candidates, 1)
            ) + "\nReply with a number.", "Patient Profiles"
    if pending and pending.get("awaiting_patient") and not patient_ids:
        if re.fullmatch(r"\d+", text):
            patient_ids = [p["id"] for p in patients if p["id"] == int(text)]
        elif re.fullmatch(r"[a-z][a-z' -]*", text, re.I):
            query = text.strip().casefold()
            patient_ids = [
                p["id"] for p in patients
                if p["name"].casefold() == query or p["name"].casefold().startswith(query + " ")
            ]
    if len(patient_ids) == 1:
        draft["patient_id"] = patient_ids[0]
    elif len(patient_ids) > 1:
        draft.pop("patient_id", None)
        candidates = [p for p in patients if p["id"] in patient_ids]
        draft["awaiting_patient_choice"] = True
        draft["patient_candidates"] = [{"id": p["id"], "name": p["name"]} for p in candidates]
        brain.action_context = draft
        return "I found more than one matching patient. Which one?\n" + "\n".join(
            f"{i}. {p['name']} (ID {p['id']})" for i, p in enumerate(candidates, 1)
        ) + "\nReply with a number.", "Patient Profiles"
    if len(therapist_names) == 1:
        draft["therapist"] = therapist_names[0]
    elif len(therapist_names) > 1:
        draft.pop("therapist", None)
        candidates = list(dict.fromkeys(therapist_names))
        draft["awaiting_trainer_choice"] = True
        draft["trainer_candidates"] = candidates
        brain.action_context = draft
        return "I found more than one matching trainer. Which one?\n" + "\n".join(
            f"{i}. {name}" for i, name in enumerate(candidates, 1)
        ) + "\nReply with a number.", "Trainers"
    day, time = read_day(text), read_time(text)
    if re.search(r"\bnext week\b", lower):
        draft["week"] = "next"
        draft.pop("date", None)
    for period in ("morning", "afternoon", "evening"):
        if re.search(r"\b" + period + r"\b", lower):
            draft["period"] = period
            if not time:
                draft.pop("time", None)
                draft.pop("time_mode", None)
    if time:
        draft["time_mode"] = (
            "after" if re.search(r"\b(?:after|from|starting at)\b", lower)
            else "before" if re.search(r"\b(?:before|until)\b", lower)
            else "exact"
        )
    if day:
        draft["date"] = day
    if time:
        draft["time"] = time
    length = read_duration(text)
    duration_mentioned = re.search(
        r"\b(?:\d+|one|two|three)\s*(?:hours?|hrs?|minutes?|mins?)\b", text, re.I
    )
    if length:
        draft["duration"] = length
    elif duration_mentioned and draft.get("mode") == "book":
        draft.pop("duration", None)
        brain.action_context = draft
        return "Sessions are 1, 2, or 3 hours long. Which length would you like?", "Appointments"
    appointment_id = re.search(
        r"\b(?:appointment|visit|booking)\s*(?:id\s*|#\s*)?(\d+)\b", text, re.I
    )
    if appointment_id:
        draft["appointment_id"] = int(appointment_id.group(1))
    elif draft["mode"] == "cancel" and re.fullmatch(r"#?\d+", text):
        draft["appointment_id"] = int(text.lstrip("#"))

    if pending and not request and not any((patient_ids, therapist_names, day, time, length, appointment_id)):
        if re.search(r"\b(?:insights|analytics|profile|appointments|therapists|help)\b", lower):
            brain.action_context = None
            return None

    if draft["mode"] == "cancel":
        selected = draft.get("appointment_id")
        if not selected and draft.get("patient_id") and draft.get("date") and draft.get("time"):
            matches = [
                a for a in get_appointments()
                if a["status"] == "Booked" and a["patient_id"] == draft["patient_id"]
                and appointment_matches_time(a, draft["date"], draft["time"])
                and (not draft.get("therapist") or a["therapist"] == draft["therapist"])
            ]
            if len(matches) == 1:
                selected = matches[0]["id"]
        if selected:
            brain.action_context = None
            if cancel_appointment(selected):
                return f"Cancelled appointment #{selected}.", "Appointments"
            return "That appointment was not found or is already cancelled.", "Appointments"
        brain.action_context = draft
        return ("Which appointment should I cancel? Give its ID, or the patient, "
                "date, and time. The ID is shown in Appointments."), "Appointments"

    if not draft.get("patient_id"):
        draft["awaiting_patient"] = True
        draft.pop("options", None)
        brain.action_context = draft
        return "Who is the appointment for? Please give the patient’s name or ID.", None
    if draft.pop("awaiting_patient", False):
        reply = booking_options_message(draft)
        brain.action_context = draft
        return reply, "Appointments"

    required = ("patient_id", "therapist", "date", "time", "duration")
    missing = [key for key in required if not draft.get(key)]
    if missing:
        brain.action_context = draft
        if missing == ["patient_id"] and not draft.get("time_mode") in ("after", "before"):
            return "Please give the patient’s name or ID.", "Patient Profiles"
        reply = booking_options_message(draft)
        brain.action_context = draft
        return reply, "Appointments"
    brain.action_context = None
    ok, reply = create_validated_booking(
        draft["patient_id"], draft["date"], draft["time"], draft["therapist"], draft["duration"]
    )
    if not ok:
        brain.action_context = draft
        reply += "\n\n" + booking_options_message(draft)
    return reply, "Appointments"


def scarlet_planned_appointments(plan, message):
    if plan["patient_status"] in ("ambiguous", "not_found", "missing"):
        return "Please identify one patient using their name or patient ID.", "Appointments"
    day = plan["date"]
    patient_id = plan["patient_id"]
    upcoming = bool(re.search(r"\b(?:next|upcoming|future)\b", message, re.I))
    if not day and not patient_id and not upcoming:
        return "Which date or patient should I check?", "Appointments"
    rows = []
    for a in get_appointments():
        if a["status"] != "Booked":
            continue
        if day and a["date"] != day:
            continue
        if patient_id and a["patient_id"] != patient_id:
            continue
        if not day:
            try:
                when = parse_appointment_start(a["date"], a["time"])
            except (ValueError, TypeError):
                continue
            if when < clinic_now():
                continue
        rows.append(a)
    if not rows:
        return "No booked appointments match that request.", "Appointments"
    if upcoming and not day:
        rows = rows[:1]
    lines = [
        f"- #{a['id']} · {a['date']} {a['time']} · {a['therapist']} · "
        f"{a['patient_name'] or 'Unlinked patient'}" for a in rows[:10]
    ]
    suffix = "\nShowing the first 10 matches." if len(rows) > 10 else ""
    return "Booked appointments:\n" + "\n".join(lines) + suffix, "Appointments"


def execute_scarlet_plan(plan, message):
    intent = plan["intent"]
    if intent == "patient_lookup":
        return scarlet_patient_answer(plan)
    if intent == "appointments":
        return scarlet_planned_appointments(plan, message)
    if intent == "check_availability":
        if not plan["date"] or not plan["time"]:
            return "Please give a date and time, such as tomorrow at 2 pm.", "Appointments"
        duration = plan["duration"] or 60
        if not is_valid_session_duration(duration):
            return "Choose a 1-, 2-, or 3-hour session.", "Appointments"
        return scarlet_availability(f"{plan['date']} at {plan['time']} for {duration} minutes")
    if intent == "clinic_insights":
        result = scarlet_insights(message)
        if result is not None:
            return result
        topic = "gym insights"
        if re.search(r"\b(?:workload|busiest)\b", message, re.I):
            topic = "trainer workload"
        elif re.search(r"\baccessibility\b", message, re.I):
            topic = "accessibility coverage"
        period = re.search(r"\b(?:last|past|next)\s+\d+\s+days?\b", message, re.I)
        return scarlet_insights(topic + (" " + period.group() if period else ""))
    if intent == "schedule_appointment":
        return ("To book directly, use book appointment for PATIENT with TRAINER "
                "on YYYY-MM-DD at HH:MM for 1 hour (or 2 or 3 hours)."), "Appointments"
    if intent == "cancel_appointment":
        return "To cancel directly, use cancel appointment ID.", "Appointments"
    if intent == "therapist_information":
        names = [t["name"] for t in get_therapists()]
        return ("Trainers: " + ", ".join(names) if names else "No trainers are registered."), "Trainers"
    if intent == "navigate" and plan["page"]:
        return f"Open {plan['page']} using the button below.", plan["page"]
    if intent == "counts":
        if re.search(r"\b(?:therapists?|trainers?)\b", message, re.I):
            return f"There are {len(get_therapists())} trainers.", "Trainers"
        return f"There are {len(get_patients())} patient profiles.", "Patient Profiles"
    if intent == "clinical_advice":
        return "I can show recorded information. Clinical decisions need a healthcare professional.", "Patient Profiles"
    if intent == "help":
        return ("I can look up recorded patient fields, appointments, booking conflicts, "
                "trainers, and gym insights. Ask for a patient by name or try "
                "appointments tomorrow."), None
    return ("I couldn't determine what you need. Try a patient name, an appointment "
            "date, or gym insights."), None


def scarlet_scheduling_help(message):
    """Explain common scheduling blockers without changing a booking."""
    message = message.replace("’", "'")
    if not re.search(
        r"\b(?:can't|cannot|unable to|couldn't|won't|doesn't|didn't|why|problem|error|no matching|no slots|no therapist|conflict)\b",
        message, re.I
    ) or not re.search(r"\b(?:book|booking|appointment|slot|therapists?|trainers?|matching|schedule|conflict)\b", message, re.I):
        return None
    brain = get_scarlet_brain()
    draft = brain.action_context
    if draft and draft.get("mode") == "book" and draft.get("patient_id"):
        return booking_options_message(draft), "Appointments"
    therapists = get_therapists()
    if not therapists:
        return "There are no trainer records yet. Add a trainer before scheduling.", "Trainers"
    invalid = 0
    for appointment in get_appointments():
        if appointment["status"] == "Booked":
            try:
                booking_interval(appointment["date"], appointment["time"], appointment["duration"])
            except (TypeError, ValueError):
                invalid += 1
    if invalid:
        return (
            f"{invalid} booked record(s) have an unreadable date, time, or duration. "
            "Review those records in Appointments. You can then ask me to schedule again.",
            "Appointments"
        )
    return (
        f"I can check the requested slot. Trainers work {HOURS_LABEL}; an overlap or the search window can prevent a match. Say "
        "“schedule an appointment” and give the patient’s name to see alternatives.",
        "Appointments"
    )


def verify_scarlet_action(reply):
    """Check committed changes before a later task step can run."""
    match = re.fullmatch(r"(Booked|Cancelled) appointment #(\d+)\.", reply.strip())
    if not match:
        return False
    expected = "Booked" if match.group(1) == "Booked" else "Cancelled"
    conn = connect_db()
    try:
        row = conn.execute("SELECT status FROM appointments WHERE id = ?", (int(match.group(2)),)).fetchone()
        return bool(row and row["status"] == expected)
    finally:
        conn.close()


def perform_scarlet_turn(message):
    """Return the existing response and a structured task outcome."""
    brain = get_scarlet_brain()
    try:
        patients = lambda: [(p["id"], p["name"]) for p in get_patients()]
        result = brain.agent_coordinator.dispatch(message, brain, {
            "scheduling_help": scarlet_scheduling_help,
            "action_dialogue": scarlet_action_dialogue,
            "explicit_action": scarlet_execute_action,
            "verify_action": verify_scarlet_action,
            "patients": patients,
            "execute_plan": execute_scarlet_plan,
            "attachment_answer": lambda text, context, current_brain: analyze_attachment(
                current_brain, context["file"], text, context["vision_model"],
                current_brain.attachment_history,
            ),
        })
        brain.last_agent = result.agent
        return result.answer, result.outcome
    except (sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError):
        brain.last_agent = "Reviewer"
        return ("Something went wrong. Check the relevant page before retrying, especially if you requested a change.", None), "blocked"


def run_scarlet_tasks(message):
    """Run explicit sequences in order, pausing for missing booking details."""
    brain = get_scarlet_brain()
    run = brain.task_run
    if run and re.fullmatch(r"(?:stop task|cancel task|stop all tasks)[.!]?", message, re.I):
        brain.task_run = None
        brain.action_context = None
        return "I stopped the remaining steps. Completed changes were left in place.", None
    if run is None:
        steps = brain.agent_coordinator.plan(message, brain)
        if not steps:
            answer, _ = perform_scarlet_turn(message)
            return answer
        if len(steps) > 5:
            return "Please split this into requests of at most five steps.", None
        run = {"steps": steps, "index": 0}
        brain.task_run = run
        current = steps[0]
    else:
        if brain.agent_coordinator.plan(message, brain):
            return "Finish the current task or type stop task before starting another.", None
        current = message

    responses = []
    destination = None
    while run["index"] < len(run["steps"]):
        index = run["index"]
        (reply, destination), status = perform_scarlet_turn(current)
        step = run["steps"][index]
        # A write step is complete only after a verified booking or cancellation.
        action = re.match(
            r"^(?:please\s+|(?:can|could|would) you (?:please )?)?(book|schedule|cancel)\b", step, re.I
        )
        if action and status == "done":
            expected = "Cancelled" if action.group(1).lower() == "cancel" else "Booked"
            if not re.fullmatch(expected + r" appointment #\d+\.", reply.strip()):
                status = "blocked"
        responses.append(f"Step {index + 1} of {len(run['steps'])} · {brain.last_agent} agent\n{reply}")
        if status == "waiting":
            responses.append("This step needs your input. Type stop task to stop the remaining steps.")
            return "\n\n".join(responses), destination
        if status != "done":
            brain.task_run = None
            brain.action_context = None
            responses.append("I stopped the remaining steps because this step could not be verified. Check the result before retrying.")
            return "\n\n".join(responses), destination
        run["index"] += 1
        if run["index"] < len(run["steps"]):
            current = run["steps"][run["index"]]
    brain.task_run = None
    responses.append("All steps completed.")
    return "\n\n".join(responses), destination


def send_scarlet_message(message, voice_session=False, attachment=None, vision_model=None):
    message = str(message or "").strip()
    if not message or get_scarlet_brain().is_accessibility_control(message):
        return
    if len(message) > 4000:
        st.warning("Messages must be 4,000 characters or fewer.")
        return
    brain = get_scarlet_brain()
    try:
        preferences = get_scarlet_user_preferences(current_account["id"])
        brain.preferred_name = preferences["preferred_name"]
        brain.reply_style = preferences["reply_style"]
        voice_style = preferences["reply_style"]
    except (sqlite3.Error, ValueError, TypeError):
        brain.preferred_name = ""
        brain.reply_style = "Preppy and upbeat"
        voice_style = "Preppy and upbeat"
    try:
        if attachment is not None:
            reply = analyze_attachment(brain, attachment, message, vision_model)
            if attachment.get("notice") and not vision_model:
                reply = attachment["notice"] + "\n\n" + reply
            brain.attachment_context = {"file": attachment, "vision_model": vision_model}
            brain.attachment_history = [
                {"role": "user", "content": message}, {"role": "assistant", "content": reply}
            ]
            message = f"Analyze {attachment['name']}: {message}"
            destination = None
        elif brain.attachment_context and brain.is_attachment_followup(message) and not re.match(
            r"^(?:please\s+)?(?:book|schedule|cancel|create|add)\b", message, re.I
        ):
            (reply, destination), _ = perform_scarlet_turn(message)
        else:
            reply, destination = run_scarlet_tasks(message)
        error_type = None
    except (sqlite3.Error, requests.RequestException, OSError, RuntimeError,
            ValueError, TypeError, KeyError) as exc:
        error_type = type(exc).__name__
        reply = (
            "I hit a snag and could not finish that request. Please retry. "
            "If it involved a booking, check Appointments first so you do not create a duplicate."
        )
        destination = "Scarlet AI"
    if brain.last_agent == "Navigation" and destination:
        st.session_state.page = destination
    reply = empathy_prefix(message) + reply
    get_scarlet_brain().voice_interrupted = False
    if "scarlet_messages" not in st.session_state:
        st.session_state.scarlet_messages = []
    assistant_message = {"role": "assistant", "content": reply, "destination": destination}
    assistant_message["voice_style"] = voice_style
    if error_type:
        assistant_message["recoverable_error"] = error_type
    live_page = st.session_state.get("page") == "Scarlet AI"
    if voice_session or live_page:
        st.session_state.scarlet_live_reply = reply
        st.session_state.scarlet_live_reply_id = uuid.uuid4().hex
    if not (voice_session or live_page) and st.session_state.get("scarlet_auto_speak", True):
        try:
            assistant_message["audio"] = get_scarlet_voice().speech_audio(reply, voice_style)
            assistant_message["audio_id"] = uuid.uuid4().hex
            st.session_state.scarlet_pending_audio = assistant_message["audio_id"]
        except (RuntimeError, OSError):
            assistant_message["speech_fallback"] = True
            assistant_message["audio_id"] = uuid.uuid4().hex
            st.session_state.scarlet_pending_audio = assistant_message["audio_id"]
    st.session_state.scarlet_messages.extend([
        {"role": "user", "content": message}, assistant_message
    ])


def suggested_booking_slots(start_day, days, window_start, window_end, duration,
                            patient_id=None, therapist_name=None):
    """Rank conflict-free slots using recorded preferences, never clinical inference."""
    therapists = get_therapists()
    patient = next((p for p in get_patients() if p["id"] == patient_id), None) if patient_id else None
    name_counts = {}
    for therapist in therapists:
        name = therapist["name"]
        name_counts[name] = name_counts.get(name, 0) + 1
    eligible = [
        t for t in therapists
        if name_counts[t["name"]] == 1 and can_fit(t, duration)
        and (therapist_name is None or t["name"] == therapist_name)
    ]
    priorities = {t["name"]: match_details(patient, t)["priority"] for t in eligible}

    bookings, invalid_therapists, invalid_patients = [], set(), set()
    for appointment in get_appointments():
        if appointment["status"] != "Booked":
            continue
        try:
            begin, finish = booking_interval(
                appointment["date"], appointment["time"], appointment["duration"]
            )
        except (TypeError, ValueError):
            invalid_therapists.add(appointment["therapist"])
            invalid_patients.add(appointment["patient_id"])
            continue
        bookings.append((appointment["therapist"], appointment["patient_id"], begin, finish))

    options, now = [], clinic_now()
    for offset in range(days):
        day = start_day + timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        candidate = datetime.combine(day, max(window_start, OPEN_TIME))
        limit = datetime.combine(day, min(window_end, CLOSE_TIME))
        if limit <= candidate:
            continue
        daily = []
        while candidate + timedelta(minutes=duration) <= limit:
            finish = candidate + timedelta(minutes=duration)
            if candidate > now and (patient_id is None or patient_id not in invalid_patients):
                for therapist in eligible:
                    name = therapist["name"]
                    if name in invalid_therapists:
                        continue
                    conflict = any(
                        (other_name == name or (patient_id is not None and other_patient == patient_id))
                        and candidate < other_end and other_start < finish
                        for other_name, other_patient, other_start, other_end in bookings
                    )
                    if not conflict:
                        daily.append((candidate, name))
            candidate += timedelta(minutes=30)
        daily.sort(key=lambda slot: (
            tuple(-value for value in priorities[slot[1]]), slot[0], slot[1].casefold()
        ))
        options.extend(daily[:8 if days == 1 else 2])
        if len(options) >= 8:
            return options[:8]
    return options



def booking_options_message(draft):
    """Build a numbered list and retain the exact slots behind each number."""
    patient = next((p for p in get_patients() if p["id"] == draft.get("patient_id")), None)
    preferred = normalize_session_duration(patient["appointment_length"]) if patient else None
    preferences = get_scarlet_brain().scheduling_preferences()
    duration = draft.get("duration") or preferred or normalize_session_duration(preferences["duration"])
    if not is_valid_session_duration(duration):
        draft.pop("options", None)
        return "Choose a session length of 1, 2, or 3 hours."
    today = clinic_today()
    try:
        first = date.fromisoformat(draft["date"]) if draft.get("date") else today
    except ValueError:
        first = today
    if draft.get("week") == "next" and not draft.get("date"):
        first = today + timedelta(days=7 - today.weekday())
    if first < today:
        draft.pop("options", None)
        return "Please choose today or a future date."
    if draft.get("date") and first.weekday() >= 5:
        draft.pop("options", None)
        return f"Trainers work {HOURS_LABEL}. Please choose a weekday."
    days = 1 if draft.get("date") else 7
    period = draft.get("period")
    if not period and not draft.get("time"):
        period = preferences["period"]
    if period == "evening":
        draft.pop("options", None)
        return f"There are no evening sessions. Trainers work {HOURS_LABEL}."
    start_time, end_time = {
        "morning": ("09:00", "12:00"),
        "afternoon": ("12:00", "17:00"),
    }.get(period, (OPEN_TIME.strftime("%H:%M"), CLOSE_TIME.strftime("%H:%M")))
    window_start = datetime.strptime(start_time, "%H:%M").time()
    window_end = datetime.strptime(end_time, "%H:%M").time()
    if draft.get("time"):
        requested = datetime.strptime(draft["time"], "%H:%M")
        if draft.get("time_mode") == "after":
            window_start = max(requested.time(), OPEN_TIME)
            window_end = CLOSE_TIME
        elif draft.get("time_mode") == "before":
            window_start = OPEN_TIME
            window_end = min(requested.time(), CLOSE_TIME)
        else:
            window_start = requested.time()
            end = requested + timedelta(minutes=duration)
            requested_start = datetime.combine(first, requested.time())
            if (end.date() != requested.date() or
                    not within_gym_hours(requested_start, duration)):
                draft.pop("options", None)
                return f"That session does not fit within trainer hours ({HOURS_LABEL})."
            window_end = end.time()
    if window_end <= window_start:
        draft.pop("options", None)
        return f"Please choose a time during trainer hours ({HOURS_LABEL})."
    slots = suggested_booking_slots(
        first, days, window_start, window_end, duration,
        draft.get("patient_id"), draft.get("therapist")
    )
    draft["options"] = [
        {"date": start.date().isoformat(), "time": start.strftime("%H:%M"),
         "therapist": name, "duration": duration}
        for start, name in slots
    ]
    if not slots:
        eligible = set()
        for therapist in get_therapists():
            try:
                capacity = int(therapist["appointment_duration"])
            except (TypeError, ValueError):
                continue
            if capacity >= duration and (
                not draft.get("therapist") or therapist["name"] == draft["therapist"]
            ):
                eligible.add(therapist["name"])
        if not eligible and not (
            draft.get("therapist") and any(can_fit(t, duration) for t in get_therapists())
        ):
            return (
                f"No trainer matches the requested {duration // 60}-hour session. "
                "Choose a 1-, 2-, or 3-hour session."
            )
        for appointment in get_appointments():
            if appointment["status"] != "Booked":
                continue
            if appointment["therapist"] not in eligible and (
                not draft.get("patient_id") or appointment["patient_id"] != draft["patient_id"]
            ):
                continue
            try:
                booking_interval(appointment["date"], appointment["time"], appointment["duration"])
            except (TypeError, ValueError):
                return (
                    "A booked record has an unreadable date, time, or duration. "
                    "Check that record in Appointments before choosing a slot."
                )
        # Keep the patient and duration fixed. Clearly label any relaxed constraints.
        searches = [
            (max(today, first), 14, window_start, window_end, draft.get("therapist")),
        ]
        if draft.get("therapist"):
            searches.append((first, days, window_start, window_end, None))
        if draft.get("date") or draft.get("time") or draft.get("period"):
            searches.append((
                max(today, first), 14,
                datetime.strptime("09:00", "%H:%M").time(),
                datetime.strptime("17:00", "%H:%M").time(), None
            ))
        alternatives = []
        for search in searches:
            alternatives = suggested_booking_slots(*search[:4], duration, draft.get("patient_id"), search[4])
            if alternatives:
                break
        if alternatives:
            draft["options"] = [
                {"date": start.date().isoformat(), "time": start.strftime("%H:%M"),
                 "therapist": name, "duration": duration}
                for start, name in alternatives
            ]
            therapist_map = {t["name"]: t for t in get_therapists()}
            lines = []
            for index, (start, name) in enumerate(alternatives, 1):
                detail = match_description(patient, therapist_map[name]) if patient else ""
                line = f"{index}. {start:%A, %b %d, %Y} at {start:%I:%M %p} with {name} ({duration // 60}-hour session)"
                if detail and detail != "No matching preferences recorded":
                    line += f" — {detail}"
                lines.append(line)
            return (
                "No slots match the original request. These alternatives may use a "
                "different date, time, or trainer.\n\n" +
                "\n".join(lines) + "\n\nSay or type “choose option 1” to select an alternative."
            )
        return (f"I found no matching slots within {HOURS_LABEL}. Try another weekday, time, "
                "trainer, or session length.")
    therapists = {t["name"]: t for t in get_therapists()}
    lines = []
    for index, (start, name) in enumerate(slots, 1):
        detail = match_description(patient, therapists[name]) if patient else ""
        line = f"{index}. {start:%A, %b %d, %Y} at {start:%I:%M %p} with {name} ({duration // 60}-hour session)"
        if detail and detail != "No matching preferences recorded":
            line += f" — {detail}"
        lines.append(line)
    patient_note = "" if patient else "\nI’ll also need the patient’s name or ID."
    return (
        "Here are options with no recorded booking conflict. "
        f"All fit within {HOURS_LABEL}.\n\n" + "\n".join(lines) +
        "\n\nSay or type “choose option 1”, or give a preference such as “tomorrow afternoon.”" + patient_note
    )


@st.cache_resource
def _load_scarlet_voice(source_hash, _source):
    path = Path(__file__).resolve().parent / "voice.py" / "voices.py"
    spec = importlib.util.spec_from_file_location("scarlet_voice", path)
    module = importlib.util.module_from_spec(spec)
    # Compile the current source directly to avoid stale Python bytecode.
    exec(compile(_source, str(path), "exec"), module.__dict__)
    if not callable(getattr(module, "recording_info", None)) or not callable(getattr(module, "transcribe", None)):
        raise RuntimeError("The voice module is missing recording_info or transcribe. Check voice.py/voices.py.")
    return module


def get_scarlet_voice():
    path = Path(__file__).resolve().parent / "voice.py" / "voices.py"
    source = path.read_text(encoding="utf-8")
    return _load_scarlet_voice(hashlib.sha256(source.encode("utf-8")).hexdigest(), source)


@st.cache_resource
def get_scarlet_live_component():
    return components.declare_component(
        "scarlet_live_voice", path=str(Path(__file__).resolve().parent / "voice.py" / "live")
    )


def render_scarlet_live_voice():
    avatar = base64.b64encode(SCARLET_AVATAR.strip().encode("utf-8")).decode("ascii")
    result = get_scarlet_live_component()(
        avatar=avatar,
        reply=st.session_state.get("scarlet_live_reply", ""),
        reply_id=st.session_state.get("scarlet_live_reply_id"),
        release_token=st.session_state.get("scarlet_live_release"),
        resume=st.session_state.get("scarlet_live_resume", False),
        auto_speak=st.session_state.get("scarlet_auto_speak", True),
        voice_style=st.session_state.get("scarlet_voice_style", "Preppy and upbeat"),
        large_targets=bool(st.session_state.get("scarlet_gaze_targets", False)),
        key="scarlet_live_voice",
        default=None,
    )
    if result and result.get("id") != st.session_state.get("scarlet_live_event"):
        st.session_state.scarlet_live_event = result.get("id")
        kind = result.get("kind")
        if kind in ("ready", "stop"):
            st.session_state.scarlet_live_active = False
        elif kind == "interrupt":
            get_scarlet_brain().voice_interrupted = True
        elif kind == "start":
            st.session_state.scarlet_live_active = True
            st.session_state.scarlet_live_notice = None
        elif kind == "recording":
            try:
                data = base64.b64decode(result.get("wav", ""), validate=True)
                if len(data) > 1_200_000:
                    raise RuntimeError("That recording is too long. Please use a shorter turn.")
                st.session_state.scarlet_live_resume = False
                with st.spinner("Transcribing locally..."):
                    transcript = get_scarlet_voice().transcribe(data)
                    brain = get_scarlet_brain()
                    if brain.is_accessibility_control(transcript):
                        st.session_state.scarlet_live_resume = True
                    else:
                        send_scarlet_message(transcript, voice_session=True)
                st.session_state.scarlet_live_notice = None
            except (ValueError, RuntimeError, OSError) as exc:
                st.session_state.scarlet_live_notice = str(exc)
            st.session_state.scarlet_live_release = uuid.uuid4().hex
            st.rerun()
    if st.session_state.get("scarlet_live_notice"):
        st.warning(st.session_state.scarlet_live_notice)


def reset_scarlet_recording(prefix):
    st.session_state[f"{prefix}_recording_count"] = st.session_state.get(f"{prefix}_recording_count", 0) + 1
    for suffix in ("recording_digest", "voice_error", "dictation_active"):
        st.session_state.pop(f"{prefix}_{suffix}", None)


@st.cache_data(ttl=120)
def get_local_vision_models():
    return local_vision_models(OLLAMA_URL)


@st.cache_data(ttl=20)
def scarlet_system_status():
    checks = {}
    conn = None
    try:
        conn = connect_db()
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        expected = {
            "patients": {"id", "name", "appointment_length"},
            "therapists": {"id", "name", "appointment_duration"},
            "appointments": {"id", "patient_id", "appointment_date", "appointment_time", "status"},
        }
        missing = {}
        for table, columns in expected.items():
            if table not in tables:
                missing[table] = sorted(columns)
                continue
            present = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            if columns - present:
                missing[table] = sorted(columns - present)
        checks["Gym database"] = (not missing, "Core tables are ready." if not missing else "Missing fields: " + str(missing))
    except sqlite3.Error as exc:
        checks["Gym database"] = (False, type(exc).__name__)
    finally:
        if conn is not None:
            conn.close()

    try:
        with access_auth.connect() as auth_conn:
            account_columns = {
                row["name"] for row in auth_conn.execute("PRAGMA table_info(user_accounts)")
            }
            required_account_columns = {"username", "password_hash", "role", "patient_id", "therapist_id", "is_active"}
            missing_account_columns = required_account_columns - account_columns
            administrator_ready = bool(auth_conn.execute(
                "SELECT 1 FROM user_accounts WHERE role = 'administrator' AND is_active = 1 LIMIT 1"
            ).fetchone()) if not missing_account_columns else False
        permissions_ready = access_auth.secure_database_permissions()
        checks["Role-based access"] = (
            not missing_account_columns and administrator_ready and permissions_ready,
            "Account schema, active administrator, and local database permissions are ready."
            if not missing_account_columns and administrator_ready and permissions_ready
            else ("Create the first administrator with manage_accounts.py." if not administrator_ready
                  else ("Restrict access to accesspt.db before continuing." if not permissions_ready
                        else "Missing account fields: " + ", ".join(sorted(missing_account_columns)))),
        )
    except sqlite3.Error as exc:
        checks["Role-based access"] = (False, type(exc).__name__)

    try:
        response = requests.get(OLLAMA_URL.rsplit("/api/", 1)[0] + "/api/tags", timeout=3)
        response.raise_for_status()
        names = [item.get("name", "") for item in response.json().get("models", [])]
        active_model = st.session_state.get("scarlet_brain")
        active_model = active_model.model if active_model else MODEL
        available = any(name.split(":")[0] == active_model.split(":")[0] for name in names)
        checks["Llama"] = (
            available, f"{active_model} ready." if available else f"Start Ollama or install a compatible local text model."
        )
        vision_names = local_vision_models(OLLAMA_URL)
        checks["Local vision"] = (
            True, "Vision model ready: " + ", ".join(vision_names)
            if vision_names else "Optional. Image labels and text extraction remain available."
        )
    except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
        checks["Llama"] = (False, "Ollama is unavailable.")
        checks["Local vision"] = (False, "Install optional local vision model.")
    whisper = (
        importlib.util.find_spec("faster_whisper") is not None
        and (Path(__file__).resolve().parent / "voice.py" / "models" / "tiny.en" / "model.bin").is_file()
    )
    checks["Voice transcription"] = (whisper, "Local speech model ready." if whisper else "Local speech model unavailable.")
    checks["Image and document tools"] = (
        importlib.util.find_spec("PIL") is not None and importlib.util.find_spec("pypdf") is not None,
        "Image, PDF, Word, and text extraction ready."
    )
    checks["Knowledge notebook"] = (
        (Path(__file__).resolve().parent / "Scarlet" / "memory" / "memory.py").is_file(),
        "Organized memory available."
    )
    return checks


def render_scarlet_monitor():
    with st.expander("Self-check, tools, and proactive help"):
        if st.button("Run self-check now", key="scarlet_run_self_check"):
            scarlet_system_status.clear()
        if st.button("Run reliability checks", key="scarlet_run_reliability_checks"):
            st.session_state.scarlet_reliability_results = run_reliability_checks()
            st.session_state.scarlet_reliability_time = clinic_now().strftime("%b %d, %Y at %I:%M %p")
        checks = scarlet_system_status()
        brain = get_scarlet_brain()
        if brain.memory_error:
            checks["Knowledge notebook"] = (False, "Local memory is unavailable.")
        for name, (ready, detail) in checks.items():
            if ready:
                st.success(f"{name} · {detail}")
            else:
                st.warning(f"{name} · {detail}")
        st.caption("Tools: patient lookup, trainer matching, bookings, cancellations, availability, gym insights, voice, image analysis, and documents.")
        brain = get_scarlet_brain()
        st.caption("Specialist agents: " + ", ".join(brain.agent_coordinator.agent_names))
        if brain.last_agent:
            st.caption(f"Most recent request handled by: {brain.last_agent} agent.")
        reliability_results = st.session_state.get("scarlet_reliability_results")
        if reliability_results is not None:
            passed = sum(1 for ready, _ in reliability_results.values() if ready)
            st.markdown(f"**Reliability checks · {passed}/{len(reliability_results)} passed**")
            st.caption(
                "Last run " + st.session_state.get("scarlet_reliability_time", "")
                + ". These checks use sample inputs and do not modify gym records."
            )
            for name, (ready, detail) in reliability_results.items():
                if ready:
                    st.success(f"{name} · {detail}")
                else:
                    st.warning(f"{name} · {detail}")
        if brain.model != MODEL:
            st.info(f"Scarlet selected the available local text model {brain.model}.")

        today = clinic_today()
        horizon = today + timedelta(days=7)
        upcoming = 0
        invalid = 0
        for item in get_appointments():
            if item["status"] != "Booked":
                continue
            try:
                day = date.fromisoformat(item["date"])
            except (ValueError, TypeError):
                invalid += 1
                continue
            if today <= day <= horizon:
                upcoming += 1
        if invalid:
            st.info(f"Review {invalid} booked record(s) with invalid dates in Appointments.")
        if upcoming:
            st.info(f"You have {upcoming} booked appointment(s) in the next 7 days.")
            if st.button("Review upcoming appointments", key="scarlet_review_upcoming"):
                st.session_state.page = "Appointments"
                st.rerun()
        elif not invalid:
            st.caption("No booked appointments in the next 7 days.")
        profiles = len(get_patients())
        staff = len(get_therapists())
        st.caption(f"Gym overview · {profiles} patient profiles · {staff} trainers")
        st.caption("If a request fails, Scarlet checks the current system status before suggesting the next step.")


def render_scarlet_attachments():
    brain = get_scarlet_brain()
    with st.expander("Analyze an image or document"):
        st.caption("Files are analyzed locally. Avoid uploading sensitive information unless you are authorized to use it here.")
        models = get_local_vision_models()
        if not models:
            st.caption("Images use macOS text recognition and basic image properties. For richer visual descriptions, install a local Ollama vision model.")
            st.code("ollama pull moondream", language="bash")
            st.caption("Moondream is approximately 1.7 GB. Installing it is optional.")
            if st.button("Download Moondream (1.7 GB)", key="scarlet_install_vision"):
                bar = st.progress(0, text="Starting local Ollama download...")
                def update_download(status, completed, total):
                    fraction = min(1.0, completed / total) if completed and total else 0.0
                    bar.progress(fraction, text=str(status))
                try:
                    pull_vision_model(OLLAMA_URL, update_download)
                    get_local_vision_models.clear()
                    st.success("Vision model installed.")
                    st.rerun()
                except RuntimeError as exc:
                    st.warning(str(exc))
        with st.form("scarlet_attachment_form"):
            upload = st.file_uploader(
                "Choose a file", type=["png", "jpg", "jpeg", "webp", "pdf", "docx", "txt", "md", "csv"],
                accept_multiple_files=False,
            )
            question = st.text_input("What should Scarlet look for?", value="Summarize the main points.")
            vision_model = st.selectbox("Image analysis model", models + ["Local text and image labels"])
            analyze = st.form_submit_button("Analyze file")
        if analyze:
            if upload is None or not question.strip():
                st.warning("Choose a file and enter a question.")
            else:
                try:
                    with st.spinner("Analyzing locally..."):
                        attachment = extract_attachment(upload.name, upload.getvalue())
                        selected = vision_model if vision_model in models else None
                        send_scarlet_message(
                            question.strip(), attachment=attachment, vision_model=selected
                        )
                    st.rerun()
                except (ValueError, RuntimeError, OSError) as exc:
                    st.warning(str(exc))
        if brain.attachment_context:
            st.caption("Current attachment · " + brain.attachment_context["file"]["name"])
            st.caption("Ask about this file in chat, for example “What does this document say?”")
            if st.button("Remove attachment context"):
                brain.attachment_context = None
                brain.attachment_history = []
                st.rerun()


def render_scarlet_chat(compact=False):
    if "scarlet_messages" not in st.session_state:
        st.session_state.scarlet_messages = []
    messages = st.session_state.scarlet_messages
    visible = messages[-4:] if compact else messages
    brain = get_scarlet_brain()
    if brain.client_memory_id is not None:
        st.caption("Selected client notes are enabled for general chat.")
    prefix = "sidebar_scarlet" if compact else "page_scarlet"
    for index, message in enumerate(visible):
        with st.chat_message(message["role"]):
            st.write(message["content"])
            if message.get("recoverable_error"):
                st.info("No success confirmation was received. Check the record if this request could change anything, then retry if needed.")
                previous = visible[index - 1] if index else None
                if previous and previous.get("role") == "user" and st.button(
                    "Retry request", key=f"{prefix}_retry_request_{index}"
                ):
                    send_scarlet_message(previous["content"])
                    st.rerun()
            if message.get("audio"):
                autoplay = st.session_state.get("scarlet_pending_audio") == message.get("audio_id")
                st.audio(message["audio"], format="audio/wav", autoplay=autoplay)
                if autoplay:
                    st.session_state.scarlet_pending_audio = None
            if message.get("speech_fallback") and message is messages[-1]:
                autoplay = st.session_state.get("scarlet_pending_audio") == message.get("audio_id")
                components.html(get_scarlet_voice().speech_player_html(
                    message["content"], autoplay, message.get("voice_style", "Preppy and upbeat")
                ), height=55)
                if autoplay:
                    st.session_state.scarlet_pending_audio = None
            if message.get("voice_error"):
                st.caption(message["voice_error"])
            destination = message.get("destination")
            if destination and st.button(
                f"Open {destination}", key=f"{prefix}_destination_{index}"
            ):
                st.session_state.page = destination
                st.rerun()

    if compact:
        active_key = f"{prefix}_dictation_active"
        transcript_key = f"{prefix}_dictated_text_{st.session_state.get(f'{prefix}_recording_count', 0)}"
        with st.expander("Dictate a message", expanded=st.session_state.get(active_key, False)):
            st.caption("Record your words, then review and send the transcript here.")
            counter = st.session_state.get(f"{prefix}_recording_count", 0)
            recording = st.audio_input("Record your words", key=f"{prefix}_recording_{counter}")
            if recording is not None:
                audio_bytes = recording.getvalue()
                digest = hashlib.sha256(audio_bytes).hexdigest()
                try:
                    voice = get_scarlet_voice()
                    level = voice.recording_info(audio_bytes)
                    st.audio(audio_bytes, format="audio/wav")
                    quality = "low" if level["rms"] < 0.003 else "usable"
                    st.caption(
                        f"Recording {level['seconds']:.1f} seconds. Microphone level {quality} "
                        f"(peak {level['peak']:.1%})."
                    )
                except (RuntimeError, OSError) as exc:
                    st.warning(str(exc))
                if digest != st.session_state.get(f"{prefix}_recording_digest"):
                    try:
                        with st.spinner("Transcribing on this Mac..."):
                            transcript = get_scarlet_voice().transcribe(audio_bytes)
                        st.session_state[transcript_key] = transcript
                        st.session_state[f"{prefix}_voice_error"] = None
                    except (RuntimeError, OSError) as exc:
                        st.session_state[transcript_key] = ""
                        st.session_state[f"{prefix}_voice_error"] = str(exc)
                    st.session_state[f"{prefix}_recording_digest"] = digest
                    st.session_state[active_key] = True
                    st.rerun()
                if st.session_state.get(f"{prefix}_voice_error"):
                    st.warning(st.session_state[f"{prefix}_voice_error"])
                    if st.button("Retry transcription", key=f"{prefix}_retry_voice"):
                        st.session_state.pop(f"{prefix}_recording_digest", None)
                        st.rerun()
                elif st.session_state.get(transcript_key):
                    dictated = st.text_area("Review dictated words", key=transcript_key)
                    if st.button("Send dictated message", key=f"{prefix}_send_dictation"):
                        if dictated.strip():
                            with st.spinner("Scarlet is thinking..."):
                                send_scarlet_message(dictated)
                            reset_scarlet_recording(prefix)
                            st.rerun()

    with st.form(f"{prefix}_form", clear_on_submit=True, border=False):
        question = st.text_input("Message Scarlet", key=f"{prefix}_input")
        submitted = st.form_submit_button("Send")
    if submitted and question.strip():
        with st.spinner("Scarlet is thinking..."):
            send_scarlet_message(question)
        reset_scarlet_recording(prefix)
        st.rerun()
    if not compact:
        with st.container(key="scarlet_clear_controls"):
            if st.button("Clear Chat", key=f"{prefix}_clear"):
                st.session_state.scarlet_messages = []
                st.session_state.scarlet_pending_audio = None
                get_scarlet_brain().reset_conversation()
                st.rerun()


st.markdown("""
<style>
:root { color-scheme: dark; }
.stApp {
    background: radial-gradient(ellipse at 80% -12%, #192b43 0%, #0d1522 40%, #090e16 100%);
    color: #f4f7fb;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "Segoe UI", sans-serif;
}
[data-testid="stHeader"] { background: transparent; }
[data-testid="stSidebar"] {
    background: linear-gradient(180deg, #111b2a, #0c1420 72%);
    border-right: 1px solid #223147;
}
[data-testid="stSidebar"] > div:first-child { height: 100vh; overflow-y: auto; }
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"],
[data-testid="stSidebar"] [data-testid="stCaptionContainer"],
[data-testid="stSidebar"] label,
[data-testid="stMain"] [data-testid="stMarkdownContainer"],
[data-testid="stMain"] label { color: #e7edf6; }
[data-testid="stMain"] h1,[data-testid="stMain"] h2,[data-testid="stMain"] h3 { color: #f6f8fc; letter-spacing: -.025em; }
[data-testid="stCaptionContainer"] { color: #a4b3c7 !important; }
.main-title { color: #f6f8fc; font-size: clamp(30px, 4vw, 40px); font-weight: 700; letter-spacing: -.04em; }
.subtitle { color: #a8b7ca; font-size: 16px; }
.hero {
    background: linear-gradient(135deg, rgba(30,53,82,.92), rgba(16,27,43,.95));
    padding: clamp(22px, 4vw, 34px); border-radius: 22px; color: #f4f7fb;
    margin-bottom: 24px; border: 1px solid #31445e; box-shadow: 0 14px 40px rgba(0,0,0,.16);
}
.hero h2,.hero p { color: #f4f7fb !important; }
.metric-card,.section-card,[data-testid="stMetric"],
[data-testid="stChatMessage"], [data-testid="stExpander"] {
    background: rgba(17,27,42,.92) !important; color: #edf2f9 !important;
    border: 1px solid #26374c !important; border-radius: 16px;
    box-shadow: 0 8px 24px rgba(0,0,0,.13);
}
.metric-card,.section-card { padding: 20px; }
.metric-number { color: #9bc7ff; font-size: 30px; font-weight: 650; }
.metric-label { color: #a8b7ca; font-size: 13px; }
.section-card,.section-card p,.section-card h2,.section-card h3,.section-card strong { color: #edf2f9 !important; }
.stButton button,[data-testid="stFormSubmitButton"] button,[data-testid="stDownloadButton"] button {
    background: #17263a !important; border: 1px solid #30445e !important;
    color: #f4f7fb !important; border-radius: 12px !important; font-weight: 560;
    transition: background-color .18s ease,border-color .18s ease,transform .18s ease;
}
.stButton button *,[data-testid="stFormSubmitButton"] button * { color: #f4f7fb !important; }
.stButton button:hover,[data-testid="stFormSubmitButton"] button:hover,[data-testid="stDownloadButton"] button:hover {
    background: #213650 !important; border-color: #5b7fa6 !important; transform: translateY(-1px);
}
button:focus-visible,input:focus-visible,textarea:focus-visible,[role="combobox"]:focus-visible {
    outline: 3px solid #75b7ff !important; outline-offset: 3px !important;
}
[data-testid="stTextInput"] input,[data-testid="stTextArea"] textarea,
[data-testid="stNumberInput"] input,[data-testid="stDateInput"] input,
[data-testid="stTimeInput"] input,[data-baseweb="input"],
[data-testid="stSelectbox"] [role="combobox"], [data-testid="stMultiSelect"] [role="combobox"] {
    background: #101a29 !important; color: #f4f7fb !important; border-color: #304158 !important;
}
[data-testid="stTextInput"] input::placeholder,[data-testid="stTextArea"] textarea::placeholder { color: #8999ad !important; }
[data-testid="stTextInput"] [data-baseweb="input"], [data-testid="stTextArea"] [data-baseweb="textarea"] {
    border: 1px solid #304158 !important; border-radius: 11px !important; box-shadow: none !important;
}
[data-testid="stTextInput"] [data-baseweb="input"]:focus-within,[data-testid="stTextArea"] [data-baseweb="textarea"]:focus-within {
    border-color: #75b7ff !important; box-shadow: 0 0 0 2px rgba(117,183,255,.17) !important;
}
[data-testid="stForm"] { border-color: #26374c !important; border-radius: 15px; }
[data-testid="stChatMessage"] { padding: 14px 16px; }
[data-testid="stChatMessage"], [data-testid="stChatMessage"] p,
[data-testid="stChatMessage"] li,[data-testid="stChatMessage"] span { color: #edf2f9 !important; }
[data-testid="stTabs"] [role="tab"] { color: #aebbd0; }
[data-testid="stTabs"] [aria-selected="true"] { color: #f4f7fb; border-bottom-color: #78b5ff; }
[data-testid="stDataFrame"] { border: 1px solid #26374c; border-radius: 14px; overflow: hidden; }
[data-testid="stVerticalBlockBorderWrapper"] { border-color: #26374c !important; border-radius: 14px !important; }
[data-testid="stAlert"] { border-radius: 13px; }
[data-testid="stSidebar"] .stButton button { width: 100%; text-align: left; min-height: 43px; }
[data-testid="stSidebar"] .stButton button:hover { background: #1b2a3e !important; }
[data-testid="stSidebar"] [data-testid="stExpander"] { background: #111b2a !important; }
.st-key-scarlet_clear_controls button { background: #17263a !important; }
[data-baseweb="popover"],[data-baseweb="menu"],[data-baseweb="calendar"],
[role="listbox"],[role="option"],[role="dialog"] {
    background: #101a29 !important; color: #f4f7fb !important; border-color: #304158 !important;
}
[role="option"]:hover,[role="option"][aria-selected="true"] { background: #213650 !important; }
audio,[data-testid="stAudio"] { background: #101a29 !important; color-scheme: dark; border-radius: 10px; }
@media (max-width: 760px) {
    .stApp { padding: 0; }
    .hero { padding: 20px; border-radius: 16px; }
    .metric-card,.section-card { padding: 16px; }
}
</style>
""", unsafe_allow_html=True)


PORTAL_HOME = {
    "patient": "Patient Portal",
    "therapist": "Staff Portal",
    "administrator": "Dashboard",
}
SESSION_IDLE_SECONDS = 30 * 60
SESSION_MAX_SECONDS = 8 * 60 * 60


def start_authenticated_session(account):
    st.session_state.clear()
    st.session_state.auth_user_id = account["id"]
    st.session_state.auth_last_activity = time.time()
    st.session_state.auth_started_at = time.time()
    st.session_state.page = PORTAL_HOME[account["role"]]


def handle_login_submit():
    account, error = access_auth.authenticate(
        st.session_state.get("accesspt_login_username"),
        st.session_state.get("accesspt_login_password"),
    )
    st.session_state.pop("accesspt_login_password", None)
    if error:
        st.session_state.accesspt_login_error = error
        return
    st.session_state.pop("accesspt_login_error", None)
    start_authenticated_session(account)


def handle_registration_submit():
    invite = st.session_state.get("accesspt_register_invite")
    username = st.session_state.get("accesspt_register_username")
    password = st.session_state.get("accesspt_register_password")
    confirmation = st.session_state.get("accesspt_register_confirm")
    for key in ("accesspt_register_invite", "accesspt_register_password", "accesspt_register_confirm"):
        st.session_state.pop(key, None)
    if password != confirmation:
        st.session_state.accesspt_register_error = "Passwords did not match."
        return
    try:
        account_id = access_auth.register_with_invite(invite, username, password)
        account = access_auth.get_account(account_id)
        st.session_state.pop("accesspt_register_error", None)
        start_authenticated_session(account)
    except (ValueError, OSError, sqlite3.Error) as exc:
        st.session_state.accesspt_register_error = str(exc)


def render_auth_screen():
    st.title("AccessPT sign in")
    st.write("Sign in to open the portal linked to your account.")
    if not access_auth.active_administrator_exists():
        st.warning("The first administrator must be created once from the app folder's terminal.")
        st.code("./venv/bin/python manage_accounts.py create-admin", language="bash")
    sign_in, register = st.tabs(["Sign in", "Register with invitation"])
    with sign_in:
        with st.form("accesspt_login_form"):
            username = st.text_input("Username", key="accesspt_login_username")
            password = st.text_input("Password", type="password", key="accesspt_login_password")
            st.form_submit_button("Sign in", on_click=handle_login_submit)
        if st.session_state.get("accesspt_login_error"):
            st.error(st.session_state.accesspt_login_error)
    with register:
        st.caption("Registration requires a one-time code issued by an administrator.")
        with st.form("accesspt_register_form"):
            invite = st.text_input("Invitation code", type="password", key="accesspt_register_invite")
            username = st.text_input("Choose a username", key="accesspt_register_username")
            password = st.text_input("Choose a password (12+ characters)", type="password", key="accesspt_register_password")
            confirmation = st.text_input("Confirm password", type="password", key="accesspt_register_confirm")
            st.form_submit_button("Create account", on_click=handle_registration_submit)
        if st.session_state.get("accesspt_register_error"):
            st.error(st.session_state.accesspt_register_error)


def require_authenticated_account():
    account_id = st.session_state.get("auth_user_id")
    if not account_id:
        return None
    last_activity = st.session_state.get("auth_last_activity", 0)
    started_at = st.session_state.get("auth_started_at", last_activity)
    if time.time() - last_activity > SESSION_IDLE_SECONDS or time.time() - started_at > SESSION_MAX_SECONDS:
        try:
            access_auth.record_audit(account_id, "session.timeout", "session")
        except sqlite3.Error:
            pass
        st.session_state.clear()
        return None
    try:
        account = access_auth.get_account(account_id)
    except (sqlite3.Error, ValueError, TypeError):
        account = None
    if not account or not account["is_active"]:
        st.session_state.clear()
        return None
    st.session_state.auth_last_activity = time.time()
    allowed_pages = {
        "patient": {"Patient Portal"},
        "therapist": {"Staff Portal"},
        "administrator": {
            "Dashboard", "Patient Profiles", "Trainers", "Appointments",
            "Gym Insights", "Scarlet AI", "Manage Accounts", "Patient Communications", "Security & Audit",
        },
    }
    if st.session_state.get("page") not in allowed_pages[account["role"]]:
        st.session_state.page = PORTAL_HOME[account["role"]]
    return account


current_account = require_authenticated_account()
if current_account is None:
    render_auth_screen()
    st.stop()

try:
    scarlet_user_preferences = get_scarlet_user_preferences(current_account["id"])
except sqlite3.Error:
    scarlet_user_preferences = {
        "preferred_name": "", "reply_style": "Preppy and upbeat",
        "large_targets": 0, "reduce_motion": 0, "auto_speak": 1, "theme": "Dark",
    }
st.session_state.scarlet_auto_speak = bool(scarlet_user_preferences["auto_speak"])
st.session_state.scarlet_gaze_targets = bool(scarlet_user_preferences["large_targets"])
st.session_state.scarlet_voice_style = scarlet_user_preferences["reply_style"]
st.session_state.accesspt_theme = scarlet_user_preferences["theme"]
if st.session_state.accesspt_theme == "Light":
    st.markdown("""<style>
    :root { color-scheme: dark; }
    .stApp { background: radial-gradient(ellipse at 80% -12%, #34465d 0%, #29384c 52%, #222f42 100%); color: #f4f7fb; }
    [data-testid="stSidebar"] { background: linear-gradient(180deg,#26364a,#1d2a3b 76%); border-right: 1px solid #44556b; }
    [data-testid="stSidebar"] [data-testid="stMarkdownContainer"], [data-testid="stSidebar"] label,
    [data-testid="stMain"] [data-testid="stMarkdownContainer"], [data-testid="stMain"] label,
    [data-testid="stMain"] h1,[data-testid="stMain"] h2,[data-testid="stMain"] h3 { color: #f4f7fb !important; }
    [data-testid="stCaptionContainer"] { color: #c1ccda !important; }
    .hero { background: linear-gradient(135deg,#3a4e68,#2d3e55); border-color: #52647b; color: #f4f7fb; }
    .hero h2,.hero p { color: #f4f7fb !important; }
    .metric-card,.section-card,[data-testid="stMetric"],[data-testid="stChatMessage"],[data-testid="stExpander"] {
        background: #34455b !important; color: #f4f7fb !important; border-color: #53647a !important; box-shadow: 0 8px 24px rgba(10,18,30,.12);
    }
    .metric-number { color: #c6dcf7; } .metric-label { color: #c1ccda; }
    .section-card,.section-card p,.section-card h2,.section-card h3,.section-card strong,
    [data-testid="stChatMessage"],[data-testid="stChatMessage"] p,[data-testid="stChatMessage"] span { color: #f4f7fb !important; }
    .stButton button,[data-testid="stFormSubmitButton"] button,[data-testid="stDownloadButton"] button {
        background: #3a4c63 !important; border-color: #63758d !important; color: #f4f7fb !important;
    }
    .stButton button *,[data-testid="stFormSubmitButton"] button * { color: #f4f7fb !important; }
    .stButton button:hover,[data-testid="stFormSubmitButton"] button:hover,[data-testid="stDownloadButton"] button:hover { background: #455a73 !important; border-color: #8499b3 !important; }
    [data-testid="stTextInput"] input,[data-testid="stTextArea"] textarea,[data-testid="stNumberInput"] input,
    [data-testid="stDateInput"] input,[data-testid="stTimeInput"] input,[data-baseweb="input"],
    [data-testid="stSelectbox"] [role="combobox"],[data-testid="stMultiSelect"] [role="combobox"] {
        background: #34455b !important; color: #f4f7fb !important; border-color: #61738b !important;
    }
    [data-testid="stTextInput"] input::placeholder,[data-testid="stTextArea"] textarea::placeholder { color: #c1ccda !important; }
    [data-testid="stTabs"] [role="tab"] { color: #c1ccda; }
    [data-testid="stTabs"] [aria-selected="true"] { color: #f4f7fb; border-bottom-color: #91bfe3; }
    [data-testid="stDataFrame"],[data-testid="stVerticalBlockBorderWrapper"] { border-color: #53647a !important; }
    [data-testid="stSidebar"] .stButton button { background: #314158 !important; color:#f4f7fb!important; }
    [data-testid="stSidebar"] .stButton button:hover { background: #40546e !important; }
    </style>""", unsafe_allow_html=True)
if st.session_state.pop("accesspt_preferences_saved", False):
    st.toast("Preferences saved.")


if "page" not in st.session_state:
    st.session_state.page = "Dashboard"

if "selected_patient" not in st.session_state:
    st.session_state.selected_patient = None


with st.sidebar:
    st.markdown("## ♿ AccessPT AI")
    st.caption("INTELLIGENT REHABILITATION SUPPORT")
    role_label = "Trainer" if current_account["role"] == "therapist" else current_account["role"].title()
    st.caption(f"Signed in: {current_account['username']} · {role_label}")
    st.divider()
    st.caption("NAVIGATION")
    if current_account["role"] == "administrator":
        pages = [
            "Dashboard", "Patient Profiles", "Trainers", "Appointments",
            "Gym Insights", "Scarlet AI", "Manage Accounts", "Patient Communications", "Security & Audit",
        ]
    elif current_account["role"] == "therapist":
        pages = ["Staff Portal"]
    else:
        pages = ["Patient Portal"]

    page_icons = {
        "Dashboard": ":material/dashboard:",
        "Patient Profiles": ":material/group:",
        "Trainers": ":material/fitness_center:",
        "Appointments": ":material/calendar_month:",
        "Gym Insights": ":material/monitoring:",
        "Scarlet AI": ":material/auto_awesome:",
        "Manage Accounts": ":material/manage_accounts:",
        "Patient Communications": ":material/chat:",
        "Security & Audit": ":material/shield:",
        "Staff Portal": ":material/badge:",
        "Patient Portal": ":material/person:",
    }

    for page in pages:
        if st.button(
            page,
            icon=page_icons.get(page),
            key=f"navigation_{page}",
            use_container_width=True
        ):
            st.session_state.page = page
            st.rerun()

    if current_account["role"] == "administrator" and st.session_state.page != "Scarlet AI":
        with st.expander("Ask Scarlet"):
            render_scarlet_chat(compact=True)

    with st.expander("Accessibility & personalization"):
        preference_key = str(current_account["id"])
        with st.form(f"scarlet_preferences_{preference_key}"):
            preferred_name = st.text_input(
                "Name Scarlet should use", value=scarlet_user_preferences["preferred_name"],
                max_chars=60, key=f"scarlet_pref_name_{preference_key}",
            )
            reply_styles = ("Preppy and upbeat", "Calm and gentle", "Direct and concise")
            reply_style = st.selectbox(
                "Reply style", reply_styles,
                index=reply_styles.index(scarlet_user_preferences["reply_style"])
                if scarlet_user_preferences["reply_style"] in reply_styles else 0,
                key=f"scarlet_pref_style_{preference_key}",
            )
            large_targets = st.checkbox(
                "Large controls for eye-gaze navigation",
                value=bool(scarlet_user_preferences["large_targets"]),
                key=f"scarlet_pref_gaze_{preference_key}",
            )
            reduce_motion = st.checkbox(
                "Reduce interface motion", value=bool(scarlet_user_preferences["reduce_motion"]),
                key=f"scarlet_pref_motion_{preference_key}",
            )
            auto_speak = st.checkbox(
                "Speak replies automatically", value=bool(scarlet_user_preferences["auto_speak"]),
                key=f"scarlet_pref_speech_{preference_key}",
            )
            theme = st.selectbox(
                "Appearance", ("Dark", "Light"),
                index=0 if scarlet_user_preferences.get("theme", "Dark") == "Dark" else 1,
                key=f"scarlet_pref_theme_{preference_key}",
            )
            save_preferences = st.form_submit_button("Save preferences")
        if save_preferences:
            try:
                save_scarlet_user_preferences(
                    current_account["id"], preferred_name, reply_style,
                    large_targets, reduce_motion, auto_speak, theme,
                )
                scarlet_user_preferences = get_scarlet_user_preferences(current_account["id"])
                st.session_state.scarlet_auto_speak = bool(scarlet_user_preferences["auto_speak"])
                st.session_state.scarlet_gaze_targets = bool(scarlet_user_preferences["large_targets"])
                st.session_state.scarlet_voice_style = scarlet_user_preferences["reply_style"]
                st.session_state.accesspt_theme = scarlet_user_preferences["theme"]
                st.session_state.accesspt_preferences_saved = True
                st.rerun()
            except (sqlite3.Error, ValueError) as exc:
                st.error(f"Preferences could not be saved. {exc}")
        st.caption("Eye-gaze navigation uses your device's eye-control pointer. Large controls and focus outlines make targets easier to select. Keyboard users can move with Tab and activate with Enter or Space.")
        if scarlet_user_preferences["large_targets"]:
            st.markdown("""<style>
            [data-testid="stButton"] button,[data-testid="stFormSubmitButton"] button,
            [data-testid="stDownloadButton"] button {min-height:58px!important;padding:12px 18px!important;font-size:1.05rem!important}
            [data-testid="stTextInput"] input,[data-testid="stTextArea"] textarea,
            [data-testid="stSelectbox"] [role="combobox"] {min-height:54px!important;font-size:1.05rem!important}
            button:focus-visible,input:focus-visible,textarea:focus-visible,[role="combobox"]:focus-visible
            {outline:4px solid #145a8d!important;outline-offset:3px!important}
            </style>""", unsafe_allow_html=True)
        if scarlet_user_preferences["reduce_motion"]:
            st.markdown("<style>*{scroll-behavior:auto!important;animation-duration:0.01ms!important;transition-duration:0.01ms!important}</style>", unsafe_allow_html=True)


    st.divider()
    if st.button("Log out", key="accesspt_logout", use_container_width=True):
        try:
            access_auth.record_audit(current_account["id"], "session.logout", "session")
        except sqlite3.Error:
            pass
        st.session_state.clear()
        st.rerun()


page = st.session_state.page

if current_account["role"] == "administrator":
    patients = get_patients()
    therapists = get_therapists()
    appointments = get_appointments()
else:
    patients, therapists, appointments = [], [], []


if page == "Dashboard":

    st.markdown(
        '<div class="main-title">AccessPT AI</div>',
        unsafe_allow_html=True
    )

    st.markdown(
        '<div class="subtitle">Physical therapy session scheduling and accessibility support.</div>',
        unsafe_allow_html=True
    )

    st.write("")

    hero_text, hero_avatar = st.columns([4, 1])
    with hero_text:
        st.markdown("""
        <div class="hero">
            <h2>Welcome to AccessPT AI</h2>
            <p>Organize patient profiles, trainer availability, and appointments in one place.</p>
        </div>
        """, unsafe_allow_html=True)
    with hero_avatar:
        show_scarlet_avatar()
        st.caption("Scarlet · Scheduling assistant")

    booked = [
        a for a in appointments
        if a["status"] == "Booked"
    ]

    col1, col2, col3 = st.columns(3)

    with col1:
        st.markdown(f"""
        <div class="metric-card">
            <div class="metric-number">{len(patients)}</div>
            <div class="metric-label">Patient Profiles</div>
        </div>
        """, unsafe_allow_html=True)

    with col2:
        st.markdown(f"""
        <div class="metric-card">
            <div class="metric-number">{len(therapists)}</div>
            <div class="metric-label">Trainers</div>
        </div>
        """, unsafe_allow_html=True)

    with col3:
        st.markdown(f"""
        <div class="metric-card">
            <div class="metric-number">{len(booked)}</div>
            <div class="metric-label">Booked Appointments</div>
        </div>
        """, unsafe_allow_html=True)

    st.write("")
    st.subheader("Recent Appointments")

    if booked:
        for appointment in booked[-5:]:
            st.markdown(f"""
            <div class="section-card">
                <strong>{appointment['patient_name']}</strong><br>
                Trainer: {appointment['therapist']}<br>
                Date: {appointment['date']}<br>
                Time: {appointment['time']}<br>
                Session length: {appointment['duration'] // 60} hour(s)
            </div>
            """, unsafe_allow_html=True)
    else:
        st.info("No appointments have been booked yet.")


elif page == "Patient Portal":

    if current_account["role"] != "patient":
        st.error("This portal is not available to your account.")
        st.stop()
    patient, patient_appointments = get_patient_portal_data(current_account["patient_id"])
    st.title("Patient Portal")
    if not patient:
        st.error("Your linked profile is unavailable. Contact the gym administrator.")
        st.stop()
    st.subheader(f"Welcome, {patient['name']}")
    st.caption("Your portal is linked to your patient profile.")
    dashboard_tab, appointments_tab, profile_tab, forms_tab, messages_tab = st.tabs(
        ["Dashboard", "My Appointments", "Patient Profile", "Forms", "Messages"]
    )
    with dashboard_tab:
        booked = [item for item in patient_appointments if item["status"] == "Booked"]
        upcoming = []
        for item in booked:
            try:
                if parse_appointment_start(item["date"], item["time"]) >= clinic_now():
                    upcoming.append(item)
            except (ValueError, TypeError):
                continue
        metric_appointments, metric_forms, metric_messages = st.columns(3)
        metric_appointments.metric("Upcoming appointments", len(upcoming))
        patient_forms = portal_data.list_forms(current_account["id"])
        metric_forms.metric("Forms submitted", len(patient_forms))
        patient_messages = portal_data.list_messages(current_account["id"], current_account["patient_id"])
        metric_messages.metric("Messages", len(patient_messages))
        if upcoming:
            next_item = min(upcoming, key=appointment_sort_key)
            st.info(
                f"Next appointment: {next_item['date']} at {next_item['time']} "
                f"with {next_item['therapist']}."
            )
        else:
            st.info("You have no upcoming booked appointments.")
        st.caption("Use Patient Profile to review your information, Forms to send an update request, and Messages to contact the physical therapy team.")
    with appointments_tab:
        st.subheader("My appointments")
        if patient_appointments:
            for appointment in patient_appointments:
                with st.container(border=True):
                    st.write(f"{appointment['date']} at {appointment['time']} · {appointment['therapist']}")
                    st.caption(f"{appointment['duration'] // 60} hour(s) · {appointment['status']}")
                    if appointment["status"] == "Booked" and st.button(
                        "Cancel this appointment", key=f"patient_cancel_{appointment['id']}"
                    ):
                        if cancel_patient_appointment(appointment["id"], current_account["patient_id"]):
                            st.success("Your appointment was cancelled.")
                            st.rerun()
                        st.warning("That appointment could not be cancelled. Refresh and check its status.")
        else:
            st.info("There are no appointments linked to your profile.")
        st.caption("Contact the physical therapy team through Messages to request an appointment.")
    with profile_tab:
        st.caption("This is the profile linked to your account. Submit a Profile correction form to request a change.")
        profile_fields = (
            ("Age", "age"), ("PT or injury background", "diagnosis"), ("Mobility", "mobility"),
            ("Transfer assistance", "transfer_assistance"), ("Wheelchair", "wheelchair"),
            ("Communication needs", "communication_needs"),
            ("Health considerations for training", "medical_considerations"),
            ("Equipment notes", "equipment_notes"),
        )
        for label, field in profile_fields:
            st.write(f"**{label}:** {display_value(patient[field])}")
    with forms_tab:
        st.subheader("Patient forms")
        with st.form("patient_portal_form", clear_on_submit=True):
            category = st.selectbox(
                "Form type", ["Profile correction", "Accessibility or communication needs", "Appointment question", "Other"]
            )
            details = st.text_area("Details for the physical therapy team", max_chars=3000)
            submitted = st.form_submit_button("Submit form")
        if submitted:
            try:
                portal_data.submit_form(current_account["id"], category, details)
                st.success("Your form was sent to the physical therapy team.")
                st.rerun()
            except (ValueError, PermissionError, sqlite3.Error) as exc:
                st.error(str(exc))
        st.subheader("My submitted forms")
        if patient_forms:
            for form_item in patient_forms:
                with st.expander(f"{form_item['category']} · {form_item['status']} · {form_item['created_at'][:10]}"):
                    st.write(form_item["details"])
        else:
            st.info("You have not submitted a form yet.")
    with messages_tab:
        st.subheader("Messages with the physical therapy team")
        render_portal_conversation(current_account, current_account["patient_id"], "patient_portal")


elif page == "Staff Portal":

    if current_account["role"] != "therapist":
        st.error("This portal is not available to your account.")
        st.stop()
    therapist, therapist_appointments, ambiguous_name = get_therapist_portal_data(
        current_account["therapist_id"]
    )
    st.title("Trainer Staff Portal")
    if not therapist:
        st.error("Your linked trainer profile is unavailable. Contact the gym administrator.")
        st.stop()
    st.subheader(therapist["name"])
    st.write("Service: Physical Therapy")
    st.write(f"Gym hours: {HOURS_LABEL}")
    st.write("Available session lengths: 1 hour, 2 hours, or 3 hours")
    if ambiguous_name:
        st.warning("Your trainer name is duplicated in gym records. Your schedule is hidden until an administrator resolves the duplicate.")
    st.subheader("My assigned appointments")
    if therapist_appointments:
        for appointment in therapist_appointments:
            with st.container(border=True):
                st.write(f"{appointment['date']} at {appointment['time']} · {appointment['patient_name'] or 'Unlinked patient'}")
                st.caption(f"{appointment['duration']} minutes · {appointment['status']}")
                if appointment["patient_name"]:
                    with st.expander("Assigned patient details"):
                        st.write(f"PT or injury background: {display_value(appointment['diagnosis'])}")
                        st.write(f"Mobility: {display_value(appointment['mobility'])}")
                        st.write(f"Communication needs: {display_value(appointment['communication_needs'])}")
                        st.write(f"Equipment notes: {display_value(appointment['equipment_notes'])}")
    else:
        st.info("No appointments are assigned to this trainer profile.")
    st.divider()
    st.subheader("Patient messages and forms")
    try:
        assigned_patients = portal_data.visible_patients(current_account["id"])
        render_staff_patient_communications(current_account, assigned_patients, "therapist_staff")
    except (PermissionError, sqlite3.Error) as exc:
        st.error(str(exc))


elif page == "Manage Accounts":

    if current_account["role"] != "administrator":
        st.error("Administrator permission is required.")
        st.stop()
    st.title("Account Access")
    st.write("Create one-time registration codes for existing patient and trainer profiles.")
    patient_tab, therapist_tab = st.tabs(["Invite a patient", "Invite a trainer"])
    with patient_tab:
        if patients:
            patient_labels = {f"{patient['name']} (ID {patient['id']})": patient["id"] for patient in patients}
            patient_label = st.selectbox("Patient profile", list(patient_labels), key="invite_patient_profile")
            if st.button("Create patient registration code", key="create_patient_invite"):
                try:
                    st.session_state.new_registration_code = access_auth.create_invite(
                        "patient", patient_labels[patient_label], current_account["id"]
                    )
                    st.session_state.new_registration_role = "Patient"
                except (ValueError, PermissionError, sqlite3.Error) as exc:
                    st.error(str(exc))
        else:
            st.info("Create a patient profile before inviting a patient account.")
    with therapist_tab:
        if therapists:
            therapist_labels = {f"{therapist['name']} (ID {therapist['id']})": therapist["id"] for therapist in therapists}
            therapist_label = st.selectbox("Trainer profile", list(therapist_labels), key="invite_therapist_profile")
            if st.button("Create trainer registration code", key="create_therapist_invite"):
                try:
                    st.session_state.new_registration_code = access_auth.create_invite(
                        "therapist", therapist_labels[therapist_label], current_account["id"]
                    )
                    st.session_state.new_registration_role = "Trainer"
                except (ValueError, PermissionError, sqlite3.Error) as exc:
                    st.error(str(exc))
        else:
            st.info("Create a trainer profile before inviting a trainer.")
    if st.session_state.get("new_registration_code"):
        st.warning("Copy this code and give it directly to the intended person. It is shown here only for this app session.")
        st.code(st.session_state.new_registration_code)
        st.caption(f"Role: {st.session_state.get('new_registration_role', 'Account')} · Expires in 7 days · Single use")

    st.subheader("Registered accounts")
    accounts = access_auth.list_accounts(current_account["id"])
    if accounts:
        st.dataframe(
            [{"ID": a["id"], "Username": a["username"], "Role": "Trainer" if a["role"] == "therapist" else a["role"].title(),
              "Patient profile ID": a["patient_id"], "Trainer profile ID": a["therapist_id"],
              "Active": bool(a["is_active"])} for a in accounts],
            use_container_width=True, hide_index=True,
        )
        account_choices = {
            f"{a['username']} · {'Trainer' if a['role'] == 'therapist' else a['role'].title()} · {'Active' if a['is_active'] else 'Disabled'} (ID {a['id']})": a
            for a in accounts
        }
        chosen_label = st.selectbox("Account to manage", list(account_choices), key="manage_account_choice")
        chosen = account_choices[chosen_label]
        if chosen["id"] != current_account["id"]:
            if chosen["is_active"] and st.button("Disable selected account", key="disable_account"):
                try:
                    access_auth.set_account_active(chosen["id"], False, current_account["id"])
                    st.success("Account disabled.")
                    st.rerun()
                except (ValueError, PermissionError, sqlite3.Error) as exc:
                    st.error(str(exc))
            elif not chosen["is_active"] and st.button("Re-enable selected account", key="enable_account"):
                try:
                    access_auth.set_account_active(chosen["id"], True, current_account["id"])
                    st.success("Account re-enabled.")
                    st.rerun()
                except (ValueError, PermissionError, sqlite3.Error) as exc:
                    st.error(str(exc))
    else:
        st.info("No accounts are registered yet.")


elif page == "Patient Communications":

    if current_account["role"] != "administrator":
        st.error("Administrator permission is required.")
        st.stop()
    st.title("Patient Communications")
    patient_messages_tab, patient_forms_tab = st.tabs(["Messages", "Submitted Forms"])
    patient_records = [{"id": item["id"], "name": item["name"]} for item in patients]
    with patient_messages_tab:
        if patient_records:
            options = {f"{item['name']} (ID {item['id']})": item["id"] for item in patient_records}
            selected_label = st.selectbox("Patient conversation", list(options), key="admin_patient_message_choice")
            render_portal_conversation(current_account, options[selected_label], "admin_patient_messages")
        else:
            st.info("Create a patient profile before opening a patient conversation.")
    with patient_forms_tab:
        st.subheader("Forms to review")
        submissions = portal_data.list_forms(current_account["id"])
        if not submissions:
            st.info("No patient forms have been submitted.")
        for form_item in submissions:
            with st.expander(
                f"{form_item['patient_name']} · {form_item['category']} · "
                f"{form_item['status']} · {form_item['created_at'][:10]}"
            ):
                st.write(form_item["details"])
                next_status = st.selectbox(
                    "Review status", ["Submitted", "In review", "Completed"],
                    index=["Submitted", "In review", "Completed"].index(form_item["status"]),
                    key=f"admin_form_status_{form_item['id']}",
                )
                if next_status != form_item["status"] and st.button(
                    "Save form status", key=f"admin_form_save_{form_item['id']}"
                ):
                    try:
                        portal_data.update_form_status(current_account["id"], form_item["id"], next_status)
                        st.rerun()
                    except (ValueError, PermissionError, sqlite3.Error) as exc:
                        st.error(str(exc))


elif page == "Security & Audit":

    if current_account["role"] != "administrator":
        st.error("Administrator permission is required.")
        st.stop()
    st.title("Security & Audit")
    st.caption("Recent account and record actions. The audit view excludes patient names, clinical details, and message contents.")
    limit = st.selectbox("Events to show", [50, 100, 200, 500], index=1, key="audit_limit")
    try:
        events = access_auth.list_audit_events(current_account["id"], limit)
        if events:
            st.dataframe([
                {"Time (UTC)": event["occurred_at"],
                 "Actor": event["actor_username"] or "Unknown account",
                 "Action": event["action"], "Resource": event["resource_type"],
                 "Resource ID": event["resource_id"], "Outcome": event["outcome"]}
                for event in events
            ], use_container_width=True, hide_index=True)
        else:
            st.info("No audit events have been recorded yet.")
    except (PermissionError, ValueError, sqlite3.Error) as exc:
        st.error(f"Audit history could not be loaded. {exc}")
    st.subheader("Local data protection")
    st.write("The database file and SQLite sidecar files are restricted to the current macOS user, and SQLite secure deletion is enabled for future deletes. SQLite data is not encrypted by this app. For real patient information, enable FileVault on the Mac and keep protected backups; use a vetted encrypted database deployment before moving the database to a shared or network location.")


elif page == "Patient Profiles":

    st.title("Patient Profiles")
    st.write("Create and manage patient profiles for physical therapy sessions.")

    with st.expander("Add New Patient", expanded=True):

        with st.form("patient_form"):

            name = st.text_input("Patient Name")

            col1, col2 = st.columns(2)

            with col1:
                age = st.number_input(
                    "Age",
                    min_value=0,
                    max_value=120,
                    value=18
                )

                diagnosis = st.text_input("PT background or injury information")

                mobility = st.selectbox(
                    "Mobility",
                    [
                        "Independent",
                        "Wheelchair",
                        "Walker",
                        "Cane",
                        "Limited Mobility",
                        "Other"
                    ]
                )

                transfer = st.selectbox(
                    "Transfer Assistance",
                    [
                        "Independent",
                        "Some Assistance",
                        "Full Assistance",
                        "Not Applicable"
                    ]
                )

            with col2:
                wheelchair = st.selectbox(
                    "Wheelchair Information",
                    [
                        "Not Applicable",
                        "Manual Wheelchair",
                        "Power Wheelchair",
                        "Other"
                    ]
                )

                communication = st.text_area(
                    "Communication Needs"
                )

                medical = st.text_area(
                    "Health considerations for training"
                )

                equipment = st.text_area(
                    "Equipment Notes"
                )

            appointment_length = st.selectbox(
                "Preferred Session Length",
                list(SESSION_DURATIONS),
                format_func=lambda minutes: f"{minutes // 60} hour" + ("" if minutes == 60 else "s"),
            )

            submitted = st.form_submit_button(
                "Save Patient",
                use_container_width=True
            )

            if submitted:

                if not name.strip():
                    st.error("Please enter a patient name.")

                else:
                    add_patient(
                        name,
                        age,
                        diagnosis,
                        mobility,
                        transfer,
                        wheelchair,
                        communication,
                        medical,
                        appointment_length,
                        equipment
                    )

                    st.success("Patient profile saved!")
                    st.rerun()

    st.divider()

    st.subheader("Existing Patients")

    search = st.text_input("Search Patients")

    filtered_patients = [
        patient for patient in patients
        if search.lower() in patient["name"].lower()
    ]

    if filtered_patients:

        for patient in filtered_patients:

            with st.expander(patient["name"]):

                st.write(f"Age: {display_value(patient['age'])}")
                st.write(f"PT or injury background: {display_value(patient['diagnosis'])}")
                st.write(f"Mobility: {display_value(patient['mobility'])}")
                st.write(
                    f"Transfer Assistance: {display_value(patient['transfer_assistance'])}"
                )
                st.write(f"Wheelchair: {display_value(patient['wheelchair'])}")
                st.write(
                    f"Communication Needs: {display_value(patient['communication_needs'])}"
                )
                st.write(
                    f"Health considerations for training: {display_value(patient['medical_considerations'])}"
                )
                st.write(f"Preferred session length: {normalize_session_duration(patient['appointment_length']) // 60} hour(s)")
                st.write(f"Equipment Notes: {display_value(patient['equipment_notes'])}")

                st.markdown("#### Trainer matching preferences")
                with st.form(f"patient_matching_{patient['id']}"):
                    specialties = ["No preference recorded", *SPECIALTIES]
                    current = patient["requested_specialty"] or specialties[0]
                    if current not in specialties:
                        current = specialties[0]
                    specialty = st.selectbox(
                        "Physical therapy preference", specialties, index=specialties.index(current)
                    )
                    accommodations = st.multiselect(
                        "Requested accommodations", ACCOMMODATIONS,
                        default=accommodation_defaults(patient["requested_accommodations"])
                    )
                    save = st.form_submit_button("Save matching preferences")
                if save:
                    save_patient_matching(
                        patient["id"], None if specialty == specialties[0] else specialty, accommodations
                    )
                    st.rerun()

                if st.button(
                    "Delete Patient",
                    key=f"delete_patient_{patient['id']}"
                ):
                    delete_patient(patient["id"])
                    st.rerun()

    else:
        st.info("No matching patients found.")


elif page == "Trainers":

    st.title("Trainers")
    st.write(f"Manage physical therapy trainers. Gym hours: {HOURS_LABEL}. Sessions are 1, 2, or 3 hours.")

    with st.expander("Add Trainer", expanded=True):

        with st.form("therapist_form"):

            name = st.text_input("Trainer Name")

            st.caption("Service: Physical Therapy")
            specialty = "Physical Therapy"

            st.caption(f"Standard hours: {HOURS_LABEL}")
            st.caption("Available session lengths: 1 hour, 2 hours, or 3 hours.")

            submitted = st.form_submit_button(
                "Save Trainer",
                use_container_width=True
            )

            if submitted:

                if not name.strip():
                    st.error("Enter a trainer name.")

                else:
                    add_therapist(
                        name,
                        specialty,
                        HOURS_LABEL,
                        max(SESSION_DURATIONS)
                    )

                    st.success("Trainer added!")
                    st.rerun()

    st.divider()

    st.subheader("Registered Trainers")

    if therapists:

        for therapist in therapists:

            with st.expander(therapist["name"]):

                st.write("Service: Physical Therapy")
                st.write(f"Hours: {HOURS_LABEL}")
                st.write("Session lengths: 1 hour, 2 hours, or 3 hours")

                st.markdown("#### Matching information")
                with st.form(f"therapist_matching_{therapist['id']}"):
                    supported = st.multiselect(
                        "Accommodations this trainer can arrange", ACCOMMODATIONS,
                        default=accommodation_defaults(therapist["supported_accommodations"])
                    )
                    st.caption("Save after reviewing these items. An unsaved list is treated as unknown.")
                    save = st.form_submit_button("Save matching information")
                if save:
                    save_therapist_matching(therapist["id"], supported)
                    st.rerun()

                if st.button(
                    "Delete Trainer",
                    key=f"delete_therapist_{therapist['id']}"
                ):
                    delete_therapist(therapist["id"])
                    st.rerun()

    else:
        st.info("No trainers have been added yet.")


elif page == "Appointments":

    st.title("Appointments")
    st.write("Schedule and manage patient appointments.")

    if not patients:
        st.warning("Add a patient profile before scheduling.")

    elif not therapists:
        st.warning("Add a trainer before scheduling.")

    else:

        st.subheader("Schedule Appointment")

        patient_options = {
            f"{p['name']} (ID: {p['id']})": p
            for p in patients
        }

        selected_patient_name = st.selectbox(
            "Select Patient",
            list(patient_options.keys())
        )

        selected_patient = patient_options[selected_patient_name]

        appointment_date = st.date_input(
            "Appointment Date",
            min_value=clinic_today()
        )

        appointment_time = st.time_input(
            "Appointment Time",
            value=OPEN_TIME,
        )
        st.caption(f"Trainer hours: {HOURS_LABEL}")

        duration = st.selectbox(
            "Session Length",
            list(SESSION_DURATIONS),
            index=list(SESSION_DURATIONS).index(
                normalize_session_duration(selected_patient["appointment_length"])
            ),
            format_func=lambda minutes: f"{minutes // 60} hour" + ("" if minutes == 60 else "s"),
        )

        matching_therapists = get_matching_therapists(duration)

        available_therapists = [
            therapist for therapist in matching_therapists
            if therapist_is_available(
                therapist["name"],
                str(appointment_date),
                appointment_time.strftime("%H:%M"),
                duration
            )
        ]

        available_therapists = rank_therapists(selected_patient, available_therapists)

        if available_therapists:

            therapist_options = {
                f"{t['name']} — Physical Therapy": t
                for t in available_therapists
            }

            selected_therapist_name = st.selectbox(
                "Available Trainer",
                list(therapist_options.keys())
            )

            selected_therapist = therapist_options[
                selected_therapist_name
            ]

            st.caption(match_description(selected_patient, selected_therapist))
            if st.button(
                "Book Appointment",
                use_container_width=True
            ):

                success = book_appointment(
                    selected_patient["id"],
                    selected_patient["name"],
                    str(appointment_date),
                    appointment_time.strftime("%H:%M"),
                    selected_therapist["name"],
                    duration
                )

                if success:
                    st.success("Appointment successfully booked!")
                    st.rerun()

                else:
                    st.error(
                        "That trainer is no longer available "
                        "at the selected time."
                    )

        else:
            st.warning(
                "No matching trainers are available "
                "for this date, time, and session length."
            )

    appointments = get_appointments()
    st.divider()
    calendar_tab, week_tab, records_tab = st.tabs(
        ["Monthly Calendar", "Weekly Calendar", "Appointment Records"]
    )
    with calendar_tab:
        if "appointments_calendar_month" not in st.session_state:
            today = clinic_today()
            st.session_state.appointments_calendar_month = date(today.year, today.month, 1)
        month_value = st.session_state.appointments_calendar_month
        nav_left, month_label, nav_right = st.columns([1, 4, 1])
        with nav_left:
            if st.button("← Previous", key="appointments_calendar_previous"):
                year, month = month_value.year, month_value.month - 1
                if month == 0:
                    year, month = year - 1, 12
                st.session_state.appointments_calendar_month = date(year, month, 1)
                st.rerun()
        with month_label:
            st.subheader(month_value.strftime("%B %Y"))
        with nav_right:
            if st.button("Next →", key="appointments_calendar_next"):
                year, month = month_value.year, month_value.month + 1
                if month == 13:
                    year, month = year + 1, 1
                st.session_state.appointments_calendar_month = date(year, month, 1)
                st.rerun()

        patient_calendar, therapist_calendar = st.tabs(["Patient Calendar", "Trainer Calendar"])
        with patient_calendar:
            patient_choices = {"All patients": None}
            patient_choices.update({f"{p['name']} (ID {p['id']})": p["id"] for p in patients})
            patient_filter = st.selectbox(
                "Show appointments for", list(patient_choices), key="appointments_patient_calendar_filter"
            )
            calendar_appointments = [
                item for item in appointments
                if (patient_choices[patient_filter] is None or item["patient_id"] == patient_choices[patient_filter])
                and item["status"] == "Booked"
            ]
            render_appointment_month_grid(month_value, calendar_appointments, "therapist")
        with therapist_calendar:
            therapist_choices = [item["name"] for item in therapists]
            selected_calendar_therapist = st.selectbox(
                "Show appointments for trainer",
                therapist_choices or ["No trainers"],
                key="appointments_therapist_calendar_filter",
            )
            calendar_appointments = [
                item for item in appointments
                if therapist_choices and item["therapist"] == selected_calendar_therapist
                and item["status"] == "Booked"
            ]
            render_appointment_month_grid(month_value, calendar_appointments, "patient_name")
        st.caption("Booked appointments are shown. Cancelled appointments remain available in Appointment Records.")

    with week_tab:
        if "appointments_calendar_week" not in st.session_state:
            today = clinic_today()
            st.session_state.appointments_calendar_week = today - timedelta(days=today.weekday())
        week_start = st.session_state.appointments_calendar_week
        previous, week_label, following = st.columns([1, 4, 1])
        with previous:
            if st.button("← Previous week", key="appointments_week_previous"):
                st.session_state.appointments_calendar_week = week_start - timedelta(days=7)
                st.rerun()
        with week_label:
            st.subheader(f"{week_start:%b %d} – {(week_start + timedelta(days=6)):%b %d, %Y}")
        with following:
            if st.button("Next week →", key="appointments_week_next"):
                st.session_state.appointments_calendar_week = week_start + timedelta(days=7)
                st.rerun()
        render_appointment_week_view(week_start, appointments)

    with records_tab:
        st.subheader("Appointment Records")
        if appointments:
            for appointment in appointments:
                with st.expander(
                    f"{appointment['patient_name']} — "
                    f"{appointment['date']} at {appointment['time']}"
                ):
                    st.write(f"Appointment ID: {appointment['id']}")
                    st.write(f"Trainer: {appointment['therapist']}")
                    st.write(f"Session length: {appointment['duration'] // 60} hour(s)")
                    st.write(f"Status: {appointment['status']}")
                    if appointment["status"] == "Booked":
                        if st.button("Cancel Appointment", key=f"cancel_{appointment['id']}"):
                            cancel_appointment(appointment["id"])
                            st.success("Appointment cancelled.")
                            st.rerun()
        else:
            st.info("No appointments have been created.")


elif page == "Gym Insights":

    st.title("Gym Insights")
    st.write("Explore physical therapy session activity and patient profile documentation.")

    today = clinic_today()
    selected_range = st.date_input(
        "Appointment date range",
        value=(today - timedelta(days=29), today),
        key="insights_date_range"
    )
    if not isinstance(selected_range, (tuple, list)) or len(selected_range) != 2:
        st.info("Select both a start and an end date.")
        st.stop()
    start, end = selected_range
    if end < start or (end - start).days > 365:
        st.warning("Choose a range of up to 366 days.")
        st.stop()

    data = clinic_insights_for(start, end)
    counts = data["counts"]
    rate = cancellation_rate(counts)
    col1, col2, col3 = st.columns(3)
    col1.metric("Booked", counts["Booked"])
    col2.metric("Cancelled", counts["Cancelled"])
    col3.metric("Cancellation rate", f"{rate:.1f}%" if rate is not None else "No records")

    st.caption("Based on scheduled appointment dates. Rate uses booked plus cancelled records.")
    st.subheader("Weekly activity")
    import pandas as pd
    weekly = pd.DataFrame(data["weekly"]).set_index("week")
    st.bar_chart(weekly[["Booked", "Cancelled"]])

    st.subheader("Trainer workload")
    if data["therapists"]:
        st.dataframe(data["therapists"], use_container_width=True, hide_index=True)
    else:
        st.info("No booked or cancelled records in this range.")
    st.caption("Booked minutes are scheduled time. Working hours and attendance are not recorded here.")

    st.subheader("Profile documentation")
    st.caption("Current profiles, regardless of the date range.")
    labels = {
        "mobility": "Mobility",
        "transfer_assistance": "Transfer assistance",
        "wheelchair": "Wheelchair information",
        "communication_needs": "Communication needs",
    }
    for key, label in labels.items():
        st.write(f"{label} · {data['coverage'][key]} of {data['patient_count']} profiles recorded")

    st.subheader("Scarlet's summary")
    st.markdown(summarize_insights(data))
    st.caption("Ask Scarlet for gym insights, cancellation rate, trainer workload, or accessibility coverage.")


elif page == "Scarlet AI":

    st.title("Scarlet AI")

    st.markdown(
        '<div class="subtitle">Your AccessPT AI scheduling assistant.</div>',
        unsafe_allow_html=True
    )
    st.caption("Hands-free voice conversation is available from the microphone beside Scarlet. Tap it to start or end listening; you can interrupt while she speaks.")

    st.write("")

    st.markdown("""
    <div class="hero">
        <h2>Meet Scarlet</h2>
        <p>
        Ask me about patient profiles, trainer matching,
        appointment availability, and scheduling.
        </p>
    </div>
    """, unsafe_allow_html=True)

    col1, col2 = st.columns([1, 2])

    with col1:

        render_scarlet_live_voice()
        st.markdown("""
        <div class="section-card">
            <h3>Scarlet</h3>
            <p>
            Hi! I'm Scarlet, your AccessPT AI assistant.
            I'm here to help make scheduling easier.
            </p>
            <p>
            I can help you find patients, understand
            appointment information, and answer
            general scheduling questions.
            </p>
        </div>
        """, unsafe_allow_html=True)

    with col2:

        st.subheader("Chat with Scarlet")

        render_scarlet_monitor()
        render_scarlet_attachments()
        brain = get_scarlet_brain()
        with st.expander("Scarlet memory settings"):
            st.caption("Conversation context lasts for this chat. Saved defaults apply to the physical therapy gym and contain no patient details.")
            preferences = brain.scheduling_preferences()
            with st.form("scarlet_memory_preferences"):
                periods = ("any", "morning", "afternoon")
                durations = SESSION_DURATIONS
                period = st.selectbox("Default search time", periods, index=periods.index(preferences["period"]))
                duration = st.selectbox("Fallback session length", durations, index=durations.index(normalize_session_duration(preferences["duration"])), format_func=lambda minutes: f"{minutes // 60} hour" + ("" if minutes == 60 else "s"))
                save = st.form_submit_button("Save gym defaults")
            if save:
                if brain.save_scheduling_preferences(period, duration):
                    st.success("Gym defaults saved.")
                else:
                    st.warning("Memory could not be saved. Check the local app folder permissions.")
            st.divider()
            st.caption("Notes are stored locally in the app database. This app has no user sign-in, so anyone with access to it may see them. Avoid sensitive details.")
            scope = st.radio("Note profile", ("Personal", "Client"), key="scarlet_note_scope")
            owner = "local"
            kind = "personal"
            if scope == "Client":
                kind = "client"
                patients = get_patients()
                if patients:
                    names = {p["id"]: p["name"] for p in patients}
                    owner = st.selectbox("Select client", list(names), format_func=lambda x: names[x], key="scarlet_note_client")
                else:
                    owner = None
                    st.info("Add a patient profile first.")
            if owner is not None:
                try:
                    notes = brain.memory_notes(kind, owner)
                except Exception:
                    notes = []
                    st.warning("Local notes could not be loaded.")
                for note_id, category, note in notes:
                    row, remove = st.columns([4, 1])
                    row.write(f"**{category.title()}** · {note}")
                    if remove.button("Delete", key=f"scarlet_delete_{kind}_{owner}_{note_id}"):
                        brain.delete_memory_note(kind, owner, note_id)
                        st.rerun()
                with st.form("scarlet_add_note"):
                    category = st.selectbox(
                        "Note category", ("Preference", "Workflow", "Reference", "Other"),
                        key="scarlet_note_category",
                    )
                    note = st.text_area("New note", max_chars=500, placeholder="Add one short, useful note")
                    consent = st.checkbox("I have permission to save this note")
                    add = st.form_submit_button("Save note")
                if add:
                    if not consent:
                        st.warning("Confirm permission before saving.")
                    else:
                        ok, message = brain.add_memory_note(kind, owner, note, category.casefold())
                        if ok:
                            st.rerun()
                        else:
                            st.warning(message)
            if kind == "client" and owner is not None:
                use_client = st.checkbox("Use this client's saved notes in general chat", key=f"scarlet_use_client_{owner}")
                brain.set_client_memory(owner if use_client else None)
            else:
                brain.set_client_memory(None)
            if brain.memory_error:
                st.warning("Local memory is unavailable. Scheduling and patient lookup still work.")

        render_scarlet_chat()
