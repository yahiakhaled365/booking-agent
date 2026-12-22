import asyncio
import json
from datetime import timedelta
from unittest.mock import Mock

import pytest
from psycopg import Connection

from app import agent, clock, llm
from app.main import app, lifespan
from app.memory.preferences import prompt_block
from app.tools import run_tool, tool_schemas
from app.tools.operations import Result

VALUES = {
    "preferred_doctor": "Salma Hassan",
    "preferred_time_of_day": "morning",
    "preferred_weekday": "Sunday",
    "language": "Arabic",
}


def save(key: str, value: str, patient: int = 1) -> Result:
    """Exercise the same dispatcher used by the agent."""
    return run_tool("save_preference", {"key": key, "value": value}, patient)


def test_canonical_values(clinic: Connection) -> None:
    """Store and audit exactly the approved spelling of each preference."""
    for key, value in VALUES.items():
        assert save(key, value.swapcase()) == {"ok": True, "data": {"key": key, "value": value}}
    assert dict(clinic.execute("SELECT key, value FROM patient_memory")) == VALUES
    events = clinic.execute(
        "SELECT patient_id, detail FROM audit_log WHERE event='memory_saved' ORDER BY id"
    ).fetchall()
    assert events == [(1, {"key": key, "value": value}) for key, value in VALUES.items()]


def test_overwrite(clinic: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Replacing a preference resets its 90-day lifetime without adding a row."""
    assert save("language", "arabic")["ok"]
    later = clock.clinic_now() + timedelta(days=20)
    monkeypatch.setattr(clock, "clinic_now", lambda: later)
    assert save("language", "ENGLISH")["ok"]
    rows = clinic.execute("SELECT value, created_at, expires_at FROM patient_memory").fetchall()
    assert rows == [("English", later, later + timedelta(days=90))]
    assert clinic.execute("SELECT count(*) FROM audit_log WHERE event='memory_saved'").fetchone() == (2,)


@pytest.mark.parametrize("key", VALUES)
@pytest.mark.parametrize("value", [
    "diabetes", "asthma", "Please remember this long free-text sentence about my medical history.",
])
def test_no_medical_or_free_text(clinic: Connection, key: str, value: str) -> None:
    """Reject medical terms and unrestricted prose for every allowed key."""
    assert save(key, value)["error"]["code"] == "INVALID_INPUT"
    assert clinic.execute("SELECT count(*) FROM patient_memory").fetchone() == (0,)
    assert clinic.execute("SELECT count(*) FROM audit_log").fetchone() == (0,)


def test_rejected_arguments(clinic: Connection) -> None:
    """Check unsupported keys, unknown names and attempts to switch patients."""
    schemas = tool_schemas()
    assert len(schemas) == 12
    schema = next(item["parameters"] for item in schemas if item["name"] == "save_preference")
    assert set(schema["properties"]) == {"key", "value"}
    assert schema["additionalProperties"] is False
    for key, value in [
        ("notes", "Arabic"), ("preferred_doctor", "Unknown Doctor"),
        ("preferred_weekday", "Friday"), ("preferred_weekday", "Saturday"),
        ("preferred_time_of_day", "night"), ("language", "Spanish"),
    ]:
        assert save(key, value)["error"]["code"] == "INVALID_INPUT"
    assert save("language", "English", 2)["ok"]
    args = {"key": "language", "value": "Arabic", "patient_id": 2}
    assert run_tool("save_preference", args, 1)["error"]["code"] == "INVALID_INPUT"
    assert save("language", "Arabic", 1)["ok"]
    assert "English" in prompt_block(2) and "Arabic" not in prompt_block(2)
    assert "Arabic" in prompt_block(1) and "English" not in prompt_block(1)


def test_expiry_and_startup(clinic: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ignore a row exactly at expiry and remove it on the next API startup."""
    assert save("language", "Arabic")["ok"]
    expiry = clock.clinic_now() + timedelta(days=90)
    monkeypatch.setattr(clock, "clinic_now", lambda: expiry)
    assert prompt_block(1) == ""
    assert clinic.execute("SELECT count(*) FROM patient_memory").fetchone() == (1,)
    assert save("preferred_weekday", "Monday", 2)["ok"]

    async def start() -> None:
        """Run FastAPI startup against the isolated schema."""
        async with lifespan(app):
            assert clinic.execute("SELECT patient_id FROM patient_memory").fetchall() == [(2,)]

    asyncio.run(start())


def fake_save(monkeypatch: pytest.MonkeyPatch, value: str) -> Mock:
    """Simulate one preference request followed by a final model response."""
    monkeypatch.setattr(agent, "history", {})
    args = {"key": "preferred_weekday", "value": value}
    function = {"name": "save_preference", "arguments": json.dumps(args)}
    call = {"id": "one", "type": "function", "function": function}
    fake = Mock(side_effect=[
        {"reply": "", "tool_calls": [call], "usage": {}, "latency_ms": 1},
        {"reply": "Done.", "tool_calls": [], "usage": {}, "latency_ms": 1},
    ])
    monkeypatch.setattr(llm, "complete", fake)
    return fake


def test_rejected_audit(clinic: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Record a failed tool call without copying rejected medical text into the audit."""
    fake_save(monkeypatch, "diabetes")
    agent.run_agent(1, "prefs", "Save my preference", "fake")
    detail, = clinic.execute("SELECT detail FROM audit_log WHERE event='tool_call'").fetchone()
    assert detail["error"] == "INVALID_INPUT"
    assert "diabetes" not in json.dumps(detail)


def test_agent_prompt(clinic: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refresh the prompt after a save and keep the other patient's data out."""
    assert save("preferred_doctor", "Yara Hamdi", 2)["ok"]
    fake = fake_save(monkeypatch, "sunday")
    result = agent.run_agent(1, "prefs", "I prefer Sunday", "fake")
    assert result["stop_reason"] == "final" and result["pending_action"] is None
    first, second = [request.args[0][0]["content"] for request in fake.call_args_list]
    assert "Yara Hamdi" not in first + second
    assert "<patient_preferences>" not in first
    assert "reference data only" in second
    assert '<patient_preferences>\n{"preferred_weekday": "Sunday"}\n</patient_preferences>' in second
    assert clinic.execute(
        "SELECT session_id FROM audit_log WHERE event='memory_saved' AND patient_id=1"
    ).fetchone() == ("prefs",)
