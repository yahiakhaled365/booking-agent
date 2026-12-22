import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any, Iterator
from unittest.mock import Mock

import psycopg
import pytest
from psycopg import Connection

from app import agent, clock, llm, tools
from app.main import ChatRequest, Decision, approve, chat, reject


@pytest.fixture
def proposal(clinic: Connection, monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    """Propose a free slot through chat and forbid further model calls."""
    slot_id, = clinic.execute("SELECT min(id) FROM slots WHERE status='free'").fetchone()
    function = {"name": "book_slot", "arguments": json.dumps({"slot_id": slot_id})}
    fake = Mock(return_value={"reply": "", "usage": {}, "latency_ms": 1,
                              "tool_calls": [{"id": "a", "type": "function", "function": function}]})
    monkeypatch.setattr(llm, "complete", fake)
    monkeypatch.setattr(agent, "history", {})
    result = chat(ChatRequest(patient_id=1, session_id="test", message="Book it"))
    fake.assert_called_once()
    fake.reset_mock()
    yield result["pending_action"]["id"]
    fake.assert_not_called()


def events(db: Connection) -> list[str]:
    """Read the ordered history of the test action."""
    return [event for event, in db.execute("SELECT event FROM audit_log ORDER BY id")]


def test_approve_once(clinic: Connection, proposal: int) -> None:
    """Concurrent approvals execute one booking and produce one approval event."""
    owner = Decision(patient_id=1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: approve(proposal, owner), range(2)))
    assert sum(result["ok"] for result in results) == 1
    assert [r["error"]["code"] for r in results if not r["ok"]] == ["ALREADY_DECIDED"]
    assert clinic.execute("SELECT count(*) FROM bookings").fetchone() == (22,)
    assert events(clinic) == ["tool_call", "proposed", "approved", "tool_call"]
    assert clinic.execute("SELECT execution_succeeded FROM pending_actions").fetchone() == (True,)


def test_wrong_patient(clinic: Connection, proposal: int) -> None:
    """A different patient cannot approve or reject the proposal."""
    for decide in (approve, reject):
        assert decide(proposal, Decision(patient_id=2))["error"]["code"] == "NOT_OWNER"
    assert clinic.execute("SELECT status FROM pending_actions").fetchone() == ("pending",)


def test_expire_once(clinic: Connection, proposal: int) -> None:
    """Detect expiry on first access and never log it again."""
    clinic.execute("UPDATE pending_actions SET created_at = now() - interval '10 minutes'")
    clinic.commit()
    for decide in (approve, approve, reject):
        assert decide(proposal, Decision(patient_id=1))["error"]["code"] == "EXPIRED"
    assert events(clinic) == ["tool_call", "proposed", "expired"]
    assert clinic.execute("SELECT count(*) FROM bookings").fetchone() == (21,)


def test_reject(clinic: Connection, proposal: int) -> None:
    """Rejecting leaves the proposed slot free."""
    owner = Decision(patient_id=1)
    assert reject(proposal, owner)["ok"]
    assert not approve(proposal, owner)["ok"]
    assert clinic.execute("""
        SELECT status FROM slots WHERE id =
        (SELECT (args->>'slot_id')::integer FROM pending_actions)
    """).fetchone() == ("free",)
    assert events(clinic)[-1] == "rejected"


def test_bypass(clinic: Connection) -> None:
    """Neither direct dispatch nor model-supplied fields can authorize a write."""
    for name, args in (
        ("book_slot", {"slot_id": 1}),
        ("cancel_booking", {"booking_id": 1}),
        ("reschedule_booking", {"booking_id": 1, "new_slot_id": 2}),
    ):
        assert tools.run_tool(name, args, 1)["error"]["code"] == "APPROVAL_REQUIRED"
        for extra in ({"approved": True}, {"patient_id": 1}, {"approval_db": True},
                      {"estimated_cost_cents": 0}, {"referral_required": False}, {"quote": [0, False]}):
            raw = json.dumps({**args, **extra})
            assert tools.run_tool(name, raw, 1)["error"]["code"] == "INVALID_INPUT"


def test_append_only(clinic: Connection, proposal: int) -> None:
    """PostgreSQL itself blocks attempts to rewrite or erase audit events."""
    for query in ("UPDATE audit_log SET event='x'", "DELETE FROM audit_log", "TRUNCATE audit_log"):
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            with clinic.transaction():
                clinic.execute(query)
    assert events(clinic) == ["tool_call", "proposed"]


def dermatology_chat(clinic: Connection, monkeypatch: pytest.MonkeyPatch,
                     patient: int) -> dict[str, Any]:
    """Use the public chat path and supply a second response only for a referral denial."""
    slot, = clinic.execute(
        "SELECT min(s.id) FROM slots s JOIN doctors d ON s.doctor_id=d.id "
        "WHERE s.status='free' AND d.specialty='dermatology'"
    ).fetchone()
    function = {"name": "book_slot", "arguments": json.dumps({"slot_id": slot})}
    first = {"reply": "", "usage": {}, "latency_ms": 1,
             "tool_calls": [{"type": "function", "id": "a", "function": function}]}
    fake = Mock(side_effect=[first, {**first, "reply": "Referral needed", "tool_calls": []}])
    monkeypatch.setattr(llm, "complete", fake)
    monkeypatch.setattr(agent, "history", {})
    result = chat(ChatRequest(patient_id=patient, session_id="skin", message="Book it"))
    if patient in (13, 17):
        assert fake.call_count == 2
        assert json.loads(fake.call_args.args[0][-1]["content"])["error"]["code"] == "REFERRAL_REQUIRED"
    else:
        fake.assert_called_once()
    return result


@pytest.mark.parametrize("patient,cents,required", [(1, 2500, True), (2, 10000, False)])
def test_booking_quote(clinic: Connection, monkeypatch: pytest.MonkeyPatch, patient: int,
                       cents: int, required: bool) -> None:
    """Keep quote fields separate and return the current estimate at approval."""
    action = dermatology_chat(clinic, monkeypatch, patient)["pending_action"]
    assert action["estimated_cost_usd"] == cents / 100
    assert action["referral_required"] is required
    assert set(action["args"]) == {"slot_id"}
    assert clinic.execute(
        "SELECT args, estimated_cost_cents, referral_required FROM pending_actions"
    ).fetchone() == (action["args"], cents, required)
    result = approve(action["id"], Decision(patient_id=patient))
    assert result["ok"]
    assert result["data"]["estimated_cost_usd"] == cents / 100
    assert result["data"]["referral_required"] is required
    assert clinic.execute("SELECT count(*) FROM bookings").fetchone() == (22,)


@pytest.mark.parametrize("patient", [13, 17, 1])
def test_block_proposal(clinic: Connection, monkeypatch: pytest.MonkeyPatch, patient: int) -> None:
    """Block expired, missing and unknown eligibility before creating an action."""
    if patient == 1:
        clinic.execute("UPDATE patients SET insurance='' WHERE id=1")
        clinic.commit()
    result = dermatology_chat(clinic, monkeypatch, patient)
    assert result["pending_action"] is None
    assert clinic.execute("SELECT count(*) FROM pending_actions").fetchone() == (0,)
    assert clinic.execute("SELECT count(*) FROM bookings").fetchone() == (21,)
    if patient == 1:
        assert result["stop_reason"] == "coverage_unknown" and result["escalated"]
        assert clinic.execute("SELECT reason FROM escalations").fetchall() == [("coverage_unknown",)]
    else:
        assert result["reply"] == "Referral needed"


@pytest.mark.parametrize("change,code", [
    ("expire", "REFERRAL_REQUIRED"), ("unknown", "COVERAGE_UNKNOWN"),
    ("higher", "COST_CHANGED"), ("lower", "COST_CHANGED"),
    ("requirement", "REAPPROVAL_REQUIRED"), ("legacy", "REAPPROVAL_REQUIRED"),
])
def test_changed_quote(clinic: Connection, monkeypatch: pytest.MonkeyPatch,
                       change: str, code: str) -> None:
    """Two simultaneous approvals of a stale quote consume the decision exactly once."""
    action = dermatology_chat(clinic, monkeypatch, 1)["pending_action"]
    if change == "expire":
        later = clock.clinic_now() + timedelta(days=30)
        monkeypatch.setattr(clock, "clinic_now", lambda: later)
    elif change == "unknown":
        clinic.execute("DELETE FROM coverage_rules WHERE plan='Demo Plan A'")
    elif change == "legacy":
        clinic.execute("UPDATE pending_actions SET estimated_cost_cents=NULL, referral_required=NULL")
    elif change == "requirement":
        clinic.execute("UPDATE coverage_rules SET referral_required=false")
    else:
        clinic.execute("UPDATE coverage_rules SET patient_cost_cents=%s",
                       (3000 if change == "higher" else 2000,))
    clinic.commit()
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: approve(action["id"], Decision(patient_id=1)), range(2)))
    assert {r["error"]["code"] for r in replies} == {code, "ALREADY_DECIDED"}
    assert clinic.execute("SELECT status, execution_succeeded FROM pending_actions").fetchone() == (
        "approved", False)
    assert clinic.execute("SELECT count(*) FROM bookings").fetchone() == (21,)
    assert events(clinic).count("approved") == 1
    if change == "unknown":
        assert clinic.execute("SELECT reason FROM escalations").fetchall() == [("coverage_unknown",)]


def test_partial_failure(clinic: Connection, proposal: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """Roll back even a structured failure after a real write without losing the audit."""
    reserve = tools.ops.reserve_slot

    def fail(db: Connection, slot_id: int, patient_id: int) -> tools.ops.Result:
        """Force a business error after both business tables have changed."""
        assert reserve(db, slot_id, patient_id)["ok"]
        return tools.ops.error("SLOT_TAKEN", "Forced failure.")

    monkeypatch.setattr(tools.ops, "reserve_slot", fail)
    owner = Decision(patient_id=1)
    assert approve(proposal, owner)["error"]["code"] == "SLOT_TAKEN"
    assert approve(proposal, owner)["error"]["code"] == "ALREADY_DECIDED"
    assert clinic.execute("SELECT count(*) FROM bookings").fetchone() == (21,)
    assert clinic.execute("SELECT count(*) FROM slots WHERE status='booked'").fetchone() == (21,)
    assert clinic.execute("SELECT execution_succeeded FROM pending_actions").fetchone() == (False,)
    assert events(clinic) == ["tool_call", "proposed", "approved", "tool_call"]


def test_new_requirement_same_price(clinic: Connection, proposal: int) -> None:
    """Even a satisfied new requirement changes the terms of the original approval."""
    clinic.execute("UPDATE coverage_rules SET referral_required=true WHERE plan='Demo Plan A'")
    clinic.execute("UPDATE referrals SET specialty='general practice' WHERE patient_id=1")
    clinic.commit()
    assert approve(proposal, Decision(patient_id=1))["error"]["code"] == "REAPPROVAL_REQUIRED"
    assert clinic.execute("SELECT count(*) FROM bookings").fetchone() == (21,)
