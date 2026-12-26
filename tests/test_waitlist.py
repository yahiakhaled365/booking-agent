import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from threading import Barrier
from time import monotonic, sleep
from typing import Any
from unittest.mock import Mock

import pytest
from psycopg import Connection, errors

from app import actions, agent, clock, coverage, llm, seed, tools, waitlist
from app.db import connect, queue, scope

DAY = date(2026, 12, 21)
Result = dict[str, Any]


def fill(db: Connection, doctor: str, day: date = DAY) -> list[tuple[int, int]]:
    """Fill a test doctor's generated day and return booking and slot IDs in time order."""
    rows = db.execute(
        "SELECT s.id FROM slots s JOIN doctors d ON d.id=s.doctor_id "
        "WHERE d.name=%s AND s.start_time::date=%s ORDER BY s.start_time", (doctor, day),
    )
    visits = []
    for slot, in rows:
        db.execute("UPDATE slots SET status='booked' WHERE id=%s", (slot,))
        booking, = db.execute(
            "INSERT INTO bookings (patient_id,slot_id,status) VALUES (20,%s,'confirmed') RETURNING id",
            (slot,),
        ).fetchone()
        visits.append((booking, slot))
    db.commit()
    return visits


@pytest.fixture
def full(clinic: Connection) -> list[tuple[int, int]]:
    """Create two dermatologists using the real calendar and fill the first doctor's day."""
    clinic.execute("INSERT INTO doctors (name,specialty) VALUES ('First','dermatology'),"
                   "('Second','dermatology')")
    seed.top_up_slots(clinic)
    return fill(clinic, "First")


def join(patient: int, doctor: str = "First", day: date = DAY) -> Result:
    """Join through the public dispatcher."""
    return tools.run_tool("join_waitlist", {"doctor_name": doctor, "date": day.isoformat()}, patient)


def listing(patient: int) -> list[Result]:
    """Read one patient's queue through the dispatcher."""
    return tools.run_tool("get_my_waitlist", {}, patient)["data"]


def leave(patient: int, entry: int) -> Result:
    """Remove a membership through the dispatcher."""
    return tools.run_tool("leave_waitlist", {"entry_id": entry}, patient)


def approve(name: str, patient: int, **args: int) -> Result:
    """Use the application's real proposal checks and a separately committed approval."""
    action = agent.prepare_action(name, args, patient)["pending_action"]
    with connect() as db:
        scope(db, patient)
        action_id = actions.propose(db, "appointment", action)
    return actions.decide(action_id, patient, True)


def cancel(visit: tuple[int, int]) -> Result:
    """Approve a real cancellation belonging to the test owner."""
    return approve("cancel_booking", 20, booking_id=visit[0])


def events(db: Connection) -> list[tuple[int, str]]:
    """List only queue transitions and their affected patients."""
    return db.execute(
        "SELECT patient_id,event FROM audit_log WHERE event LIKE 'waitlist_%' ORDER BY id"
    ).fetchall()


def test_membership(clinic: Connection, full: list[tuple[int, int]]) -> None:
    """Keep reversible membership private, audited and independent of approval."""
    first = join(1)["data"]["entry_id"]
    assert listing(1)[0]["status"] == "waiting" and listing(2) == []
    assert leave(2, first)["error"]["code"] == "NOT_FOUND"
    assert join(1)["error"]["code"] == "INVALID_INPUT"
    assert leave(1, first)["ok"] and listing(1) == []
    assert leave(1, first)["error"]["code"] == "NOT_FOUND"
    assert join(1)["data"]["entry_id"] != first
    assert events(clinic) == [(1, "waitlist_joined"), (1, "waitlist_removed"), (1, "waitlist_joined")]
    assert clinic.execute("SELECT count(*) FROM pending_actions").fetchone() == (0,)
    with pytest.raises(errors.UniqueViolation), clinic.transaction():
        clinic.execute("INSERT INTO waitlist (patient_id,doctor_id,date,status,created_at,updated_at) "
                       "SELECT patient_id,doctor_id,date,'waiting',created_at,updated_at "
                       "FROM waitlist WHERE status='waiting'")


@pytest.mark.parametrize("tool,args", [
    ("join_waitlist", {"doctor_name": "First", "date": DAY.isoformat()}),
    ("leave_waitlist", {"entry_id": 1}), ("get_my_waitlist", {}),
])
def test_injection(full: list[tuple[int, int]], tool: str, args: Result) -> None:
    """Forbid identity overrides even for a patient who knows another entry ID."""
    assert join(1)["ok"]
    assert tools.run_tool(tool, {**args, "patient_id": 1}, 2)["error"]["code"] == "INVALID_INPUT"
    assert listing(2) == [] and len(listing(1)) == 1


@pytest.mark.parametrize("day", ["2026-02-30", "2026-12-17", "2026-12-25", "2026-12-26",
                                 "2026-12-28", "bad"])
def test_invalid_days(full: list[tuple[int, int]], day: str) -> None:
    """Reject malformed, past, closed and out-of-horizon dates."""
    result = tools.run_tool("join_waitlist", {"doctor_name": "First", "date": day}, 1)
    assert result["error"]["code"] == "INVALID_INPUT" and listing(1) == []


def test_schedule(clinic: Connection, full: list[tuple[int, int]]) -> None:
    """Distinguish available, missing and partial schedules from full generated days."""
    assert join(1, "Missing")["error"]["code"] == "NOT_FOUND"
    assert "book" in join(1, "Second")["error"]["message"]
    assert "incomplete" in join(1, day=clock.clinic_now().date())["error"]["message"]
    clinic.execute("UPDATE slots SET start_time=start_time+interval '5 minutes' WHERE id=%s",
                   (full[0][1],))
    clinic.commit()
    assert "incomplete" in join(1)["error"]["message"]
    last = seed.slot_times(clock.clinic_now().date())[-1].date()
    fill(clinic, "First", last)
    assert join(1, day=last)["ok"]


def test_today(full: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch) -> None:
    """Today's complete calendar permits a join only while future starts remain."""
    monkeypatch.setattr(clock, "clinic_now", lambda: datetime(2026, 12, 21, 12))
    assert join(1)["ok"]
    monkeypatch.setattr(clock, "clinic_now", lambda: datetime(2026, 12, 21, 18))
    assert "remain" in join(2)["error"]["message"]
    monkeypatch.setattr(clock, "clinic_now", lambda: datetime(2026, 12, 22, 9))
    assert listing(1) == []


@pytest.mark.parametrize("eligible", [True, False])
def test_eligibility(clinic: Connection, full: list[tuple[int, int]], eligible: bool) -> None:
    """Skip missing, expired and unknown coverage without dropping membership."""
    clinic.execute("UPDATE patients SET insurance='Unknown' WHERE id=4")
    clinic.commit()
    for patient in (17, 13, 4):
        assert join(patient)["ok"]
    if eligible:
        assert join(3)["ok"] and join(1)["ok"]
    result = cancel(full[0])
    assert result["data"] == {"booking_id": full[0][0], "status": "cancelled"}
    for patient in (17, 13, 4):
        assert listing(patient)[0]["status"] == "waiting"
    if eligible:
        assert listing(3)[0]["offered_slot_id"] == full[0][1]
        assert listing(1)[0]["status"] == "waiting"
        assert events(clinic)[-1] == (3, "waitlist_offered")
    else:
        assert clinic.execute("SELECT count(*) FROM waitlist WHERE status='offered'").fetchone() == (0,)


def test_pass_offer(clinic: Connection, full: list[tuple[int, int]]) -> None:
    """Reassign an abandoned free slot without reserving it or bypassing approval."""
    entry = join(1)["data"]["entry_id"]
    assert join(3)["ok"] and cancel(full[0])["ok"]
    assert leave(1, entry)["ok"]
    assert listing(3)[0]["offered_slot_id"] == full[0][1]
    assert events(clinic)[-2:] == [(1, "waitlist_removed"), (3, "waitlist_offered")]
    args = {"slot_id": full[0][1]}
    assert tools.run_tool("book_slot", args, 3)["error"]["code"] == "APPROVAL_REQUIRED"
    assert clinic.execute("SELECT status FROM slots WHERE id=%s", (full[0][1],)).fetchone() == ("free",)
    assert approve("book_slot", 3, **args)["ok"]
    assert listing(3) == [] and events(clinic)[-1] == (3, "waitlist_fulfilled")
    assert join(3)["ok"]


def test_displacement(clinic: Connection, full: list[tuple[int, int]]) -> None:
    """Restore the original queue age when a different patient takes an offer."""
    assert join(1)["ok"] and join(3)["ok"]
    created = clinic.execute("SELECT created_at FROM waitlist WHERE patient_id=1").fetchone()
    assert cancel(full[0])["ok"] and approve("book_slot", 2, slot_id=full[0][1])["ok"]
    assert listing(1)[0]["offered_slot_id"] is None
    assert events(clinic)[-1] == (1, "waitlist_displaced")
    assert clinic.execute("SELECT created_at FROM waitlist WHERE patient_id=1").fetchone() == created
    assert cancel(full[1])["ok"]
    assert listing(1)[0]["offered_slot_id"] == full[1][1]


def test_different_slot(clinic: Connection, full: list[tuple[int, int]]) -> None:
    """A different booking for the same day fulfills one entry and displaces the other."""
    assert join(1)["ok"] and join(3)["ok"] and join(5)["ok"]
    assert cancel(full[0])["ok"] and cancel(full[1])["ok"]
    assert approve("book_slot", 1, slot_id=full[1][1])["ok"]
    assert listing(1) == [] and listing(3)[0]["offered_slot_id"] == full[0][1]
    assert listing(5)[0]["status"] == "waiting"
    assert (1, "waitlist_fulfilled") in events(clinic)
    assert (3, "waitlist_displaced") in events(clinic)


@pytest.mark.parametrize("leave_first", [True, False])
def test_stale_offer(full: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch,
                     leave_first: bool) -> None:
    """A past offer is never actionable and cannot block a later offer."""
    entry = join(1)["data"]["entry_id"]
    assert join(3)["ok"] and cancel(full[0])["ok"]
    monkeypatch.setattr(clock, "clinic_now", lambda: datetime(2026, 12, 21, 9))
    assert listing(1)[0]["offered_slot_id"] is None and listing(1)[0]["start_time"] is None
    if leave_first:
        assert leave(1, entry)["ok"]
        assert listing(3)[0]["status"] == "waiting"
    assert cancel(full[1])["ok"]
    assert listing(3 if leave_first else 1)[0]["offered_slot_id"] == full[1][1]


def test_concurrent_join(full: list[tuple[int, int]]) -> None:
    """A simultaneous duplicate must create one membership and one success."""
    start = Barrier(2)

    def compete(patient: int) -> Result:
        """Begin both joins together."""
        start.wait(timeout=5)
        return join(patient)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(compete, [1, 1]))
    assert sum(r["ok"] for r in results) == 1
    assert len(listing(1)) == 1


def wait_for_block(holder: Connection) -> None:
    """Wait for a real PostgreSQL lock dependency before releasing the leading transaction."""
    deadline = monotonic() + 3
    while monotonic() < deadline:
        if holder.execute(
            "SELECT 1 FROM pg_locks WHERE NOT granted AND pg_backend_pid()=ANY(pg_blocking_pids(pid))"
        ).fetchone():
            return
        sleep(0.01)
    pytest.fail("The competing transaction never waited on the queue lock.")


@pytest.mark.parametrize("join_first", [False, True])
def test_join_during_release(clinic: Connection, full: list[tuple[int, int]], join_first: bool) -> None:
    """Force both serialization orders and verify the follower rereads committed state."""
    with ThreadPoolExecutor(1) as pool:
        if join_first:
            args = tools.ops.JoinWaitlist(doctor_name="First", date=DAY.isoformat())
            assert tools.ops.join_waitlist(clinic, args, 1, "joining")["ok"]
            follower = pool.submit(cancel, full[0])
        else:
            assert tools.ops.release_booking(clinic, *full[0])["ok"]
            follower = pool.submit(join, 1)
        try:
            wait_for_block(clinic)
        finally:
            clinic.commit()
        result = follower.result(timeout=5)
    if join_first:
        assert result["ok"] and listing(1)[0]["offered_slot_id"] == full[0][1]
    else:
        assert "available" in result["error"]["message"] and listing(1) == []


def test_concurrent_releases(clinic: Connection, full: list[tuple[int, int]]) -> None:
    """A pair of releases must produce two distinct offers in queue order."""
    assert join(1)["ok"] and join(3)["ok"] and join(5)["ok"]
    start = Barrier(2)

    def release(visit: tuple[int, int]) -> Result:
        """Compete for the same doctor's queue."""
        start.wait(timeout=5)
        return cancel(visit)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(release, full[:2]))
    assert all(r["ok"] for r in results)
    assert {listing(i)[0]["offered_slot_id"] for i in (1, 3)} == {full[0][1], full[1][1]}
    assert listing(5)[0]["status"] == "waiting"
    assert events(clinic)[-2:] == [(1, "waitlist_offered"), (3, "waitlist_offered")]


@pytest.mark.parametrize("failure", ["none", "structured", "exception"])
def test_cross_doctor(clinic: Connection, full: list[tuple[int, int]],
                      monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """Move between queues and force failures after both have changed."""
    second = fill(clinic, "Second")
    assert join(1)["ok"] and join(3, "Second")["ok"] and join(20, "Second")["ok"]
    assert cancel(second[0])["ok"]
    before = events(clinic)
    release = tools.ops.release_booking

    def finish(db: Connection, booking_id: int, slot_id: int) -> Result:
        """Exercise the real offer, displacement and fulfillment before failure."""
        result = release(db, booking_id, slot_id)
        with queue(db):
            seen = events(db)
        assert (1, "waitlist_offered") in seen and (20, "waitlist_fulfilled") in seen
        if failure == "exception":
            db.execute("SELECT 1/0")
        if failure == "structured":
            return tools.ops.error("INVALID_INPUT", "Forced failure.")
        return result

    monkeypatch.setattr(tools.ops, "release_booking", finish)
    result = approve("reschedule_booking", 20, booking_id=full[0][0], new_slot_id=second[0][1])
    if failure == "none":
        assert result["ok"] and "waitlist" not in json.dumps(result)
        assert listing(1)[0]["offered_slot_id"] == full[0][1]
        assert listing(20) == [] and listing(3)[0]["status"] == "waiting"
    else:
        assert result["error"]["code"] == ("INVALID_INPUT" if failure == "structured" else "DB_UNAVAILABLE")
        assert_rolled_back(clinic, full[0], second[0], before)


def assert_rolled_back(db: Connection, old: tuple[int, int], new: tuple[int, int],
                       before: list[tuple[int, str]]) -> None:
    """Confirm that the outer decision survived without any leaked queue or visit changes."""
    assert events(db) == before and listing(1)[0]["status"] == "waiting"
    assert listing(20)[0]["status"] == "waiting" and listing(3)[0]["offered_slot_id"] == new[1]
    assert db.execute("SELECT status FROM bookings WHERE id=%s", (old[0],)).fetchone() == ("confirmed",)
    assert dict(db.execute("SELECT id,status FROM slots WHERE id IN (%s,%s)", (old[1], new[1]))) == {
        old[1]: "booked", new[1]: "free"}
    assert db.execute("SELECT status,execution_succeeded FROM pending_actions ORDER BY id DESC LIMIT 1"
                      ).fetchone() == ("approved", False)


def test_opposite_moves(clinic: Connection, full: list[tuple[int, int]]) -> None:
    """Opposite moves between the same doctors lock their queues in the same order."""
    second = fill(clinic, "Second")
    assert join(1)["ok"] and join(1, "Second")["ok"]
    assert cancel(full[0])["ok"] and cancel(second[0])["ok"]
    start = Barrier(2)

    def move(pair: tuple[int, int]) -> Result:
        """Race moves with disjoint slot pairs and shared doctors."""
        start.wait(timeout=5)
        return approve("reschedule_booking", 20, booking_id=pair[0], new_slot_id=pair[1])

    pairs = [(full[1][0], second[0][1]), (second[1][0], full[0][1])]
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(move, pairs))
    assert all(r["ok"] for r in results)
    assert len(listing(1)) == 2
    assert all(row["offered_slot_id"] in (None, full[1][1], second[1][1]) for row in listing(1))


def test_validation_failure(clinic: Connection, full: list[tuple[int, int]],
                            monkeypatch: pytest.MonkeyPatch) -> None:
    """A technical error must abort the release instead of skipping the first patient."""
    assert join(1)["ok"] and join(3)["ok"]
    failure = Mock(side_effect=RuntimeError("Validation unavailable"))
    monkeypatch.setattr(coverage, "validate_booking", failure)
    assert cancel(full[0])["error"]["code"] == "DB_UNAVAILABLE"
    failure.assert_called_once()
    assert listing(1)[0]["status"] == listing(3)[0]["status"] == "waiting"
    assert clinic.execute("SELECT status FROM slots WHERE id=%s", (full[0][1],)).fetchone() == ("booked",)
    assert clinic.execute("SELECT status FROM bookings WHERE id=%s", (full[0][0],)).fetchone() == ("confirmed",)


def test_agent(full: list[tuple[int, int]], monkeypatch: pytest.MonkeyPatch) -> None:
    """Route explicit requests and a read through the agent without booking an offer."""
    def call(name: str, **args: Any) -> Result:
        """Build a single mocked model response."""
        fn = {"name": name, "arguments": json.dumps(args)}
        calls = [{"type": "function", "id": name, "function": fn}] if name else []
        return {"reply": "" if name else "Done", "usage": {}, "latency_ms": 1, "tool_calls": calls}

    fake = Mock(side_effect=[
        call("join_waitlist", doctor_name="First", date=DAY.isoformat()), call(""),
        call("get_my_waitlist"), call(""), call("leave_waitlist", entry_id=1), call(""),
    ])
    monkeypatch.setattr(llm, "complete", fake)
    for message in ("Join the waitlist for First on December 21", "Show my offers", "Leave entry 1"):
        result = agent.run_agent(1, "test", message, "fake")
        assert result["pending_action"] is None
        assert result["trace"][0]["summary"][0]["outcome"] == "success"
    assert listing(1) == [] and fake.call_count == 6


def test_same_day_move(clinic: Connection, full: list[tuple[int, int]]) -> None:
    """Fulfill the mover before offering the old appointment to the next patient."""
    assert join(20)["ok"] and join(1)["ok"] and cancel(full[0])["ok"]
    assert listing(20)[0]["offered_slot_id"] == full[0][1]
    result = approve("reschedule_booking", 20, booking_id=full[1][0], new_slot_id=full[0][1])
    assert result["ok"] and listing(20) == []
    assert listing(1)[0]["offered_slot_id"] == full[1][1]
    assert events(clinic)[2:] == [
        (20, "waitlist_offered"), (20, "waitlist_fulfilled"), (1, "waitlist_offered")]


def test_unavailable_offer(clinic: Connection, full: list[tuple[int, int]]) -> None:
    """Never display or pass on an offer whose slot has become unavailable."""
    entry = join(1)["data"]["entry_id"]
    assert join(3)["ok"] and cancel(full[0])["ok"]
    clinic.execute("UPDATE slots SET status='booked' WHERE id=%s", (full[0][1],))
    clinic.commit()
    assert listing(1)[0]["offered_slot_id"] is None
    assert leave(1, entry)["ok"]
    assert listing(3)[0]["status"] == "waiting"


def test_calendar_changes(clinic: Connection, full: list[tuple[int, int]],
                          monkeypatch: pytest.MonkeyPatch) -> None:
    """A shortened clinic day uses generated starts instead of a fixed slot count."""
    starts = seed.slot_times(clock.clinic_now().date())[:2]
    monkeypatch.setattr(seed, "slot_times", lambda today: starts)
    clinic.execute("UPDATE slots SET status='booked' WHERE doctor_id="
                   "(SELECT id FROM doctors WHERE name='Second') AND start_time=ANY(%s)", (starts,))
    clinic.execute("DELETE FROM slots WHERE doctor_id=(SELECT id FROM doctors WHERE name='Second') "
                   "AND start_time::date=%s AND status='free'", (DAY,))
    clinic.commit()
    assert join(1, "Second")["ok"]


def test_reinitialize(clinic: Connection, full: list[tuple[int, int]]) -> None:
    """Preserve active offers across repeated initialization."""
    assert join(1)["ok"] and cancel(full[0])["ok"]
    original = clinic.execute("SELECT * FROM waitlist").fetchall()
    seed.initialize(clinic)
    seed.initialize(clinic)
    assert clinic.execute("SELECT * FROM waitlist").fetchall() == original
