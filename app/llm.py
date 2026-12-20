import os
import re
import time
from collections import defaultdict, deque
from email.utils import parsedate_to_datetime
from threading import Lock
from typing import Any

from openai import APIStatusError, OpenAI

from app import usage
from app.tools import tool_schemas

Message = dict[str, Any]
requests: dict[str, deque[float]] = defaultdict(deque)
rate_lock = Lock()


def chat_tools() -> list[Message]:
    """Keep provider-specific wrappers outside the booking tools."""
    return [{"type": "function", "function": schema} for schema in tool_schemas()]


def wait_for_turn(model: str, rpm: int) -> None:
    """Reserve one request in a rolling minute without blocking other models."""
    if rpm < 1:
        raise ValueError("Invalid RPM limit")
    while True:
        with rate_lock:
            now = time.monotonic()
            times = requests[model]
            while times and times[0] <= now - 60:
                times.popleft()
            if len(times) < rpm:
                times.append(now)
                return
            delay = times[0] + 60 - now
        time.sleep(delay)


def retry_limit(exc: APIStatusError, model: str) -> int:
    """Distinguish temporary throttling from a depleted quota."""
    if 500 <= exc.status_code < 600:
        return 3
    if exc.status_code != 429:
        return 0
    detail = re.sub(r"[_/-]", " ", f"{exc.body} {exc.message}".lower())
    if re.search(r"daily|per day|tokens? day|\btpd\b|\brpd\b|tokens? quota|quota of tokens?|quota.*tokens? exhausted", detail):
        raise RuntimeError(f"QUOTA_EXHAUSTED: Daily or token quota reached for {model}.") from None
    if re.search(r"per min|minute|\brpm\b|\btpm\b", detail):
        return 3
    return 2


def retry_delay(exc: APIStatusError, attempt: int) -> float:
    """Respect both seconds and HTTP dates in Retry-After."""
    value = exc.response.headers.get("Retry-After", "0")
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            seconds = 0
    return max(2 ** attempt, seconds)


def request(client: OpenAI, tier: str, params: Message) -> tuple[Any, int]:
    """Apply rate and budget checks to each attempt, including retries."""
    model = params["model"]
    rpm = int(os.environ[f"LLM_MAX_RPM_{tier}"])
    attempt = 0
    while True:
        wait_for_turn(model, rpm)
        usage.check_budget()
        start = time.monotonic()
        try:
            response = client.chat.completions.create(**params)
            return response, round((time.monotonic() - start) * 1000)
        except APIStatusError as exc:
            if attempt >= retry_limit(exc, model):
                raise RuntimeError(f"LLM_ERROR: {model} returned HTTP {exc.status_code}.") from None
            time.sleep(retry_delay(exc, attempt))
            attempt += 1


def token_counts(counts: Any) -> dict[str, int]:
    """Read optional token breakdowns without double counting them."""
    return {
        "prompt_tokens": counts.prompt_tokens,
        "completion_tokens": counts.completion_tokens,
        "total_tokens": counts.total_tokens,
        "cached_tokens": getattr(counts.prompt_tokens_details, "cached_tokens", 0) or 0,
        "reasoning_tokens": getattr(counts.completion_tokens_details, "reasoning_tokens", 0) or 0,
    }


def complete(messages: list[Message], model: str, session_id: str) -> Message:
    """Return a single Chat Completions response with measured usage."""
    tiers = {os.environ["MODEL_MAIN"]: "MAIN", os.environ["MODEL_SMALL"]: "SMALL"}
    tier = tiers[model]
    effort = os.environ["LLM_REASONING_EFFORT"]
    if effort not in ("low", "medium", "high") and not (tier == "SMALL" and effort == "none"):
        raise RuntimeError(f"Unsupported reasoning effort for {model}.")
    params = dict(
        model=model, messages=messages, tools=chat_tools(), parallel_tool_calls=False,
        max_completion_tokens=int(os.environ["LLM_MAX_OUTPUT_TOKENS"]),
        reasoning_effort=effort, temperature=0,
    )
    with OpenAI(api_key=os.environ["LLM_API_KEY"], base_url=os.environ["LLM_BASE_URL"],
                max_retries=0) as client:
        response, ms = request(client, tier, params)
    counts = token_counts(response.usage)
    usage.record(model, tier, session_id, counts, ms)
    message = response.choices[0].message
    calls = [call.model_dump(include={"id", "type", "function"}) for call in message.tool_calls or []]
    return {"reply": message.content or "", "tool_calls": calls, "usage": counts, "latency_ms": ms}
