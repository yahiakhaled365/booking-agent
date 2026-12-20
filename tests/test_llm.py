import os
from collections import defaultdict, deque
from decimal import Decimal
from typing import Iterator
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import httpx2
import pytest
from openai import APIStatusError
from openai.types.chat import ChatCompletion
from psycopg import sql

from app import llm, usage
from app.db import connect
from app.seed import initialize


@pytest.fixture
def create(monkeypatch: pytest.MonkeyPatch) -> Iterator[Mock]:
    """Use a fake SDK client and a unique schema for every usage test."""
    name = "llm_test_" + uuid4().hex
    schema = sql.Identifier(name)
    monkeypatch.setenv("PGOPTIONS", f"-c search_path={name}")
    monkeypatch.setenv("LLM_BUDGET_USD", "1")
    monkeypatch.setenv("LLM_MAX_RPM_MAIN", "60")
    monkeypatch.setenv("PRICE_MAIN_IN", "1")
    monkeypatch.setenv("PRICE_MAIN_OUT", "2")
    monkeypatch.setattr(llm, "requests", defaultdict(deque))
    monkeypatch.setattr(llm.time, "sleep", Mock())
    sdk = MagicMock()
    monkeypatch.setattr(llm, "OpenAI", sdk)
    with connect() as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        assert db.execute("SELECT current_schema()").fetchone() == (name,)
        initialize(db)
        db.commit()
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
        "id": "test", "model": "fake", "object": "chat.completion", "created": 0,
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
        assert db.execute("SELECT est_cost_usd FROM llm_calls").fetchall() == [(Decimal("0.00002"),)]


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
    (400, "bad request", 1), (503, "unavailable", 4),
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
    usage.record(model, "MAIN", "a", {"prompt_tokens": 1000000, "completion_tokens": 0}, 1)
    with pytest.raises(RuntimeError, match="BUDGET_EXHAUSTED"):
        llm.complete([], model, "b")
    create.assert_not_called()
