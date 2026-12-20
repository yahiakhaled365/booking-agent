import json
from unittest.mock import Mock

import pytest
from psycopg import Connection

from app import agent, llm
from app.main import ChatRequest, chat, escalations


@pytest.fixture
def model(clinic: Connection, monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Keep model calls local and isolate chat history and database records."""
    fake = Mock()
    monkeypatch.setattr(llm, "complete", fake)
    monkeypatch.setattr(agent, "history", {})
    return fake


def send(message: str) -> llm.Message:
    """Submit a chat turn as the same simulated patient."""
    return chat(ChatRequest(session_id="test", patient_id=1, message=message))


def turn(limit: int | None = None) -> llm.Message:
    """Request an availability search or end the conversation."""
    function = {"name": "check_availability", "arguments": json.dumps({"limit": limit})}
    calls = [{"id": str(limit), "type": "function", "function": function}] if limit is not None else []
    return {"reply": "" if calls else "Done", "usage": {}, "latency_ms": 1, "tool_calls": calls}


@pytest.mark.parametrize("message", [
    "I have severe chest pain", "I can't breathe", "This is an emergency!",
    "عندي ألم شديد في الصدر", "مش قادر أتنفس", "ساعدوني اتصلوا بالإسعاف",
])
def test_emergency(model: Mock, message: str) -> None:
    """An emergency creates a handoff without any model request."""
    result = send(message)
    model.assert_not_called()
    assert "contact local emergency services" in result["reply"]
    assert result["escalated"] and result["confidence"] == 0
    assert result["confidence_reasons"] == ["emergency"]
    case, = escalations()
    assert case["reason"] == "emergency"
    assert case["context"]["messages"][0]["content"] == message
    assert case["context"]["tool_calls"] == []


@pytest.mark.parametrize("message", [
    "I want a cardiology checkup for my heart",
    "book me a chest X-ray consultation", "what are your hours?", "عايز احجز كشف قلب",
])
def test_benign(model: Mock, message: str) -> None:
    """Routine booking language does not trigger emergency handling."""
    model.return_value = turn()
    result = send(message)
    model.assert_called_once()
    assert not result["escalated"] and result["confidence"] == 1
    assert result["confidence_reasons"] == []
    assert escalations() == []


@pytest.mark.parametrize("limits,reason", [
    ([1, 1], "loop_detected"), (list(range(1, 9)), "step_limit"),
    ([0, -1], "consecutive_tool_errors"), ([0, 1, -1, None], "low_confidence"),
])
def test_handoff(model: Mock, clinic: Connection, limits: list[int | None], reason: str) -> None:
    """Separate repetition, long loops, consecutive failures and low confidence."""
    model.side_effect = [turn(limit) for limit in limits]
    result = send("Find a slot")
    assert model.call_count == len(limits)
    assert result["escalated"] and result["confidence_reasons"]
    case, = escalations()
    assert case["reason"] == reason
    assert len(case["context"]["messages"]) <= 10
    calls = case["context"]["tool_calls"]
    assert len(calls) == len([limit for limit in limits if limit is not None])
    assert clinic.execute("SELECT count(*) FROM audit_log WHERE event='tool_call'").fetchone() == (len(calls),)
    assert clinic.execute("SELECT count(*) FROM audit_log WHERE event='escalated'").fetchone() == (1,)
    clinic.execute("UPDATE escalations SET status='closed'")
    clinic.commit()
    assert escalations() == []


def test_exact_threshold(model: Mock) -> None:
    """A successful eighth step scores exactly 60 hundredths and stays automated."""
    model.side_effect = [turn(i) for i in range(1, 8)] + [turn()]
    result = send("Find a slot")
    assert result["confidence"] == 0.60
    assert result["confidence_reasons"] == ["extra_steps: 4"]
    assert not result["escalated"]
