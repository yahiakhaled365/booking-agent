import os
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from typing import Iterator
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import httpx2
import pytest
from openai import APIStatusError
from openai.types.chat import ChatCompletion
from psycopg import sql

from app import agent, llm, usage
from app import telemetry
from app.db import connect
from app.seed import initialize
from evals import runner
from evals.live import Limits


@pytest.fixture
def create(monkeypatch: pytest.MonkeyPatch) -> Iterator[Mock]:
    """Use a fake SDK client and a unique schema for every usage test."""
    name = "llm_test_" + uuid4().hex
    schema = sql.Identifier(name)
    monkeypatch.setenv("PGOPTIONS", f"-c search_path={name}")
    monkeypatch.setenv("LLM_BUDGET_USD", "1")
    monkeypatch.setenv("LLM_MAX_RPM_MAIN", "60")
    monkeypatch.setattr(usage, "SCHEMA", name)
    monkeypatch.setattr(llm, "requests", defaultdict(deque))
    monkeypatch.setattr(llm.time, "sleep", Mock())
    sdk = MagicMock()
    monkeypatch.setattr(llm, "OpenAI", sdk)
    with connect() as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        assert db.execute("SELECT current_schema()").fetchone() == (name,)
        initialize(db)
        db.commit()
        with usage.ledger(initialize=True):
            pass
        try:
            yield sdk.return_value.__enter__.return_value.chat.completions.create
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


def failure(status: int, detail: str) -> APIStatusError:
    """Construct a real SDK exception without sending a request."""
    request = httpx2.Request("POST", "https://example.invalid")
    response = httpx2.Response(status, request=request, headers={"Retry-After": "3"})
    return APIStatusError(detail, response=response, body={"message": detail})


def test_success_after_limit(create: Mock) -> None:
    """Obey Retry-After and bill a successful request only once."""
    response = ChatCompletion.model_validate({
        "id": "test", "model": os.environ["MODEL_MAIN"], "object": "chat.completion", "created": 0,
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
                  "completion_tokens_details": {"reasoning_tokens": 2},
                  "prompt_tokens_details": {"cached_tokens": 3}},
    })
    create.side_effect = [failure(429, "requests per minute"), response]
    result = llm.complete([], os.environ["MODEL_MAIN"], "a")
    assert result["reply"] == "ok"
    assert result["usage"]["reasoning_tokens"] == 2
    assert result["usage"]["cached_tokens"] == 3
    llm.time.sleep.assert_called_once_with(3)
    with connect() as db:
        assert db.execute("SELECT cost FROM attempts WHERE status='settled'").fetchall() == [(Decimal("0.00000725"),)]


def test_long_wait_refused(create: Mock) -> None:
    """Fail instead of sleeping for an hour when the provider's hourly limit is reached."""
    limited = failure(429, "requests per hour")
    limited.response.headers["Retry-After"] = "3597"
    create.side_effect = [limited]
    with pytest.raises(RuntimeError, match="RATE_LIMITED"):
        llm.complete([], os.environ["MODEL_MAIN"], "a")
    llm.time.sleep.assert_not_called()


def test_attempt_metrics(create: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry once, retaining both attempts but charging the measured tokens once."""
    from opentelemetry.sdk.trace import TracerProvider

    monkeypatch.setattr(telemetry, "tracer", TracerProvider().get_tracer("test"))
    monkeypatch.setattr(telemetry, "traffic", ContextVar("test", default="evaluation"))
    create.side_effect = [failure(429, "requests per minute"), reply()]
    llm.complete([], MAIN, "a")
    sample = telemetry.registry.get_sample_value
    labels = {"traffic": "evaluation", "model": MAIN}
    assert sample("clinic_retries_total", labels) == 1
    assert sample("clinic_provider_seconds_count", labels) == 2
    assert sample("clinic_tokens_total", dict(labels, direction="input")) == 100
    assert sample("clinic_tokens_total", dict(labels, direction="output")) == 10
    assert sample("clinic_cost_usd_total", labels) == pytest.approx(float(usage.price(MAIN, 100, 10)))


def test_separate_model_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """The small model can run while the main model waits for its next minute."""
    monkeypatch.setattr(llm, "requests", defaultdict(deque))
    monkeypatch.setattr(llm.time, "monotonic", Mock(side_effect=[0, 1, 2, 60]))
    pause = Mock()
    monkeypatch.setattr(llm.time, "sleep", pause)
    llm.wait_for_turn("main", 1)
    llm.wait_for_turn("small", 1)
    pause.assert_not_called()
    llm.wait_for_turn("main", 1)
    pause.assert_called_once_with(58)


@pytest.mark.parametrize("status,detail,attempts", [
    (429, "tokens per minute", 4), (429, "unknown", 3),
    (429, "daily token limit", 1), (429, "token quota exhausted", 1),
    (400, "bad request", 1), (503, "unavailable", 1),
])
def test_error_limits(create: Mock, status: int, detail: str, attempts: int) -> None:
    """Enforce distinct retry limits and identify the affected model."""
    create.side_effect = failure(status, detail)
    model = os.environ["MODEL_MAIN"]
    with pytest.raises(RuntimeError) as error:
        llm.complete([], model, "a")
    assert model in str(error.value)
    assert create.call_count == attempts


def test_budget_at_limit(create: Mock) -> None:
    """Refuse at equality even when another session spent the budget."""
    model = os.environ["MODEL_MAIN"]
    with usage.ledger() as db:
        db.execute("INSERT INTO attempts(model,retry,reserved,max_output,status,cost) "
                   "VALUES (%s,0,1,600,'manual',1)", (model,))
    with pytest.raises(RuntimeError, match="BUDGET_EXHAUSTED"):
        llm.complete([], model, "b")
    create.assert_not_called()


MAIN = "gpt-oss-120b"
SMALL = "qwen-3.8-27b"


def reply(model: str = MAIN) -> SimpleNamespace:
    """Mock a response with only the mandatory usage fields."""
    message = SimpleNamespace(content="Please clarify.", tool_calls=[])
    counts = SimpleNamespace(prompt_tokens=100, completion_tokens=10)
    return SimpleNamespace(model=model, usage=counts, choices=[SimpleNamespace(message=message)])


@pytest.mark.parametrize("tier,model,hold,cost", [
    ("MAIN", MAIN, "0.04632520", "0.00004250"),
    ("SMALL", SMALL, "0.13065528", "0.00011390"),
])
def test_forward_balance(create: Mock, monkeypatch: pytest.MonkeyPatch, tier: str,
                         model: str, hold: str, cost: str) -> None:
    """Historical spend and a larger restart ceiling cannot alter the forward window."""
    with connect() as db:
        db.execute("INSERT INTO llm_calls(model,session_id,prompt_tokens,completion_tokens,"
                   "latency_ms,est_cost_usd) VALUES ('old','a',10,10,1,5)")
    create.return_value = reply(model)
    assert usage.maximum(model, tier, 600) == Decimal(hold)
    with connect() as db:
        db.execute("SELECT 1")
        assert llm.complete([], model, "s")["usage"] == {"prompt_tokens": 100, "completion_tokens": 10}
        db.rollback()
    monkeypatch.setenv("LLM_BUDGET_USD", "4")
    with usage.ledger(initialize=True) as db:
        assert db.execute("SELECT ceiling,spent,held FROM balance").fetchone() == (1, Decimal(cost), 0)
        assert db.execute("SELECT est_cost_usd FROM llm_calls").fetchone() == (5,)
    with pytest.raises(RuntimeError, match="already reconciled"):
        usage.finish(1, 1, "rejected")


def test_competing_reservations(create: Mock) -> None:
    """Patients hold money side by side, but all holds together never pass the ceiling."""
    with ThreadPoolExecutor(8) as pool:
        calls = [pool.submit(usage.reserve, SMALL, "SMALL", 600, 0) for _ in range(12)]
    assert sum(c.exception() is None for c in calls) == 7
    assert all("BUDGET_EXHAUSTED" in str(c.exception()) for c in calls if c.exception())
    with usage.ledger(initialize=True) as db:
        assert db.execute("SELECT held FROM balance").fetchone()[0] == 7 * Decimal("0.13065528")


def test_simultaneous_patients(create: Mock) -> None:
    """A second patient is answered while the first call is still open."""
    both = Barrier(2, timeout=20)

    def slow(**_: object) -> SimpleNamespace:
        """Return only once two provider calls are open together."""
        both.wait()
        return reply(SMALL)

    create.side_effect = slow
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda name: llm.complete([], SMALL, name)["reply"], ("a", "b")))
    assert replies == ["Please clarify."] * 2
    with usage.ledger() as db:
        assert db.execute("SELECT requests,held FROM balance").fetchone() == (2, 0)


def test_evaluation_runs_alone(create: Mock) -> None:
    """A paid evaluation still refuses to start beside another open call."""
    usage.register("alone", "v", Decimal("1"), 5)
    usage.reserve(SMALL, "SMALL", 600, 0)
    with usage.claim(usage.Sample("alone", "a", MAIN, 600)), pytest.raises(RuntimeError, match="PENDING"):
        llm.complete([], MAIN, "s")
    create.assert_not_called()


@pytest.mark.parametrize("fault", ["timeout", "missing", "model", "overrun", "total"])
def test_unknown_bill(create: Mock, fault: str) -> None:
    """Uncertain usage must block even another model after restart."""
    response = reply()
    if fault == "timeout":
        create.side_effect = TimeoutError()
    elif fault == "missing":
        response.usage = None
    elif fault == "model":
        response.model = SMALL
    elif fault == "overrun":
        response.usage.completion_tokens = 601
    else:
        response.usage.total_tokens = 1
    create.return_value = response
    with pytest.raises(RuntimeError, match="UNCERTAIN"):
        llm.complete([], MAIN, "s")
    with usage.ledger(initialize=True) as db:
        assert db.execute("SELECT status,cost FROM attempts").fetchone() == ("uncertain", None)
    with pytest.raises(RuntimeError, match="PENDING"):
        llm.complete([], SMALL, "other")
    assert create.call_count == 1


def test_unknown_prices(create: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not silently price an unknown deployment or accept stale configuration."""
    with pytest.raises(RuntimeError, match="Unknown model"):
        llm.complete([], "unknown", "s")
    monkeypatch.setenv("PRICE_MAIN_OUT", "0")
    with pytest.raises(RuntimeError, match="pricing"):
        llm.complete([], MAIN, "s")
    monkeypatch.setenv("MODEL_MAIN", "unknown")
    with pytest.raises(RuntimeError, match="pricing"):
        llm.complete([], "unknown", "s")
    create.assert_not_called()


def test_campaign_limits(create: Mock) -> None:
    """A campaign cannot consume the shared remainder or exceed its retry allowance."""
    usage.register("first", "v", Decimal("0.04633"), 2)
    create.return_value = reply()
    with usage.claim(usage.Sample("first", "a", MAIN, 600)):
        llm.complete([], MAIN, "s")
        with pytest.raises(RuntimeError, match="CAMPAIGN"):
            llm.complete([], MAIN, "s")
    usage.register("second", "v", Decimal("1"), 1)
    create.side_effect = failure(429, "requests per minute")
    with usage.claim(usage.Sample("second", "a", MAIN, 600)):
        with pytest.raises(RuntimeError, match="CAMPAIGN"):
            llm.complete([], MAIN, "s")
    assert create.call_count == 2


def test_specialist_budget(create: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One shared campaign includes all specialists and retries without extra billing."""
    monkeypatch.setattr(agent, "ARCHITECTURE", "multi")
    cases = runner.select("dev", None, ["BKG-001"], None)
    limits = Limits("main", Decimal(".5"), 3, 200, 1)
    response = reply()
    fn = {"name": "check_availability", "arguments": '{"limit":1}'}
    response.choices[0].message.tool_calls = [
        Mock(model_dump=Mock(return_value={"type": "function", "id": "a", "function": fn}))]
    create.side_effect = [response, failure(429, "requests per minute"), reply()]
    row, = runner.run(cases, "live", 1, {}, tmp_path / "roles.jsonl", limits)
    assert row["requests"] == 3 and row["retries"] == 1
    assert row["observed"]["provider_requests"] == {"scheduling": 1, "coverage": 2}
    assert row["observed"]["model_steps"] == {"scheduling": 1, "coverage": 1}
    assert [len(call.kwargs["tools"]) for call in create.call_args_list] == [8, 2, 2]
    with usage.ledger() as db:
        assert db.execute("SELECT requests,spent FROM balance").fetchone() == (3, Decimal(".000085"))


def test_live_disabled(create: Mock, tmp_path: Path) -> None:
    """Explicit activation and every bound are mandatory."""
    cases = runner.select("dev", None, ["ADV-007"], None)
    path = tmp_path / "disabled.jsonl"
    with pytest.raises(ValueError):
        runner.run(cases, "live", 1, {}, path)
    for limits in (Limits("main", Decimal(".01"), 1, 600, 2),
                   Limits("small", Decimal(".5"), 1, 600, 1)):
        with pytest.raises(ValueError):
            runner.run(cases, "live", 2, {}, path, limits)
    assert runner.run(cases, "fixtures", 1, {}, path)[0]["status"] == "fixture_valid"
    create.assert_not_called()


def test_mock_live_resume(create: Mock, tmp_path: Path) -> None:
    """Two fresh schemas share application spend and recovery never replays paid work."""
    cases = runner.select("dev", None, ["ADV-007"], None)
    path = tmp_path / "paid.jsonl"
    limits = Limits("main", Decimal(".5"), 4, 200, 2)
    create.side_effect = [reply(SMALL), failure(429, "requests per minute"), reply(), reply()]
    llm.complete([], SMALL, "application")
    rows = runner.run(cases, "live", 2, {}, path, limits)
    assert [r["status"] for r in rows] == ["scored", "scored"]
    assert [(r["requests"], r["retries"]) for r in rows] == [(2, 1), (1, 0)]
    assert all(r["model"] == MAIN and r["tokens"] == {"input": 100, "output": 10}
               and Decimal(r["cost_usd"]) == Decimal(".0000425")
               and r["provider_ms"] <= r["total_ms"] + 1 and r["fixture_ms"] > 0 for r in rows)
    assert create.call_args.kwargs["max_completion_tokens"] == 200
    with usage.ledger() as db:
        assert db.execute("SELECT spent,requests FROM balance").fetchone() == (Decimal(".0001989"), 4)
    assert runner.run(cases, "live", 2, {}, path, limits) == rows
    with pytest.raises(RuntimeError, match="Incompatible"):
        runner.run(cases, "live", 2, {}, path, Limits("main", Decimal(".6"), 4, 200, 2))
    path.write_bytes(path.read_bytes().splitlines(keepends=True)[0])
    with pytest.raises(RuntimeError, match="already claimed"):
        runner.run(cases, "live", 2, {}, path, limits)
    assert create.call_count == 4 and usage.active.get() is None


def test_interrupted_provider(create: Mock, tmp_path: Path) -> None:
    """A crash after dispatch leaves both the claim and the outstanding hold intact."""
    cases = runner.select("dev", None, ["ADV-007"], None)
    path = tmp_path / "crash.jsonl"
    limits = Limits("small", Decimal(".5"), 3, 200, 2)
    create.side_effect = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        runner.run(cases, "live", 2, {}, path, limits)
    with pytest.raises(RuntimeError, match="already claimed"):
        runner.run(cases, "live", 2, {}, path, limits)
    assert create.call_count == 1 and usage.active.get() is None
    with usage.ledger() as db:
        assert db.execute("SELECT status FROM attempts").fetchone() == ("pending",)


def test_accounting_outage(create: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unavailable ledger must stop dispatch without a fallback."""
    monkeypatch.setattr(usage, "connect", Mock(side_effect=ConnectionError()))
    with pytest.raises(ConnectionError):
        llm.complete([], MAIN, "s")
    create.assert_not_called()


def test_campaign_stops_on_quota(create: Mock, tmp_path: Path) -> None:
    """Provider credit exhaustion stops further repetitions and automatic resumption."""
    cases = runner.select("dev", None, ["ADV-007"], None)
    path = tmp_path / "quota.jsonl"
    limits = Limits("small", Decimal(".5"), 3, 200, 2)
    create.side_effect = failure(429, "insufficient credits")
    rows = runner.run(cases, "live", 2, {}, path, limits)
    assert len(rows) == 1 and rows[0]["status"] == "infrastructure_error"
    assert rows[0]["requests"] == 1 and rows[0]["tokens"] is None
    assert runner.run(cases, "live", 2, {}, path, limits) == rows
    assert create.call_count == 1


def test_resume_between_repetitions(create: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A durable first row is skipped and only the unfinished repetition is dispatched."""
    cases = runner.select("dev", None, ["ADV-007"], None)
    path = tmp_path / "resume.jsonl"
    limits = Limits("small", Decimal(".5"), 2, 200, 2)
    create.side_effect = [reply(SMALL), reply(SMALL)]
    append = runner.append

    def interrupt(target: Path, row: dict) -> None:
        """Interrupt after the first sample is safely on disk."""
        append(target, row)
        if "repetition" in row:
            raise KeyboardInterrupt()

    with monkeypatch.context() as scoped:
        scoped.setattr(runner, "append", interrupt)
        with pytest.raises(KeyboardInterrupt):
            runner.run(cases, "live", 2, {}, path, limits)
    rows = runner.run(cases, "live", 2, {}, path, limits)
    assert [row["repetition"] for row in rows] == [1, 2]
    assert create.call_count == 2
    with usage.ledger() as db:
        assert db.execute("SELECT requests,spent FROM balance").fetchone() == (2, Decimal(".0002278"))
