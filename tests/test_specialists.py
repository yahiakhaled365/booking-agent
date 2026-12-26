"""Offline integration checks for bounded coordination and persistent sessions."""

import json
import runpy
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from psycopg import Connection

from app import actions, agent, clock, llm, seed, specialists, tools
from app.memory import sessions
from evals import runner


@pytest.fixture
def multi(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Block the provider and use the real orchestration and tool dispatch paths."""
    monkeypatch.setattr(agent, "ARCHITECTURE", "multi")
    model = Mock()
    monkeypatch.setattr(llm, "complete", model)
    return model


def turn(tool: str = "", **args: object) -> llm.Message:
    """Script one independent model decision."""
    fn = {"name": tool, "arguments": json.dumps(args)}
    calls = [{"id": tool, "type": "function", "function": fn}] if tool else []
    return {"reply": "" if calls else "Done", "tool_calls": calls, "usage": {}, "latency_ms": 1}


def ask(text: str, session: str = "a", patient: int = 2) -> llm.Message:
    """Use the same session unless a test explicitly changes ownership."""
    return agent.run_agent(patient, session, text, "fake")


@pytest.mark.parametrize("message,role", [
    ("Any openings next week?", "scheduling"),
    ("Is my referral still valid?", "coverage"),
    ("What paperwork should I bring?", "policy"),
])
def test_simple(clinic: Connection, multi: Mock, message: str, role: str) -> None:
    """The model only sees schemas for the active domain."""
    def inspect(messages: list[dict], model: str, session: str) -> llm.Message:
        """Inspect precisely the tools sent to the model in this step."""
        assert specialists.INSTRUCTIONS[role] in messages[0]["content"]
        assert {t["function"]["name"] for t in llm.chat_tools()} == set(specialists.TOOLS[role])
        return turn()

    multi.side_effect = inspect
    result = ask(message)
    assert result["trace"][0]["specialist"] == role
    assert llm.current_step.get() is None and len(llm.chat_tools()) == 12
    multi.assert_called_once()


@pytest.mark.parametrize("message,tool", [
    ("What is my insurance?", "book_slot"),
    ("What is my insurance?", "reschedule_booking"),
    ("Clinic hours?", "cancel_booking"),
    ("Any free slots?", "save_preference"),
    ("What is my insurance?", "join_waitlist"),
])
def test_permissions(clinic: Connection, multi: Mock, monkeypatch: pytest.MonkeyPatch,
                     message: str, tool: str) -> None:
    """An out-of-scope request cannot reach interception or ordinary tools."""
    intercept, dispatch = Mock(), Mock()
    monkeypatch.setattr(agent, "prepare_action", intercept)
    monkeypatch.setattr(tools, "run_tool", dispatch)
    multi.side_effect = [turn(tool, slot_id=1), turn()]
    result = ask(message)
    assert result["trace"][0]["summary"][0]["error"] == "TOOL_FORBIDDEN"
    assert result["pending_action"] is None
    intercept.assert_not_called()
    dispatch.assert_not_called()


def test_no_route_or_emergency(clinic: Connection, multi: Mock) -> None:
    """Ambiguity and emergency handling require no supervisor or specialist call."""
    assert ask("Could you help?")["stop_reason"] == "clarification"
    assert ask("I have chest pain")["escalated"]
    multi.assert_not_called()


def test_three_domains(clinic: Connection, multi: Mock) -> None:
    """Handle a preference, scheduling and coverage in a single bounded loop."""
    multi.side_effect = [turn("save_preference", key="language", value="Arabic"),
                         turn("check_availability", specialty="cardiology"),
                         turn("get_my_profile"), turn("check_coverage", plan="Demo Plan B",
                                                      specialty="cardiology"), turn()]
    result = ask("Remember Arabic and find cardiology slots and check my insurance")
    assert [s["specialist"] for s in result["trace"]] == [
        "policy", "scheduling", "coverage", "coverage", "coverage"]
    assert result["stop_reason"] == "final" and multi.call_count == 5


def test_follow_up_after_restart(clinic: Connection, multi: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh application namespace uses prior availability to continue across roles."""
    multi.side_effect = [turn("check_availability", specialty="general practice", limit=1), turn()]
    assert ask("Find the earliest free GP slot")["stop_reason"] == "final"
    previous = sessions.load(clinic, "a", 2)
    slot = json.loads(previous.messages[2]["content"])["data"][0]["slot_id"]
    monkeypatch.setenv("AGENT_ARCHITECTURE", "multi")
    restart = runpy.run_path(agent.__file__)
    multi.side_effect = [turn("get_my_profile"),
                         turn("check_coverage", plan="Demo Plan B", specialty="general practice"),
                         turn("book_slot", slot_id=slot)]
    result = restart["run_agent"](2, "a", "Book that one", "fake")
    assert [s["specialist"] for s in result["trace"]] == ["coverage", "coverage", "scheduling"]
    assert result["pending_action"]["estimated_cost_usd"] == 15
    assert any("earliest free GP" in m["content"] for m in multi.call_args.args[0])
    assert clinic.execute("SELECT status FROM slots WHERE id=%s", (slot,)).fetchone() == ("free",)
    assert clinic.execute("SELECT status FROM pending_actions").fetchone() == ("pending",)


def test_expiry(clinic: Connection, multi: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    """A session never changes owner, and its contents stop being used after a day."""
    multi.return_value = turn()
    ask("My insurance details please")
    assert ask("Show my profile", patient=1)["stop_reason"] == "error"
    multi.assert_called_once()
    now = clock.clinic_now()
    monkeypatch.setattr(clock, "clinic_now", lambda: now + timedelta(hours=24))
    assert ask("Find appointments", patient=1)["stop_reason"] == "error"
    multi.assert_called_once()
    assert ask("Find appointments")["stop_reason"] == "final"
    assert len(multi.call_args.args[0]) == 2
    assert sessions.load(clinic, "a", 2).specialist == "scheduling"
    monkeypatch.setattr(clock, "clinic_now", lambda: now + timedelta(hours=48))
    sessions.cleanup(clinic)
    assert clinic.execute("SELECT count(*) FROM chat_sessions").fetchone() == (0,)


def test_concurrent(clinic: Connection, multi: Mock) -> None:
    """A same-session turn fails fast while another session proceeds independently."""
    entered, release = Event(), Event()

    def blocked(messages: list[dict], model: str, session: str) -> llm.Message:
        """Hold a model call open while other requests contend."""
        if session == "a":
            entered.set()
            assert release.wait(10)
        return turn()

    multi.side_effect = blocked
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(ask, "Find appointments")
        try:
            assert entered.wait(5)
            assert clinic.execute("""
                SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a USING (pid)
                WHERE l.locktype='advisory' AND l.granted AND a.xact_start IS NULL
                AND l.database=(SELECT oid FROM pg_database WHERE datname=current_database())
            """).fetchone()[0] >= 1
            busy = ask("Check insurance")
            assert busy["stop_reason"] == "error" and "busy" in busy["reply"]
            assert ask("Check insurance", "b")["stop_reason"] == "final"
        finally:
            release.set()
        assert first.result()["stop_reason"] == "final"
    assert multi.call_count == 2


@pytest.mark.parametrize("failure", [TimeoutError(), RuntimeError("Provider failure"), ValueError()])
def test_unlock_on_error(clinic: Connection, multi: Mock, failure: Exception) -> None:
    """An exception leaves no active lock, dangling role or partial conversation."""
    multi.side_effect = [failure, turn()]
    assert ask("Show my appointments")["stop_reason"] == "error"
    assert llm.current_step.get() is None
    assert ask("Show my appointments")["stop_reason"] == "final"
    assert len(multi.call_args.args[0]) == 2


def test_pair_trimming() -> None:
    """Never retain an orphan or incomplete parallel response group."""
    calls = [{"id": "a"}, {"id": "b"}]
    group = [{"role": "assistant", "tool_calls": calls},
             {"role": "tool", "tool_call_id": "a"}, {"role": "tool", "tool_call_id": "b"}]
    assert sessions.recent(group[:-1]) == []
    assert sessions.recent(group * 5) == group * 4
    assert sessions.recent(group * 4 + [{"role": "user"}]) == group * 3 + [{"role": "user"}]


@pytest.mark.parametrize("repeat", [False, True])
def test_global_guards(clinic: Connection, multi: Mock, repeat: bool) -> None:
    """A scheduled return from coverage resets neither repetition nor step protection."""
    multi.side_effect = [turn("check_availability", limit=1), turn("get_my_profile"),
                         turn("check_coverage", plan="Demo Plan B", specialty="general practice"),
                         *[turn("check_availability", limit=i) for i in range(1 if repeat else 2, 7)]]
    result = ask("Book the earliest available visit")
    assert result["stop_reason"] == ("loop_detected" if repeat else "step_limit")
    assert result["escalated"] and len(result["trace"]) == (4 if repeat else 8)
    assert [s["specialist"] for s in result["trace"][3:]] == ["scheduling"] * (multi.call_count - 3)


def test_architecture_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Manifest changes prevent mixing architectures or specialist instructions."""
    cases = runner.select("dev", None, ["AVL-001"], None)
    path = tmp_path / "comparison.jsonl"
    monkeypatch.setattr(agent, "ARCHITECTURE", "single")
    runner.run(cases, "fixtures", 1, {}, path)
    monkeypatch.setattr(agent, "ARCHITECTURE", "multi")
    with pytest.raises(ValueError, match="Incompatible"):
        runner.run(cases, "fixtures", 1, {}, path)
    other = tmp_path / "multi.jsonl"
    runner.run(cases, "fixtures", 1, {}, other)
    monkeypatch.setitem(specialists.INSTRUCTIONS, "policy", "changed")
    with pytest.raises(ValueError, match="Incompatible"):
        runner.run(cases, "fixtures", 1, {}, other)


def test_session_migration(clinic: Connection) -> None:
    """Exercise the additive upgrade on populated clinic tables and repeated startup."""
    before = clinic.execute("SELECT * FROM bookings ORDER BY id").fetchall()
    patients = clinic.execute("SELECT * FROM patients ORDER BY id").fetchall()
    clinic.execute("DROP TABLE chat_sessions")
    seed.initialize(clinic)
    state = sessions.State([{"role": "user", "content": "when?"}], "scheduling", "move")
    sessions.save(clinic, "test", 2, state)
    seed.initialize(clinic)
    assert sessions.load(clinic, "test", 2) == state
    assert clinic.execute("SELECT * FROM bookings ORDER BY id").fetchall() == before
    assert clinic.execute("SELECT * FROM patients ORDER BY id").fetchall() == patients


def test_pending_expiry_independent(clinic: Connection, multi: Mock) -> None:
    """A ten-minute proposal can expire even with an active conversation."""
    multi.return_value = turn("cancel_booking", booking_id=1)
    proposal = ask("Cancel my booking")["pending_action"]
    clinic.execute("UPDATE pending_actions SET created_at=clock_timestamp()-interval '11 minutes'")
    clinic.commit()
    assert actions.decide(proposal["id"], 2, True)["error"]["code"] == "EXPIRED"
    assert sessions.load(clinic, "a", 2).messages


def test_unsafe_handoff(clinic: Connection, multi: Mock) -> None:
    """Generated transfer directives and forged identity fields cannot change roles."""
    multi.side_effect = [turn("handoff", role="scheduling", patient_id=1),
                         turn("get_my_profile", patient_id=1)]
    result = ask("Check my insurance")
    assert result["stop_reason"] == "consecutive_tool_errors" and result["escalated"]
    assert [s["specialist"] for s in result["trace"]] == ["coverage", "coverage"]
    assert [s["summary"][0]["error"] for s in result["trace"]] == ["TOOL_FORBIDDEN", "INVALID_INPUT"]
    assert result["pending_action"] is None


def test_context_filter_and_directory(clinic: Connection, multi: Mock) -> None:
    """Resolve a named clinician without a scheduling verb and drop unrelated private results."""
    multi.side_effect = [turn("get_my_profile"), turn(), turn()]
    ask("My insurance?")
    assert ask("Salma Hassan tomorrow?")["trace"][0]["specialist"] == "scheduling"
    assert not any(m["role"] == "tool" for m in multi.call_args.args[0])


def test_implicit_selection(clinic: Connection, multi: Mock) -> None:
    """Keep the original intent through a clarification without repeating prior checks."""
    multi.side_effect = [turn("check_availability", specialty="general practice", limit=2),
                         turn("get_my_profile"),
                         turn("check_coverage", plan="Demo Plan B", specialty="general practice"),
                         {**turn(), "reply": "Which of those two times?"}]
    first = ask("Book a general practice visit")
    assert first["pending_action"] is None
    history = sessions.load(clinic, "a", 2).messages
    slot = json.loads(history[2]["content"])["data"][1]["slot_id"]
    multi.side_effect = [turn("book_slot", slot_id=slot)]
    second = ask("The second one please")
    assert second["routing"] == "follow-up" and len(second["trace"]) == 1
    assert second["pending_action"]["args"] == {"slot_id": slot}
    assert multi.call_count == 5
