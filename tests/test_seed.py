from typing import Iterator

import pytest
from psycopg import Connection

from app import clock
from app.db import connect
from app.seed import initialize, slot_times, top_up_slots


def test_seed_twice() -> None:
    """Check repeated startup in an isolated schema without changing clinic data."""
    with connect() as db:
        db.execute("CREATE SCHEMA seed_test")
        db.execute("SET LOCAL search_path TO seed_test")
        initialize(db)
        initialize(db)

        assert db.execute("SELECT count(*) FROM patients").fetchone() == (20,)
        assert db.execute("SELECT count(*) FROM doctors").fetchone() == (3,)
        assert db.execute("SELECT count(*) FROM slots").fetchone() == (105,)
        assert db.execute("SELECT count(*) FROM bookings").fetchone() == (21,)
        assert db.execute(
            "SELECT count(*) FROM slots WHERE status = 'booked'"
        ).fetchone() == (21,)
        mismatches = db.execute("""
            SELECT s.id FROM slots s
            LEFT JOIN bookings b ON b.slot_id = s.id AND b.status = 'confirmed'
            GROUP BY s.id
            HAVING count(b.id) <> CASE WHEN s.status = 'booked' THEN 1 ELSE 0 END
        """).fetchall()
        assert mismatches == []
        db.rollback()


@pytest.fixture
def clinic() -> Iterator[Connection]:
    """Provide a seeded clinic isolated from the running API."""
    with connect() as db:
        db.execute("CREATE SCHEMA seed_test")
        db.execute("SET LOCAL search_path TO seed_test")
        initialize(db)
        yield db
        db.rollback()


def test_top_up_twice(clinic: Connection) -> None:
    """Fill one gap and verify that a second run changes nothing."""
    clinic.execute("""
        DELETE FROM slots WHERE id = (SELECT min(id) FROM slots WHERE status = 'free')
    """)
    original = set(clinic.execute("SELECT * FROM slots"))
    bookings = clinic.execute("SELECT * FROM bookings ORDER BY id").fetchall()

    top_up_slots(clinic)
    filled = set(clinic.execute("SELECT * FROM slots"))
    assert original < filled
    assert len(filled) == 105
    top_up_slots(clinic)
    assert set(clinic.execute("SELECT * FROM slots")) == filled
    assert clinic.execute("SELECT * FROM bookings ORDER BY id").fetchall() == bookings


def test_top_up_past_calendar(clinic: Connection) -> None:
    """Keep historical rows intact and add a full schedule of free slots."""
    clinic.execute("UPDATE slots SET start_time = start_time - interval '14 days'")
    past = set(clinic.execute("SELECT * FROM slots"))
    bookings = clinic.execute("SELECT * FROM bookings ORDER BY id").fetchall()

    top_up_slots(clinic)

    slots = set(clinic.execute("SELECT * FROM slots"))
    assert past <= slots
    assert clinic.execute("SELECT * FROM bookings ORDER BY id").fetchall() == bookings
    expected = {
        (doctor_id, start, "free")
        for doctor_id, in clinic.execute("SELECT id FROM doctors")
        for start in slot_times(clock.clinic_now().date())
    }
    assert {(doctor, start, status) for _, doctor, start, status in slots - past} == expected
