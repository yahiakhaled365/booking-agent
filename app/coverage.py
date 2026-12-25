from typing import NamedTuple

from psycopg import Connection

from app import clock, telemetry


class CoverageRule(NamedTuple):
    covered: bool
    patient_cost_cents: int
    referral_required: bool


class BookingValidation(NamedTuple):
    ok: bool
    error_code: str | None
    estimated_cost_cents: int | None
    referral_required: bool | None


def get_rule(db: Connection, plan: str, specialty: str) -> CoverageRule | None:
    """Match the exact plan and the clinic's lowercase specialty key."""
    if not plan.strip():
        return None
    row = db.execute(
        "SELECT covered, patient_cost_cents, referral_required FROM coverage_rules "
        "WHERE plan = %s AND specialty = %s",
        (plan, specialty.strip().lower()),
    ).fetchone()
    return CoverageRule(*row) if row else None


def resolve_rule(db: Connection, plan: str, specialty: str) -> CoverageRule | None:
    """Price an explicit exclusion from the cash schedule, preserving unknowns."""
    rule = get_rule(db, plan, specialty)
    if rule is None or rule.covered or plan == "Self-pay":
        return rule
    cash = get_rule(db, "Self-pay", specialty)
    return CoverageRule(False, cash.patient_cost_cents, False) if cash else None


def valid_referrals(db: Connection, patient_id: int) -> list[str]:
    """List distinct specialties authorized at one instant on the clinic clock."""
    now = clock.clinic_now()
    rows = db.execute(
        """
        SELECT DISTINCT specialty FROM referrals
        WHERE patient_id = %s AND status = 'valid'
          AND issued_at <= %s AND expires_at > %s
        ORDER BY specialty
        """,
        (patient_id, now, now),
    )
    return [specialty for specialty, in rows]


def has_valid_referral(db: Connection, patient_id: int, specialty: str) -> bool:
    """Check the requested specialty against the same list used by the profile."""
    return specialty in valid_referrals(db, patient_id)


@telemetry.observe("validation")
def validate_booking(db: Connection, patient_id: int, slot_id: int) -> BookingValidation:
    """Check eligibility for a trusted patient ID within the caller's transaction."""
    row = db.execute(
        """
        SELECT p.insurance, d.specialty
        FROM slots s JOIN doctors d ON d.id = s.doctor_id
        CROSS JOIN patients p
        WHERE p.id = %s AND s.id = %s
        """,
        (patient_id, slot_id),
    ).fetchone()
    if row is None:
        return BookingValidation(False, "NOT_FOUND", None, None)

    plan, specialty = row
    rule = resolve_rule(db, plan, specialty)
    if rule is None:
        return BookingValidation(False, "COVERAGE_UNKNOWN", None, None)
    if rule.referral_required and not has_valid_referral(db, patient_id, specialty):
        return BookingValidation(False, "REFERRAL_REQUIRED", rule.patient_cost_cents, True)
    return BookingValidation(True, None, rule.patient_cost_cents, rule.referral_required)
