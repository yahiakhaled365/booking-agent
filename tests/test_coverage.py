from datetime import timedelta

import pytest
from psycopg import Connection

from app import clock
from app.coverage import BookingValidation, get_rule, has_valid_referral, resolve_rule, validate_booking
from app.seed import initialize


def slot_id(db: Connection, specialty: str) -> int:
    """Find a slot by its doctor's specialty regardless of availability."""
    return db.execute(
        "SELECT min(s.id) FROM slots s JOIN doctors d ON d.id = s.doctor_id "
        "WHERE d.specialty = %s", (specialty,),
    ).fetchone()[0]


@pytest.mark.parametrize("specialty", ["general practice", "dermatology", "cardiology"])
def test_specialty_key(clinic: Connection, specialty: str) -> None:
    """Normalize only case and surrounding whitespace, never the plan."""
    variant = f"\t{specialty.title()}  "
    rule = get_rule(clinic, "Demo Plan A", specialty)
    assert rule is not None and get_rule(clinic, "Demo Plan A", variant) == rule
    assert resolve_rule(clinic, "demo plan a", variant) is None
    assert resolve_rule(clinic, "Demo Plan A", specialty + "s") is None


def test_matrix(clinic: Connection) -> None:
    """Check every rule in general practice, dermatology and cardiology order."""
    expected = {
        "Demo Plan A": [(True, 1000, False), (True, 2500, True), (True, 3500, True)],
        "Demo Plan B": [(True, 1500, False), (False, 10000, False), (True, 4500, False)],
        "Self-pay": [(False, 6000, False), (False, 10000, False), (False, 15000, False)],
    }
    assert clinic.execute("SELECT count(*) FROM coverage_rules").fetchone() == (9,)
    for plan, rules in expected.items():
        for specialty, rule in zip(("general practice", "dermatology", "cardiology"), rules):
            assert get_rule(clinic, plan, specialty) == rule


@pytest.mark.parametrize("plan", ["Unknown", "", "   "])
def test_unknown_plan(clinic: Connection, plan: str) -> None:
    """Reject unknown or blank insurance even when a cash price exists."""
    clinic.execute("UPDATE patients SET insurance = %s WHERE id = 1", (plan,))
    result = validate_booking(clinic, 1, slot_id(clinic, "dermatology"))
    assert result == BookingValidation(False, "COVERAGE_UNKNOWN", None, None)


@pytest.mark.parametrize("plan", ["Demo Plan B", "Self-pay"])
def test_missing_rule(clinic: Connection, plan: str) -> None:
    """Require both the explicit exclusion and its self-pay price."""
    clinic.execute(
        "DELETE FROM coverage_rules WHERE plan = %s AND specialty = 'dermatology'", (plan,)
    )
    result = validate_booking(clinic, 2, slot_id(clinic, "dermatology"))
    assert result == BookingValidation(False, "COVERAGE_UNKNOWN", None, None)


def test_prices(clinic: Connection) -> None:
    """Use the patient's current plan and authoritative cash price in this transaction."""
    general = slot_id(clinic, "general practice")
    skin = slot_id(clinic, "dermatology")
    assert validate_booking(clinic, 1, general) == (True, None, 1000, False)
    assert validate_booking(clinic, 2, skin) == (True, None, 10000, False)
    clinic.execute("UPDATE coverage_rules SET patient_cost_cents = 12345 WHERE plan = 'Self-pay'")
    assert validate_booking(clinic, 2, skin) == (True, None, 12345, False)
    clinic.execute("UPDATE patients SET insurance = 'Self-pay' WHERE id = 1")
    assert validate_booking(clinic, 1, general) == (True, None, 12345, False)
    assert validate_booking(clinic, -1, general) == (False, "NOT_FOUND", None, None)
    assert validate_booking(clinic, 1, -1) == (False, "NOT_FOUND", None, None)


def test_referral_scope(clinic: Connection) -> None:
    """Reject another patient's referral, the wrong specialty and expired history."""
    skin = slot_id(clinic, "dermatology")
    heart = slot_id(clinic, "cardiology")
    assert validate_booking(clinic, 17, skin) == (False, "REFERRAL_REQUIRED", 2500, True)
    assert validate_booking(clinic, 1, heart) == (False, "REFERRAL_REQUIRED", 3500, True)
    assert validate_booking(clinic, 13, skin) == (False, "REFERRAL_REQUIRED", 2500, True)
    assert validate_booking(clinic, 7, heart) == (True, None, 3500, True)


@pytest.mark.parametrize("status,start,end,valid", [
    ("valid", 0, 1, True),
    ("valid", 1, 2, False),
    ("valid", -1, 0, False),
    ("expired", -1, 1, False),
])
def test_repeat_referral(
    clinic: Connection, status: str, start: int, end: int, valid: bool
) -> None:
    """A second referral must be valid, issued and strictly before expiration."""
    now = clock.clinic_now()
    clinic.execute(
        "INSERT INTO referrals (patient_id, specialty, status, issued_at, expires_at) "
        "VALUES (13, 'dermatology', %s, %s, %s)",
        (status, now + timedelta(days=start), now + timedelta(days=end)),
    )
    assert has_valid_referral(clinic, 13, "dermatology") is valid


def test_read_only(clinic: Connection) -> None:
    """Repeated validation leaves bookings, slots and referrals intact."""
    bookings = clinic.execute("SELECT * FROM bookings ORDER BY id").fetchall()
    slots = clinic.execute("SELECT * FROM slots ORDER BY id").fetchall()
    referrals = clinic.execute("SELECT * FROM referrals ORDER BY id").fetchall()
    skin = slot_id(clinic, "dermatology")
    for _ in range(2):
        assert validate_booking(clinic, 1, skin) == (True, None, 2500, True)
    assert clinic.execute("SELECT * FROM bookings ORDER BY id").fetchall() == bookings
    assert clinic.execute("SELECT * FROM slots ORDER BY id").fetchall() == slots
    assert clinic.execute("SELECT * FROM referrals ORDER BY id").fetchall() == referrals


def test_upgrade(clinic: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Upgrade a populated test schema and restart after all referrals have expired."""
    patients = clinic.execute("SELECT * FROM patients ORDER BY id").fetchall()
    bookings = clinic.execute("SELECT * FROM bookings ORDER BY id").fetchall()
    clinic.execute("DROP TABLE referrals, coverage_rules")
    initialize(clinic)
    assert clinic.execute("SELECT count(*) FROM coverage_rules").fetchone() == (9,)
    rows = clinic.execute("SELECT * FROM referrals ORDER BY patient_id").fetchall()
    assert [row[1:4] for row in rows] == [
        (1, "dermatology", "valid"), (3, "dermatology", "valid"),
        (5, "dermatology", "valid"), (7, "cardiology", "valid"),
        (9, "cardiology", "valid"), (11, "cardiology", "valid"),
        (13, "dermatology", "expired"), (15, "cardiology", "expired"),
    ]
    later = clock.clinic_now() + timedelta(days=31)
    monkeypatch.setattr(clock, "clinic_now", lambda: later)
    initialize(clinic)
    initialize(clinic)
    assert clinic.execute("SELECT count(*) FROM coverage_rules").fetchone() == (9,)
    assert not has_valid_referral(clinic, 1, "dermatology")
    assert not has_valid_referral(clinic, 13, "dermatology")
    assert clinic.execute("SELECT * FROM referrals ORDER BY patient_id").fetchall() == rows
    assert clinic.execute("SELECT * FROM patients ORDER BY id").fetchall() == patients
    assert clinic.execute("SELECT * FROM bookings ORDER BY id").fetchall() == bookings


def test_cash_rule(clinic: Connection) -> None:
    """A missing cash price invalidates an exclusion without affecting a covered plan."""
    clinic.execute("DELETE FROM coverage_rules WHERE plan='Self-pay'")
    assert resolve_rule(clinic, "Demo Plan B", "dermatology") is None
    assert resolve_rule(clinic, "Demo Plan A", "dermatology") == (True, 2500, True)
