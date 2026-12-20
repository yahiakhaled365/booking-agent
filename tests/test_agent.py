import json
from unittest.mock import Mock

import pytest
from psycopg import Connection
from pydantic import ValidationError

from app import agent, llm, tools
from app.main import ChatRequest, chat


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, clinic: Connection) -> Mock:
    """Replace both external boundaries before exercising the agent."""
    client = Mock()
    monkeypatch.setattr(agent, "history", {})
    monkeypatch.setattr(llm, "complete", client)
    monkeypatch.setattr(tools, "run_tool", Mock(return_value={"ok": True, "data": "x" * 2000}))
    return client


def answer(name: str = "", **args: int) -> llm.Message:
    """Build a model turn with an optional tool call."""
    function = {"name": name, "arguments": json.dumps(args)}
    calls = [{"type": "function", "id": "test", "function": function}] if name else []
    return {"reply": "" if name else "Done", "tool_calls": calls,
            "usage": {"total_tokens": 30}, "latency_ms": 5}


def test_chat_model(fake: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check the default, both model choices and rejection of unknown names."""
    monkeypatch.setenv("MODEL_SMALL", "small-id")
    monkeypatch.setenv("MODEL_MAIN", "main-id")
    fake.return_value = answer()
    fields = {"patient_id": 1, "session_id": "a", "message": "hello"}
    chat(ChatRequest(**fields))
    chat(ChatRequest(**fields, model="small"))
    chat(ChatRequest(**fields, model="main"))
    assert [call.args[1] for call in fake.call_args_list] == ["small-id", "small-id", "main-id"]
    with pytest.raises(ValidationError):
        ChatRequest(**fields, model="unknown")


def test_step_limit(fake: Mock) -> None:
    """Stop at eight calls and bound the context and tool results."""
    fake.side_effect = [answer("check_availability", limit=i) for i in range(1, 9)]
    result = agent.run_agent(1, "a", "hello", "fake")
    assert result["stop_reason"] == "step_limit"
    assert len(result["trace"]) == fake.call_count == 8
    messages = fake.call_args.args[0]
    assert len(messages) == 13
    assert len(messages[-1]["content"]) == 1500


def test_loop(fake: Mock) -> None:
    """Equivalent arguments stop the second execution."""
    fake.return_value = answer("get_my_bookings")
    assert agent.run_agent(1, "a", "list", "fake")["stop_reason"] == "loop_detected"
    assert tools.run_tool.call_count == 1
    fake.return_value = answer()
    agent.run_agent(1, "a", "try again", "fake")
    messages = fake.call_args.args[0]
    for index, message in enumerate(messages):
        if message.get("tool_calls"):
            assert messages[index + 1]["role"] == "tool"


@pytest.mark.parametrize("name,field", [("book_slot", "slot_id"), ("cancel_booking", "booking_id")])
def test_approval(fake: Mock, name: str, field: str) -> None:
    """The chat endpoint proposes writes without calling the tool."""
    args = {field: 7}
    fake.return_value = answer(name, **args)
    result = chat(ChatRequest(patient_id=2, session_id="a", message="please"))
    assert result["stop_reason"] == "pending_approval"
    assert result["pending_action"] == {"id": 1, "tool": name, "args": args, "patient_id": 2}
    tools.run_tool.assert_not_called()
    assert fake.call_count == 1


def test_tool_error(fake: Mock) -> None:
    """Return tool failures to the model before the final reply."""
    tools.run_tool.return_value = tools.ops.error("NOT_FOUND", "Missing")
    fake.side_effect = [answer("get_my_bookings"), answer()]
    result = agent.run_agent(1, "a", "list", "fake")
    assert result["stop_reason"] == "final"
    last = fake.call_args.args[0][-1]
    assert last["role"] == "tool"
    assert json.loads(last["content"])["error"]["code"] == "NOT_FOUND"
    assert agent.run_agent(2, "a", "list", "fake")["stop_reason"] == "error"
    assert fake.call_count == 2
