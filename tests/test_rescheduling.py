import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from typing import Any
from unittest.mock import Mock

import pytest
from psycopg import Connection, errors

from app import actions, agent, clock, llm, tools
from app.actions import decide
from app.seed import initialize


@pytest.fixture
def visits(clinic: Connection, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Give two patients confirmed dermatology visits and add a second dermatologist."""
    monkeypatch.setattr(agent, "history", {})
    rows = clinic.execute(
        "SELECT s.id FROM slots s JOIN doctors d ON d.id=s.doctor_id "
        "WHERE d.specialty='dermatology' AND s.status='free' ORDER BY s.id LIMIT 3"
    )
    old, other, alternative = [row[0] for row in rows]
    clinic.execute("UPDATE slots SET status='booked' WHERE id IN (%s,%s)", (old, other))
    bookings = clinic.execute(
        "INSERT INTO bookings (patient_id,slot_id,status) VALUES "
        "(1,%s,'confirmed'),(2,%s,'confirmed') RETURNING patient_id,id", (old, other)
    )
    ids = dict(bookings)
    doctor, = clinic.execute(
        "INSERT INTO doctors (name,specialty) VALUES ('New Doctor','dermatology') RETURNING id"
    ).fetchone()
    new, = clinic.execute(
        "INSERT INTO slots (doctor_id,start_time,status) VALUES (%s,%s,'free') RETURNING id",
        (doctor, clock.clinic_now() + timedelta(days=4)),
    ).fetchone()
    clinic.commit()
    return {"booking_id": ids[1], "other_booking": ids[2], "old": old, "other": other,
            "new_slot_id": new, "alternative": alternative}


def request_move(monkeypatch: pytest.MonkeyPatch, visits: dict[str, int], patient: int = 1,
                 tool: str = "reschedule_booking") -> dict[str, Any]:
    """Send a mocked tool call through the real agent, proposal and audit paths."""
    args = {"booking_id": visits["booking_id"], "new_slot_id": visits["new_slot_id"]}
    if tool == "cancel_booking":
        args = {"booking_id": visits["booking_id"]}
    elif tool == "book_slot":
        args = {"slot_id": visits["new_slot_id"]}
    function = {"name": tool, "arguments": json.dumps(args)}
    first = {"reply": "", "usage": {}, "latency_ms": 1,
             "tool_calls": [{"type": "function", "id": "move", "function": function}]}
    fake = Mock(side_effect=[first, {**first, "reply": "Cannot move", "tool_calls": []}])
    monkeypatch.setattr(llm, "complete", fake)
    result = agent.run_agent(patient, f"visit-{patient}", "Move my appointment", "fake")
    if result["stop_reason"] in ("coverage_unknown", "pending_approval"):
        fake.assert_called_once()
    return result


def snapshot(db: Connection) -> tuple[list[tuple], list[tuple]]:
    """Compare every appointment and slot after a failed attempt."""
    return (db.execute("SELECT * FROM bookings ORDER BY id").fetchall(),
            db.execute("SELECT * FROM slots ORDER BY id").fetchall())


def assert_consistent(db: Connection) -> None:
    """Require exactly one confirmed booking for every booked slot and none for free slots."""
    assert db.execute("""
        SELECT s.id FROM slots s LEFT JOIN bookings b ON b.slot_id=s.id AND b.status='confirmed'
        GROUP BY s.id HAVING count(b.id) <> CASE WHEN s.status='booked' THEN 1 ELSE 0 END
    """).fetchall() == []


def test_one_move(clinic: Connection, visits: dict[str, int], monkeypatch: pytest.MonkeyPatch) -> None:
    """One approval moves the appointment to another doctor and records both identities."""
    before = snapshot(clinic)
    proposal = request_move(monkeypatch, visits)
    action = proposal["pending_action"]
    assert action["tool"] == "reschedule_booking" and "USD 25.00" in proposal["reply"]
    assert action["original"]["doctor_name"] == "Yara Hamdi"
    assert action["replacement"]["doctor_name"] == "New Doctor"
    assert action["estimated_cost_usd"] == 25 and action["referral_required"] is True
    assert clinic.execute("SELECT args,estimated_cost_cents FROM pending_actions").fetchall() == [
        ({"booking_id": visits["booking_id"], "new_slot_id": visits["new_slot_id"]}, 2500)]
    assert decide(action["id"], 2, True)["error"]["code"] == "NOT_OWNER"
    assert snapshot(clinic) == before
    data = decide(action["id"], 1, True)["data"]
    assert data["estimated_cost_usd"] == 25 and data["referral_required"] is True
    assert data["original"] == action["original"] and data["replacement"] == action["replacement"]
    assert decide(action["id"], 1, True)["error"]["code"] == "ALREADY_DECIDED"
    assert clinic.execute("SELECT status,execution_succeeded FROM pending_actions").fetchall() == [
        ("approved", True)]
    assert clinic.execute("SELECT patient_id,slot_id,status FROM bookings WHERE id IN (%s,%s) ORDER BY id",
                          (visits["booking_id"], data["replacement_booking_id"])).fetchall() == [
        (1, visits["old"], "cancelled"), (1, visits["new_slot_id"], "confirmed")]
    assert clinic.execute("SELECT detail FROM audit_log WHERE event='rescheduled'").fetchall() == [({
        "action_id": action["id"], "original_booking_id": visits["booking_id"],
        "replacement_booking_id": data["replacement_booking_id"], "original_slot_id": visits["old"],
        "replacement_slot_id": visits["new_slot_id"]},)]
    assert_consistent(clinic)


@pytest.mark.parametrize("case,code", [
    ("booking", "NOT_FOUND"), ("slot", "NOT_FOUND"), ("owner", "NOT_FOUND"),
    ("cancelled", "NOT_FOUND"), ("identical", "INVALID_INPUT"), ("specialty", "INVALID_INPUT"),
    ("occupied", "SLOT_TAKEN"), ("missing", "REFERRAL_REQUIRED"), ("expired", "REFERRAL_REQUIRED"),
    ("unknown", "COVERAGE_UNKNOWN"),
])
def test_invalid_proposal(clinic: Connection, visits: dict[str, int], monkeypatch: pytest.MonkeyPatch,
                          case: str, code: str) -> None:
    """Reject invalid moves without persisting a proposal or leaking appointment details."""
    if case in ("booking", "slot"):
        visits["booking_id" if case == "booking" else "new_slot_id"] = 999999
    elif case == "cancelled":
        tools.ops.release_booking(clinic, visits["booking_id"], visits["old"])
    elif case in ("identical", "occupied"):
        visits["new_slot_id"] = visits["old" if case == "identical" else "other"]
    elif case == "specialty":
        visits["new_slot_id"], = clinic.execute(
            "SELECT min(id) FROM slots WHERE doctor_id=1 AND status='free'").fetchone()
    elif case == "missing":
        clinic.execute("DELETE FROM referrals WHERE patient_id=1")
    elif case == "expired":
        clinic.execute("UPDATE referrals SET status='expired' WHERE patient_id=1")
    elif case == "unknown":
        clinic.execute("UPDATE patients SET insurance='' WHERE id=1")
    clinic.commit()
    before = snapshot(clinic)
    result = request_move(monkeypatch, visits, 2 if case == "owner" else 1)
    assert result["trace"][0]["summary"][0]["error"] == code
    assert result["pending_action"] is None and snapshot(clinic) == before
    assert clinic.execute("SELECT count(*) FROM pending_actions").fetchone() == (0,)
    if case == "unknown":
        assert result["escalated"] and result["stop_reason"] == "coverage_unknown"


@pytest.mark.parametrize("slot", ["old", "new_slot_id"])
@pytest.mark.parametrize("minutes", [-1, 0])
def test_time_boundary(clinic: Connection, visits: dict[str, int], monkeypatch: pytest.MonkeyPatch,
                       slot: str, minutes: int) -> None:
    """Both start times must be strictly after the current clinic time."""
    clinic.execute("UPDATE slots SET start_time=%s WHERE id=%s",
                   (clock.clinic_now() + timedelta(minutes=minutes), visits[slot]))
    clinic.commit()
    result = request_move(monkeypatch, visits)
    assert result["pending_action"] is None
    assert result["trace"][0]["summary"][0]["error"] == "INVALID_INPUT"


@pytest.mark.parametrize("change,code", [
    ("price", "COST_CHANGED"), ("terms", "REAPPROVAL_REQUIRED"),
    ("referral", "REFERRAL_REQUIRED"), ("unknown", "COVERAGE_UNKNOWN"),
    ("started", "INVALID_INPUT"), ("expired", "EXPIRED"), ("reject", None),
])
def test_decision(clinic: Connection, visits: dict[str, int], monkeypatch: pytest.MonkeyPatch,
                  change: str, code: str | None) -> None:
    """Reread mutable records at approval and respect expiry and rejection."""
    action = request_move(monkeypatch, visits)["pending_action"]["id"]
    if change == "price":
        clinic.execute("UPDATE coverage_rules SET patient_cost_cents=999")
    elif change == "terms":
        clinic.execute("UPDATE coverage_rules SET referral_required=false")
    elif change == "referral":
        clinic.execute("UPDATE referrals SET expires_at=%s WHERE patient_id=1", (clock.clinic_now(),))
    elif change == "unknown":
        clinic.execute("DELETE FROM coverage_rules WHERE plan='Demo Plan A'")
    elif change == "started":
        start, = clinic.execute("SELECT start_time FROM slots WHERE id=%s", (visits["old"],)).fetchone()
        monkeypatch.setattr(clock, "clinic_now", lambda: start)
    elif change == "expired":
        clinic.execute("UPDATE pending_actions SET created_at=now()-interval '10 minutes'")
    clinic.commit()
    before = snapshot(clinic)
    result = decide(action, 1, change != "reject")
    if code:
        assert result["error"]["code"] == code
    else:
        assert result["data"]["status"] == "rejected"
    if change == "unknown":
        assert clinic.execute("SELECT reason FROM escalations").fetchall() == [("coverage_unknown",)]
    assert snapshot(clinic) == before


@pytest.mark.parametrize("step", ["claim_slot", "release_booking", "insert_booking"])
@pytest.mark.parametrize("raises", [False, True])
def test_rollback(clinic: Connection, visits: dict[str, int], monkeypatch: pytest.MonkeyPatch,
                  step: str, raises: bool) -> None:
    """Fail after each real mutation and verify the decision survives the savepoint rollback."""
    action = request_move(monkeypatch, visits)["pending_action"]["id"]
    before = snapshot(clinic)
    operation = getattr(tools.ops, step)

    def fail(*args: Any) -> tools.ops.Result:
        """Return a structured refusal or cause an actual PostgreSQL error."""
        assert operation(*args)["ok"]
        if raises:
            args[0].execute("SELECT 1/0")
        return tools.ops.error("INVALID_INPUT", "Forced failure.")

    monkeypatch.setattr(tools.ops, step, fail)
    result = decide(action, 1, True)
    assert result["error"]["code"] == ("DB_UNAVAILABLE" if raises else "INVALID_INPUT")
    assert decide(action, 1, True)["error"]["code"] == "ALREADY_DECIDED"
    assert snapshot(clinic) == before
    assert clinic.execute("SELECT status,execution_succeeded FROM pending_actions").fetchone() == (
        "approved", False)
    assert clinic.execute("SELECT event FROM audit_log ORDER BY id").fetchall() == [
        ("tool_call",), ("proposed",), ("approved",), ("tool_call",)]
    assert clinic.execute("SELECT detail FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()[0][
        "result"] == result


@pytest.mark.parametrize("rival,code", [
    ("replay", "ALREADY_DECIDED"), ("different_slot", "NOT_FOUND"),
    ("cancel_booking", "NOT_FOUND"), ("other_patient", "SLOT_TAKEN"), ("book_slot", "SLOT_TAKEN"),
])
def test_race(clinic: Connection, visits: dict[str, int], monkeypatch: pytest.MonkeyPatch,
              rival: str, code: str) -> None:
    """Race two approved requests with separate database connections."""
    first = request_move(monkeypatch, visits)["pending_action"]["id"]
    patient = 2 if rival in ("other_patient", "book_slot") else 1
    second = first
    if rival != "replay":
        args = visits.copy()
        if rival == "different_slot":
            args["new_slot_id"] = visits["alternative"]
        if rival == "other_patient":
            args["booking_id"] = visits["other_booking"]
        tool = rival if rival in ("cancel_booking", "book_slot") else "reschedule_booking"
        second = request_move(monkeypatch, args, patient, tool)["pending_action"]["id"]
    barrier = Barrier(2)

    def approve(request: tuple[int, int]) -> dict[str, Any]:
        """Start both decisions together."""
        barrier.wait(timeout=10)
        return decide(*request, True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(approve, [(first, 1), (second, patient)]))
    assert [r["error"]["code"] for r in results if not r["ok"]] == [code]
    assert sum(r["ok"] for r in results) == 1
    assert_consistent(clinic)
    assert_race_outcome(clinic, visits, results)


def assert_race_outcome(db: Connection, visits: dict[str, int], results: list[dict[str, Any]]) -> None:
    """Only the winner can replace or cancel an original visit."""
    winner = next(result["data"] for result in results if result["ok"])
    moved = winner.get("original_booking_id")
    cancelled = winner.get("booking_id") if winner.get("status") == "cancelled" else moved
    for booking in (visits["booking_id"], visits["other_booking"]):
        status, = db.execute("SELECT status FROM bookings WHERE id=%s", (booking,)).fetchone()
        assert status == ("cancelled" if booking == cancelled else "confirmed")
    assert db.execute("SELECT count(*) FROM audit_log WHERE event='rescheduled'").fetchone() == (
        int(moved is not None),)
    assert db.execute("SELECT count(*) FROM pending_actions WHERE execution_succeeded").fetchone() == (1,)


@pytest.mark.parametrize("legacy", [False, True])
def test_constraint(clinic: Connection, legacy: bool) -> None:
    """Initialize a fresh or populated legacy schema twice and enforce the write allowlist."""
    if legacy:
        clinic.execute("""
            ALTER TABLE pending_actions DROP CONSTRAINT pending_actions_allowed_tool,
            ADD CONSTRAINT pending_actions_tool_check CHECK (tool IN ('book_slot','cancel_booking'))
        """)
    query = "INSERT INTO pending_actions (session_id,patient_id,tool,args) VALUES ('test',1,%s,'{}')"
    clinic.execute(query, ("book_slot",))
    clinic.execute(query, ("cancel_booking",))
    if legacy:
        with pytest.raises(errors.CheckViolation), clinic.transaction():
            clinic.execute(query, ("reschedule_booking",))
    initialize(clinic)
    clinic.execute(query, ("reschedule_booking",))
    initialize(clinic)
    with pytest.raises(errors.CheckViolation), clinic.transaction():
        clinic.execute(query, ("other",))
    assert clinic.execute("SELECT tool FROM pending_actions ORDER BY id").fetchall() == [
        ("book_slot",), ("cancel_booking",), ("reschedule_booking",)]


def test_move_audit_failure(clinic: Connection, visits: dict[str, int],
                            monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed move event must not leave business changes or consume the outer audit."""
    action = request_move(monkeypatch, visits)["pending_action"]["id"]
    before = snapshot(clinic)
    audit = actions.audit

    def fail_event(db: Connection, session: str, owner: int, event: str, detail: dict[str, Any]) -> None:
        """Simulate a database error only when recording the completed move."""
        if event == "rescheduled":
            db.execute("SELECT 1/0")
        audit(db, session, owner, event, detail)

    monkeypatch.setattr(actions, "audit", fail_event)
    assert decide(action, 1, True)["error"]["code"] == "DB_UNAVAILABLE"
    assert snapshot(clinic) == before
    assert clinic.execute("SELECT status,execution_succeeded FROM pending_actions").fetchone() == (
        "approved", False)
    assert clinic.execute("SELECT event FROM audit_log ORDER BY id").fetchall() == [
        ("tool_call",), ("proposed",), ("approved",), ("tool_call",)]
