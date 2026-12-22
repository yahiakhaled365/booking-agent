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


def seed_clinic(db: Connection) -> None:
    """Seed patients and schedules only for an empty clinic."""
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


def seed_referrals(db: Connection) -> None:
    """Add demo referrals only where the patient has no history for that specialty."""
    # Serialize startup checks without restricting future referrals.
    db.execute("LOCK TABLE referrals IN SHARE ROW EXCLUSIVE MODE")
    patients = db.execute(
        "SELECT id FROM patients WHERE insurance = 'Demo Plan A' ORDER BY id LIMIT 8"
    ).fetchall()
    now = clock.clinic_now()
    for index, (patient_id,) in enumerate(patients):
        specialty = "dermatology" if index < 3 or index == 6 else "cardiology"
        if index < 6:
            status, issued, expires = "valid", now - timedelta(days=7), now + timedelta(days=30)
        else:
            status, issued, expires = "expired", now - timedelta(days=60), now - timedelta(days=1)
        db.execute(
            """
            INSERT INTO referrals (patient_id, specialty, status, issued_at, expires_at)
            SELECT %s, %s, %s, %s, %s
            WHERE NOT EXISTS (
                SELECT 1 FROM referrals WHERE patient_id = %s AND specialty = %s
            )
            """,
            (patient_id, specialty, status, issued, expires, patient_id, specialty),
        )


def initialize(db: Connection) -> None:
    """Install missing tables and demo policies even in a populated clinic."""
    db.execute(Path(__file__).with_name("schema.sql").read_text())
    seed_clinic(db)
    db.execute("""
        INSERT INTO coverage_rules
            (plan, specialty, covered, patient_cost_cents, referral_required)
        VALUES
            ('Demo Plan A', 'general practice', true, 1000, false),
            ('Demo Plan A', 'dermatology', true, 2500, true),
            ('Demo Plan A', 'cardiology', true, 3500, true),
            ('Demo Plan B', 'general practice', true, 1500, false),
            ('Demo Plan B', 'dermatology', false, 10000, false),
            ('Demo Plan B', 'cardiology', true, 4500, false),
            ('Self-pay', 'general practice', false, 6000, false),
            ('Self-pay', 'dermatology', false, 10000, false),
            ('Self-pay', 'cardiology', false, 15000, false)
        ON CONFLICT (plan, specialty) DO NOTHING
    """)
    seed_referrals(db)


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
