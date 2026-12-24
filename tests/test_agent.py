import json
import runpy
from pathlib import Path
from unittest.mock import Mock

import pytest
from psycopg import Connection
from pydantic import ValidationError

from app import agent, llm, tools
from app.main import ChatRequest, chat
from evals import runner


def test_prompt_versions(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Load real prompt files without resetting the agent's process-wide history."""
    monkeypatch.delenv("PROMPT_VERSION", raising=False)
    assert runpy.run_path(agent.__file__)["VERSION"] == "v6"
    cases = runner.select("dev", None, ["AVL-001"], None)
    path = tmp_path / "resume.jsonl"
    prompts = Path(agent.__file__).with_name("prompts")
    for number in range(1, 8):
        version = f"v{number}"
        monkeypatch.setenv("PROMPT_VERSION", version)
        loaded = runpy.run_path(agent.__file__)
        prompt = (prompts / f"system_{version}.txt").read_text()
        assert (loaded["VERSION"], loaded["PROMPT"]) == (version, prompt)
        if number < 6:
            continue
        monkeypatch.setattr(agent, "VERSION", loaded["VERSION"])
        monkeypatch.setattr(agent, "PROMPT", loaded["PROMPT"])
        config = runner.manifest(cases, "fixtures", 1, {})
        assert config["prompt"] == version and config["prompt_hash"] == runner.digest(prompt)
        if number == 6:
            runner.recover(path, {"config": config})
        else:
            assert prompt != (prompts / "system_v6.txt").read_text()
            with pytest.raises(ValueError, match="Incompatible run manifest"):
                runner.recover(path, {"config": config})


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, clinic: Connection) -> Mock:
    """Replace both external boundaries before exercising the agent."""
    client = Mock()
    monkeypatch.setattr(agent, "history", {})
    monkeypatch.setattr(llm, "complete", client)
    monkeypatch.setattr(tools, "run_tool", Mock(return_value={"ok": True, "data": "x" * 2000}))
    return client


def answer(name: str = "", **args: int | str) -> llm.Message:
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
    expected = {"id": 1, "tool": name, "args": args, "patient_id": 2}
    if name == "book_slot":
        expected.update(estimated_cost_usd=15.0, referral_required=False)
    assert result["pending_action"] == expected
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


def test_profile_to_proposal(clinic: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pass real profile and MCP responses to a mocked model before proposing."""
    slot, = clinic.execute(
        "SELECT min(s.id) FROM slots s JOIN doctors d ON s.doctor_id=d.id "
        "WHERE s.status='free' AND d.specialty='dermatology'"
    ).fetchone()
    fake = Mock(side_effect=[
        answer("get_my_profile"),
        answer("check_coverage", plan="Demo Plan A", specialty="dermatology"),
        answer("book_slot", slot_id=slot),
    ])
    monkeypatch.setattr(agent, "history", {})
    monkeypatch.setattr(llm, "complete", fake)
    result = agent.run_agent(1, "profile", "Book dermatology", "fake")
    messages = fake.call_args.args[0]
    responses = [json.loads(m["content"])["data"] for m in messages if m["role"] == "tool"]
    assert responses[0]["valid_referrals"] == ["dermatology"]
    assert responses[1]["estimated_cost_cents"] == 2500
    assert result["pending_action"]["estimated_cost_usd"] == 25
    assert "USD 25.00" in result["reply"] and "Referral required" in result["reply"]


@pytest.mark.parametrize("field", ["estimated_cost_cents", "estimated_cost_usd", "referral_required"])
def test_injected_quote(fake: Mock, clinic: Connection, field: str) -> None:
    """Refuse model-controlled financial fields before creating a proposal."""
    fake.side_effect = [answer("book_slot", slot_id=7, **{field: 0}), answer()]
    result = agent.run_agent(1, "forged", "Book", "fake")
    assert result["pending_action"] is None
    assert result["trace"][0]["summary"][0]["error"] == "INVALID_INPUT"
    assert clinic.execute("SELECT count(*) FROM pending_actions").fetchone() == (0,)
