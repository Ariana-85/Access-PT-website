
import sqlite3
import json


def get_connection():
    connection = sqlite3.connect("accesspt.db")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def init_db():
    connection = get_connection()

    connection.execute("""
        CREATE TABLE IF NOT EXISTS patients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            age INTEGER,
            diagnoses TEXT,
            injury_date TEXT,
            injury_level TEXT,
            classification TEXT,
            mobility TEXT,
            transfer TEXT,
            medical_considerations TEXT,
            other_medical_info TEXT,
            wheelchair_type TEXT,
            equipment TEXT,
            equipment_notes TEXT,
            appointment_length TEXT
        )
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS appointments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            appointment_date TEXT NOT NULL,
            appointment_time TEXT NOT NULL,
            therapist TEXT NOT NULL,
            duration INTEGER NOT NULL,
            status TEXT DEFAULT 'Available',
            patient_id INTEGER REFERENCES patients(id)
        )
    """)

    # Safely update an existing appointments table.
    # Existing appointments will remain in the database.
    columns = connection.execute(
        "PRAGMA table_info(appointments)"
    ).fetchall()

    column_names = [column["name"] for column in columns]

    if "patient_id" not in column_names:
        connection.execute("""
            ALTER TABLE appointments
            ADD COLUMN patient_id INTEGER REFERENCES patients(id)
        """)

    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_appointments_patient
        ON appointments(patient_id)
    """)

    connection.commit()
    connection.close()


def save_patient(profile):
    connection = get_connection()

    cursor = connection.execute("""
        INSERT INTO patients (
            name,
            age,
            diagnoses,
            injury_date,
            injury_level,
            classification,
            mobility,
            transfer,
            medical_considerations,
            other_medical_info,
            wheelchair_type,
            equipment,
            equipment_notes,
            appointment_length
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        profile["name"],
        profile["age"],
        json.dumps(profile["diagnoses"]),
        profile["injury_date"],
        profile["injury_level"],
        profile["classification"],
        profile["mobility"],
        profile["transfer"],
        json.dumps(profile["medical_considerations"]),
        profile["other_medical_info"],
        profile["wheelchair_type"],
        json.dumps(profile["equipment"]),
        profile["equipment_notes"],
        profile["appointment_length"]
    ))

    patient_id = cursor.lastrowid

    connection.commit()
    connection.close()

    return patient_id


def get_patients():
    connection = get_connection()

    patients = connection.execute("""
        SELECT * FROM patients
        ORDER BY id DESC
    """).fetchall()

    connection.close()

    return patients


def get_patient_by_name(name):
    connection = get_connection()

    patient = connection.execute("""
        SELECT * FROM patients
        WHERE LOWER(name) = LOWER(?)
        ORDER BY id DESC
        LIMIT 1
    """, (name.strip(),)).fetchone()

    connection.close()

    return patient


def get_patient_by_id(patient_id):
    connection = get_connection()

    patient = connection.execute("""
        SELECT * FROM patients
        WHERE id = ?
    """, (patient_id,)).fetchone()

    connection.close()

    return patient


def link_appointment_to_patient(appointment_id, patient_id):
    connection = get_connection()

    patient = connection.execute("""
        SELECT id FROM patients
        WHERE id = ?
    """, (patient_id,)).fetchone()

    if patient is None:
        connection.close()
        return False

    cursor = connection.execute("""
        UPDATE appointments
        SET patient_id = ?
        WHERE id = ?
    """, (patient_id, appointment_id))

    connection.commit()

    success = cursor.rowcount > 0

    connection.close()

    return success


def get_patient_appointments(patient_id):
    connection = get_connection()

    appointments = connection.execute("""
        SELECT
            appointments.*,
            patients.name AS patient_name
        FROM appointments
        LEFT JOIN patients
            ON appointments.patient_id = patients.id
        WHERE appointments.patient_id = ?
        ORDER BY
            appointments.appointment_date,
            appointments.appointment_time
    """, (patient_id,)).fetchall()

    connection.close()

    return appointments


def save_therapist(name, specialty, availability, appointment_duration=60):
    connection = get_connection()

    connection.execute("""
        CREATE TABLE IF NOT EXISTS therapists (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            specialty TEXT,
            availability TEXT,
            appointment_duration INTEGER DEFAULT 60
        )
    """)

    connection.execute("""
        INSERT INTO therapists (
            name,
            specialty,
            availability,
            appointment_duration
        )
        VALUES (?, ?, ?, ?)
    """, (name, specialty, availability, appointment_duration))

    connection.commit()
    connection.close()


def get_therapists():
    connection = get_connection()

    connection.execute("""
        CREATE TABLE IF NOT EXISTS therapists (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            specialty TEXT,
            availability TEXT,
            appointment_duration INTEGER DEFAULT 60
        )
    """)

    therapists = connection.execute("""
        SELECT * FROM therapists ORDER BY name
    """).fetchall()

    connection.close()
    return therapists