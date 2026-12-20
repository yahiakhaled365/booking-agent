from datetime import date, datetime, time, timedelta
from pathlib import Path
from random import Random

from psycopg import Connection

from app import clock

PATIENTS = [
    "Amal Noor", "Basma Ali", "Dina Adel", "Farah Omar", "Hala Samir",
    "Iman Nabil", "Jana Fady", "Laila Amin", "Mona Zaki", "Nada Tarek",
    "Adam Said", "Badr Hani", "Fadi Karim", "Hassan Mostafa", "Khaled Ziad",
    "Malek Sami", "Nader Ramy", "Omar Yassin", "Rami Salem", "Zein Amir",
]
DOCTORS = [
    ("Salma Hassan", "general practice"),
    ("Yara Hamdi", "dermatology"),
    ("Tamer Kamal", "cardiology"),
]


def slot_times(today: date) -> list[datetime]:
    """Return seven hourly starts on each of the next five clinic days."""
    starts = []
    for offset in range(1, 8):
        day = today + timedelta(days=offset)
        if day.weekday() in (4, 5):  # Closed Friday and Saturday.
            continue
        for hour in range(9, 16):
            starts.append(datetime.combine(day, time(hour)))
    return starts


def seed_slots(db: Connection, patient_ids: list[int]) -> None:
    """Create each doctor's schedule and confirm one fifth of the slots."""
    starts = slot_times(clock.clinic_now().date())
    rng = Random(42)
    for doctor in DOCTORS:
        doctor_id, = db.execute(
            "INSERT INTO doctors (name, specialty) VALUES (%s, %s) RETURNING id",
            doctor,
        ).fetchone()
        booked = rng.sample(starts, len(starts) // 5)
        for start in starts:
            status = "booked" if start in booked else "free"
            slot_id, = db.execute(
                "INSERT INTO slots (doctor_id, start_time, status) "
                "VALUES (%s, %s, %s) RETURNING id",
                (doctor_id, start, status),
            ).fetchone()
            if status == "booked":
                db.execute(
                    "INSERT INTO bookings (patient_id, slot_id, status) "
                    "VALUES (%s, %s, 'confirmed')",
                    (rng.choice(patient_ids), slot_id),
                )


def initialize(db: Connection) -> None:
    """Create the schema and seed only an empty clinic."""
    db.execute(Path(__file__).with_name("schema.sql").read_text())
    if db.execute("SELECT 1 FROM patients UNION ALL SELECT 1 FROM doctors LIMIT 1").fetchone():
        return

    patient_ids = []
    for index, name in enumerate(PATIENTS):
        insurance = "Demo Plan A" if index % 2 == 0 else "Demo Plan B"
        patient_id, = db.execute(
            "INSERT INTO patients (name, insurance) VALUES (%s, %s) RETURNING id",
            (name, insurance),
        ).fetchone()
        patient_ids.append(patient_id)
    seed_slots(db, patient_ids)


def top_up_slots(db: Connection) -> None:
    """Fill gaps in every doctor's schedule for the next five clinic days."""
    for start in slot_times(clock.clinic_now().date()):
        db.execute(
            """
            INSERT INTO slots (doctor_id, start_time, status)
            SELECT id, %s, 'free' FROM doctors
            ON CONFLICT (doctor_id, start_time) DO NOTHING
            """,
            (start,),
        )
