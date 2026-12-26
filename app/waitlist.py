from datetime import date, datetime, timedelta
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row

from app import clock, coverage, seed
from app.db import queue


def lock_queues(db: Connection, *slot_ids: int) -> None:
    """Lock doctors in ID order after locking all appointment slots involved."""
    db.execute(
        "SELECT id FROM doctors WHERE id IN "
        "(SELECT doctor_id FROM slots WHERE id = ANY(%s)) ORDER BY id FOR NO KEY UPDATE",
        (list(slot_ids),),
    ).fetchall()


def schedule_error(db: Connection, doctor: int, day: date, now: datetime) -> str | None:
    """Accept a complete generated day only when all remaining starts are booked."""
    today = now.date()
    if day < today:
        return "Choose today or a future clinic day."
    # Generation starts tomorrow. Today's slots can exist from an earlier startup.
    anchor = today - timedelta(days=1) if day == today else today
    expected = {start for start in seed.slot_times(anchor) if start.date() == day}
    if not expected:
        return "Choose a working day within the clinic calendar."
    rows = db.execute(
        "SELECT start_time, status FROM slots WHERE doctor_id=%s AND start_time::date=%s",
        (doctor, day),
    )
    slots = dict(rows)
    if not expected.issubset(slots):
        return "The schedule is missing or incomplete for that day."
    remaining = [status for start, status in slots.items() if start > now]
    if not remaining:
        return "No appointment times remain on that day."
    if "free" in remaining:
        return "Appointments are available. Check availability and book a slot instead."
    return None


def log(db: Connection, patient: int, entry: int, event: str,
        slot: int | None, session: str = "waitlist") -> None:
    """Attribute automatic events to the recipient without sharing another session."""
    from app.actions import audit

    detail = {"entry_id": entry, "slot_id": slot}
    audit(db, session, patient, "waitlist_" + event, detail)


def join(db: Connection, doctor: int, day: date, patient: int, session: str,
         now: datetime) -> int | None:
    """Insert one active membership while holding the doctor's queue lock."""
    row = db.execute(
        "INSERT INTO waitlist (patient_id, doctor_id, date, status, created_at, updated_at) "
        "VALUES (%s,%s,%s,'waiting',%s,%s) ON CONFLICT DO NOTHING RETURNING id",
        (patient, doctor, day, now, now),
    ).fetchone()
    if row is None:
        return None
    log(db, patient, row[0], "joined", None, session)
    return row[0]


def active_entries(db: Connection, patient: int) -> list[dict[str, Any]]:
    """Show only the owner's current queue and actionable future offers."""
    now = clock.clinic_now()
    with db.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT w.id AS entry_id, d.name AS doctor_name, w.date::text AS date,
                   CASE WHEN s.id IS NULL THEN 'waiting' ELSE 'offered' END AS status,
                   s.id AS offered_slot_id, to_char(s.start_time,'YYYY-MM-DD HH24:MI') AS start_time
            FROM waitlist w JOIN doctors d ON d.id=w.doctor_id
            LEFT JOIN slots s ON s.id=w.offered_slot_id AND s.doctor_id=w.doctor_id
                AND s.start_time::date=w.date AND s.status='free' AND s.start_time>%s
            WHERE w.patient_id=%s AND w.date >= %s AND w.status IN ('waiting','offered')
            ORDER BY w.date, w.id
            """, (now, patient, now.date()),
        ).fetchall()


def leave(db: Connection, patient: int, entry: int, session: str) -> bool:
    """Lock the queue first, then recheck ownership and pass on a still-live offer."""
    db.execute(
        "SELECT id FROM doctors WHERE id=(SELECT doctor_id FROM waitlist "
        "WHERE id=%s AND patient_id=%s) FOR NO KEY UPDATE", (entry, patient),
    ).fetchone()
    row = db.execute(
        "SELECT offered_slot_id FROM waitlist WHERE id=%s AND patient_id=%s "
        "AND status IN ('waiting','offered') FOR UPDATE", (entry, patient),
    ).fetchone()
    if not row:
        return False
    db.execute(
        "UPDATE waitlist SET status='removed', offered_slot_id=NULL, updated_at=%s WHERE id=%s",
        (clock.clinic_now(), entry),
    )
    log(db, patient, entry, "removed", row[0], session)
    if row[0] is not None:
        with queue(db):
            offer(db, row[0])
    return True


def clear_stale(db: Connection, doctor: int, day: date, now: datetime) -> None:
    """Restore expired or displaced entries without changing their queue age."""
    stale = db.execute(
        "SELECT w.id,w.patient_id,w.offered_slot_id FROM waitlist w JOIN slots s "
        "ON s.id=w.offered_slot_id WHERE w.doctor_id=%s AND w.date=%s "
        "AND w.status='offered' AND (s.status!='free' OR s.start_time<=%s "
        "OR s.doctor_id!=w.doctor_id OR s.start_time::date!=w.date)", (doctor, day, now),
    )
    for entry, patient, slot in stale:
        db.execute(
            "UPDATE waitlist SET status='waiting', offered_slot_id=NULL, updated_at=%s WHERE id=%s",
            (now, entry),
        )
        log(db, patient, entry, "displaced", slot)


def offer(db: Connection, slot: int) -> None:
    """Offer a free slot in queue order under the existing doctor lock."""
    now = clock.clinic_now()
    row = db.execute(
        "SELECT doctor_id,start_time::date FROM slots WHERE id=%s AND status='free' "
        "AND start_time>%s", (slot, now),
    ).fetchone()
    if not row:
        return
    doctor, day = row
    clear_stale(db, doctor, day, now)
    waiting = db.execute(
        "SELECT id,patient_id FROM waitlist WHERE doctor_id=%s AND date=%s "
        "AND status='waiting' ORDER BY created_at,id", (doctor, day),
    )
    for entry, patient in waiting:
        check = coverage.validate_booking(db, patient, slot)
        if not check.ok:
            if check.error_code in ("REFERRAL_REQUIRED", "COVERAGE_UNKNOWN"):
                continue
            raise RuntimeError("Unable to validate waitlist eligibility.")
        db.execute(
            "UPDATE waitlist SET status='offered',offered_slot_id=%s,updated_at=%s WHERE id=%s",
            (slot, now, entry),
        )
        log(db, patient, entry, "offered", slot)
        return


def fulfill(db: Connection, patient: int, slot: int) -> None:
    """Fulfill any matching membership and restore displaced offers under the queue lock."""
    doctor, day = db.execute(
        "SELECT doctor_id,start_time::date FROM slots WHERE id=%s", (slot,),
    ).fetchone()
    row = db.execute(
        "SELECT id,offered_slot_id FROM waitlist WHERE patient_id=%s AND doctor_id=%s "
        "AND date=%s AND status IN ('waiting','offered')", (patient, doctor, day),
    ).fetchone()
    now = clock.clinic_now()
    if row:
        entry, previous = row
        db.execute(
            "UPDATE waitlist SET status='fulfilled',offered_slot_id=NULL,updated_at=%s WHERE id=%s",
            (now, entry),
        )
        log(db, patient, entry, "fulfilled", slot)
    clear_stale(db, doctor, day, now)
    if row and previous is not None and previous != slot:
        offer(db, previous)
