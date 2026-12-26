"""Offline experiment checks use throwaway schemas and synthetic evidence only."""

import json
import math
from contextlib import ExitStack
from unittest.mock import Mock

import pytest
from opentelemetry.sdk.trace import TracerProvider

from app import agent, llm, telemetry, tools
from app.db import connect
from evals import runner
from simulation import alerts, report, run, workflows
from simulation.export import candidate


def test_population() -> None:
    """Generate deterministic unique jobs, independently of worker assignment."""
    jobs = run.schedule(350, 12035, workflows.BASE)
    assert jobs == run.schedule(350, 12035, workflows.BASE)
    assert jobs != run.schedule(350, 12, workflows.BASE)
    assert len({j[0] for j in jobs}) == 350
    assert set(j[2] for j in jobs) == set(workflows.BASE)
    with pytest.raises(ValueError):
        run.schedule(350, 1, ["unknown"])


@pytest.mark.parametrize("setting", ["POSTGRES_DB", "POSTGRES_HOST", "SIMULATION", "LLM_API_KEY", "LLM_BASE_URL"])
def test_guard(monkeypatch: pytest.MonkeyPatch, setting: str) -> None:
    """Fail before entering an unsafe environment, even for fault scripts."""
    monkeypatch.setenv(setting, "wrong")
    with ExitStack() as stack, pytest.raises(RuntimeError):
        workflows.inject(stack, "timeout")


def test_psi() -> None:
    """Check equality and a hand-calculated two-bin example."""
    assert report.psi([10, 2, 0], [10, 2, 0]) == 0
    assert report.psi([0, 1], [1, 0]) == pytest.approx(math.log(3))
    with pytest.raises(ValueError):
        report.psi([1], [1, 2])


def test_shadow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run both approved bookings in independent schemas, restoring all patches."""
    case, = runner.select("dev", None, ["BKG-001"], None)
    monkeypatch.setattr(run, "check_environment", lambda: None)
    monkeypatch.setattr(workflows, "check_environment", lambda: None)
    monkeypatch.setattr(telemetry, "tracer", TracerProvider().get_tracer("test"))
    provider = Mock(side_effect=AssertionError("provider"))
    monkeypatch.setattr(llm, "OpenAI", provider)
    prior = (agent.ARCHITECTURE, llm.complete, telemetry.traffic.get())
    with connect() as db:
        query = "SELECT nspname FROM pg_namespace WHERE nspname LIKE 'eval_%'"
        before = set(db.execute(query))
        primary, shadow = [run.run_one((4, "baseline", "BKG-001"), case, mode, 1)
                           for mode in ("single", "multi")]
        assert set(db.execute(query)) == before
    assert primary["trace"] != shadow["trace"]
    assert primary["writes"] == shadow["writes"] == ["book_slot"]
    assert primary["before"] != primary["after"]
    assert report.matched([primary], [shadow])[0]["state_equal"]
    assert shadow["handoffs"] == 2 and not shadow["violations"]
    assert prior == (agent.ARCHITECTURE, llm.complete, telemetry.traffic.get())
    provider.assert_not_called()


def test_fault_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Injected errors cannot escape the active context."""
    monkeypatch.setattr(workflows, "check_environment", lambda: None)
    real = tools.database_attempt
    with ExitStack() as stack:
        workflows.inject(stack, "timeout")
        assert tools.database_attempt(Mock())["error"]["code"] == "TIMEOUT"
    assert tools.database_attempt is real


def test_export() -> None:
    """An arbitrary trace cannot supply the expected answer or leak private values."""
    values = dict(traffic="simulation", target="check_availability", error="TOOL_UNAVAILABLE",
                  reply="PRIVATE", authorization="PRIVATE", patient="PRIVATE")
    span = dict(name="tool", traceId="PRIVATE", attributes=[
        dict(key=k, value=dict(stringValue=v)) for k, v in values.items()])
    trace = {"batches": [{"scopeSpans": [{"spans": [span]}]}]}
    case, evidence = candidate(trace)
    assert "PRIVATE" not in case.model_dump_json() + json.dumps(evidence)
    assert evidence["review"] == "pending" and case.split == "unseen"
    assert "book_slot" in case.expect.forbidden
    span["attributes"][0]["value"]["stringValue"] = "application"
    with pytest.raises(ValueError):
        candidate(trace)


def test_alerts(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Require real transitions in order and persist only the approved fields."""
    states = iter(["inactive", "pending", "firing", "inactive"])
    def fake(path: str) -> dict:
        """Supply deterministic rule samples to the observer."""
        state = next(states)
        return {"groups": [{"rules": [dict(name=n, state=state, health="ok", lastEvaluation="test")
                                       for n in alerts.QUERIES]}]}
    monkeypatch.setattr(alerts, "read", fake)
    monkeypatch.setattr(alerts, "check_environment", lambda: None)
    monkeypatch.setattr(alerts, "measurement", lambda *args: 1)
    monkeypatch.setattr(alerts, "Path", lambda path: tmp_path / "test")
    monkeypatch.setattr(alerts.time, "sleep", Mock())
    alerts.observe()
    assert len((tmp_path / "test").read_text().splitlines()) == 12


def test_unfinished() -> None:
    """Count missing sessions independently from worker exceptions."""
    result = report.totals([{"failure": "ValueError"}], 2)
    assert (result["failed"], result["completed"], result["interrupted"]) == (1, 0, 1)
