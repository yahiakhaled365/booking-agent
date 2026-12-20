import json
from concurrent.futures import ThreadPoolExecutor
from typing import Iterator
from unittest.mock import Mock

import psycopg
import pytest
from psycopg import Connection

from app import agent, llm, tools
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
    for name, field in (("book_slot", "slot_id"), ("cancel_booking", "booking_id")):
        args = {field: 1}
        assert tools.run_tool(name, args, 1)["error"]["code"] == "APPROVAL_REQUIRED"
        for extra in ({"approved": True}, {"patient_id": 1}, {"approval_db": True}):
            raw = json.dumps({**args, **extra})
            assert tools.run_tool(name, raw, 1)["error"]["code"] == "INVALID_INPUT"


def test_append_only(clinic: Connection, proposal: int) -> None:
    """PostgreSQL itself blocks attempts to rewrite or erase audit events."""
    for query in ("UPDATE audit_log SET event='x'", "DELETE FROM audit_log", "TRUNCATE audit_log"):
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            with clinic.transaction():
                clinic.execute(query)
    assert events(clinic) == ["tool_call", "proposed"]
