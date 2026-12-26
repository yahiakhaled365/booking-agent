import os
import re
import time
from collections import defaultdict, deque
from contextvars import ContextVar
from email.utils import parsedate_to_datetime
from threading import Lock
from typing import Any

from openai import APIStatusError, DefaultHttpxClient, OpenAI

from app import specialists, usage, telemetry
from app.tools import tool_schemas

Message = dict[str, Any]
# An hourly provider limit can ask for almost an hour. No patient waits that long.
MAX_WAIT_SECONDS = 90
requests: dict[str, deque[float]] = defaultdict(deque)
rate_lock = Lock()
current_step: ContextVar[Message | None] = ContextVar("current_step", default=None)


def chat_tools() -> list[Message]:
    """Keep provider-specific wrappers outside the booking tools."""
    step = current_step.get()
    allowed = specialists.TOOLS[step["specialist"]] if step and step["specialist"] != "single" else None
    return [{"type": "function", "function": schema} for schema in tool_schemas()
            if allowed is None or schema["name"] in allowed]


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
    if exc.status_code != 429:
        return 0
    detail = re.sub(r"[_/-]", " ", f"{exc.body} {exc.message}".lower())
    if re.search(r"insufficient|credit|billing|exhausted|daily|per day|tokens? day|\btpd\b|\brpd\b|tokens? quota|quota of tokens?|quota.*tokens? exhausted", detail):
        raise RuntimeError(f"QUOTA_EXHAUSTED: Provider quota reached for {model}.") from None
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


def dispatch(client: OpenAI, params: Message, attempt: int) -> tuple[Any, int]:
    """Keep a durable hold even if the process dies during the HTTP call."""
    start = time.monotonic()
    try:
        response = client.chat.completions.create(**params)
    except Exception as exc:
        ms = round((time.monotonic() - start) * 1000)
        rejected = isinstance(exc, APIStatusError) and exc.status_code in (400, 401, 402, 403, 404, 422, 429)
        usage.finish(attempt, ms, "rejected" if rejected else "uncertain")
        raise
    ms = round((time.monotonic() - start) * 1000)
    counts = getattr(response, "usage", None)
    prompt = getattr(counts, "prompt_tokens", None)
    output = getattr(counts, "completion_tokens", None)
    total = getattr(counts, "total_tokens", None)
    valid = type(prompt) is int and type(output) is int and total in (None, prompt + output)
    usage.finish(attempt, ms, "settled" if valid else "uncertain",
                 getattr(response, "model", None), prompt, output)
    return response, ms


def request(client: OpenAI, tier: str, params: Message) -> tuple[Any, int]:
    """Reserve independently for each attempt, including rejected throttled requests."""
    model = params["model"]
    rpm = int(os.environ[f"LLM_MAX_RPM_{tier}"])
    retry = 0
    while True:
        wait_for_turn(model, rpm)
        attempt = usage.reserve(model, tier, params["max_completion_tokens"], retry)
        step = current_step.get()
        if step is not None:
            step["provider_requests"] += 1
        try:
            with telemetry.node("provider", model, retry=retry):
                return dispatch(client, params, attempt)
        except APIStatusError as exc:
            if retry >= retry_limit(exc, model):
                raise RuntimeError(f"LLM_ERROR: {model} returned HTTP {exc.status_code}.") from None
            delay = retry_delay(exc, retry)
            if delay > MAX_WAIT_SECONDS:
                raise RuntimeError(f"RATE_LIMITED: {model} asked for a {delay:.0f} second wait.") from None
            time.sleep(delay)
            retry += 1


def token_counts(counts: Any) -> dict[str, int]:
    """Keep only reported breakdowns without billing them separately."""
    values = {
        "prompt_tokens": counts.prompt_tokens,
        "completion_tokens": counts.completion_tokens,
        "total_tokens": getattr(counts, "total_tokens", None),
        "cached_tokens": getattr(getattr(counts, "prompt_tokens_details", None), "cached_tokens", None),
        "reasoning_tokens": getattr(getattr(counts, "completion_tokens_details", None), "reasoning_tokens", None),
    }
    return {key: value for key, value in values.items() if value is not None}


def complete(messages: list[Message], model: str, session_id: str, use_tools: bool = True) -> Message:
    """Return a single Chat Completions response with measured usage."""
    tiers = {os.environ["MODEL_MAIN"]: "MAIN", os.environ["MODEL_SMALL"]: "SMALL"}
    if model not in tiers:
        raise RuntimeError("Unknown model")
    tier = tiers[model]
    sample = usage.active.get()
    effort = os.environ["LLM_REASONING_EFFORT"]
    if effort not in ("low", "medium", "high") and not (tier == "SMALL" and effort == "none"):
        raise RuntimeError(f"Unsupported reasoning effort for {model}.")
    params = dict(
        model=model, messages=messages,
        max_completion_tokens=sample.output if sample else int(os.environ["LLM_MAX_OUTPUT_TOKENS"]),
        reasoning_effort=effort, temperature=0,
    )
    if use_tools:
        params.update(tools=chat_tools(), parallel_tool_calls=False)
    # A redirected POST would bypass the per-attempt reservation.
    with (DefaultHttpxClient(follow_redirects=False) as http,
          OpenAI(api_key=os.environ["LLM_API_KEY"], base_url=os.environ["LLM_BASE_URL"],
                 http_client=http, max_retries=0) as client):
        with telemetry.node("llm", model):
            response, ms = request(client, tier, params)
    counts = token_counts(response.usage)
    message = response.choices[0].message
    calls = [call.model_dump(include={"id", "type", "function"}) for call in message.tool_calls or []]
    return {"reply": message.content or "", "tool_calls": calls, "usage": counts, "latency_ms": ms}
