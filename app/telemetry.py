"""Small, opt-in observation boundary. Never serialize application payloads."""

import logging
import os
import re
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from functools import wraps
from threading import Thread
from urllib.request import urlopen
from typing import Any, Callable, Iterator

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, start_http_server

registry = CollectorRegistry()
health = Gauge("clinic_mcp_ready", "Internal health probe", ["service"], registry=registry)
retries = Counter("clinic_retries", "Provider retry attempts", ["traffic", "model"], registry=registry)
decisions = Counter("clinic_decisions", "Human decisions and expiry", ["traffic", "status"], registry=registry)
stops = Counter("clinic_stops", "Agent stop reasons", ["traffic", "reason"], registry=registry)
provider_time = Histogram("clinic_provider_seconds", "Provider wire time", ["traffic", "model"],
                          buckets=(.1, .5, 1, 2, 5, 10, 20, 40, 80), registry=registry)
traffic = ContextVar("traffic", default="application")
current = ContextVar[dict[str, Any] | None]("attributes", default=None)
tracer: Any = None
logger: Any = None
propagation = TraceContextTextMapPropagator()
LABELS = ["traffic", "operation", "target", "outcome"]
events = Counter("clinic_events", "Completed operations", LABELS, registry=registry)
duration = Histogram("clinic_duration_seconds", "Elapsed wall time", LABELS[:3],
                     buckets=(.01, .05, .1, .25, .5, 1, 2, 5, 10, 15, 30, 60, 120), registry=registry)
tokens = Counter("clinic_tokens", "Settled tokens", ["traffic", "model", "direction"], registry=registry)
cost = Counter("clinic_cost_usd", "Settled estimate", ["traffic", "model"], registry=registry)
budget = Gauge("clinic_budget_usd", "Shared ledger", ["part"], registry=registry)
steps = Histogram("clinic_steps", "Agent steps", ["traffic", "architecture"],
                  buckets=range(10), registry=registry)
OPERATIONS = {"simulation_session", "shadow_session", "agent", "orchestrator", "routing", "step", "handoff", "dispatch", "tool",
              "proposal_validation", "proposal", "validation", "execution", "decision",
              "provider", "llm", "guard", "mcp_client", "mcp_server", "http", "escalation"}
ROLES = {"single", "policy", "coverage", "scheduling"}
STOPS = {"final", "error", "emergency", "clarification", "step_limit", "loop_detected",
         "coverage_unknown", "consecutive_tool_errors", "pending_approval", "unverified_reply"}
ERRORS = {"TIMEOUT", "TOOL_UNAVAILABLE", "INVALID_INPUT", "DB_UNAVAILABLE", "NOT_FOUND",
          "ALREADY_DECIDED", "NOT_OWNER", "TOOL_FORBIDDEN", "APPROVAL_REQUIRED", "EXPIRED",
          "SLOT_TAKEN", "REFERRAL_REQUIRED", "COVERAGE_UNKNOWN", "COST_CHANGED",
          "REAPPROVAL_REQUIRED", "ACCOUNTING_UNCERTAIN", "QUOTA_EXHAUSTED",
          "LLM_ERROR", "BUDGET_EXHAUSTED", "ACCOUNTING_PENDING", "CAMPAIGN_EXHAUSTED"}


def redact(record: logging.LogRecord) -> bool:
    """Keep severity only on unstructured framework messages, including exception paths."""
    record.msg, record.args = "Service diagnostic", ()
    record.exc_info = record.exc_text = record.stack_info = None
    return True


def protect_logs() -> None:
    """Sanitize the actual handlers used by Uvicorn and library loggers."""
    root = logging.getLogger()
    if not root.handlers:
        root.addHandler(logging.StreamHandler())
    for name in ("", "uvicorn", "uvicorn.access", "uvicorn.error"):
        for handler in logging.getLogger(name).handlers:
            handler.addFilter(redact)
    logging.getLogger("uvicorn.access").disabled = True


def configure(service: str, port: int = 9100) -> None:
    """Startup diagnostics must never prevent application startup."""
    if os.getenv("MONITORING") == "1" and tracer is None:
        with suppress(Exception):
            start(service, port)


def start(service: str, port: int = 9100) -> None:
    """Start bounded background exporters independently from business operations."""
    global tracer, logger
    protect_logs()
    revision = os.getenv("APP_REVISION", "")
    resource = Resource({"service.name": service, "service.version":
                         revision if re.fullmatch("[0-9a-f]{7,40}", revision) else "local"})
    batch = dict(max_queue_size=512, max_export_batch_size=64, schedule_delay_millis=1000)
    with suppress(Exception):
        provider = TracerProvider(resource=resource)
        exporter = OTLPSpanExporter(endpoint="http://tempo:4318/v1/traces", timeout=2)
        provider.add_span_processor(BatchSpanProcessor(exporter, **batch))
        tracer = provider.get_tracer("clinic")
    with suppress(Exception):
        logs = LoggerProvider(resource=resource)
        sink = OTLPLogExporter(endpoint="http://loki:3100/otlp/v1/logs", timeout=2)
        logs.add_log_record_processor(BatchLogRecordProcessor(sink, **batch))
        logger = logs.get_logger("clinic")
    with suppress(Exception):
        start_http_server(port, registry=registry)
        if service == "api":
            Thread(target=sample_services, daemon=True).start()


def sample_services() -> None:
    """Sample the durable balance outside request transactions."""
    from app import usage

    while True:
        for service, port in (("mcp", 8001), ("coverage", 8002)):
            try:
                with urlopen(f"http://{service}:{port}/health", timeout=2) as reply:
                    health.labels(service).set(int(reply.status == 200))
            except Exception:
                health.labels(service).set(0)
        try:
            with usage.ledger() as db:
                stored, spent, held = db.execute("SELECT ceiling,spent,held FROM balance").fetchone()
                limit = min(stored, usage.ceiling())
            for part, value in (("remaining", limit-spent-held), ("ceiling", limit), ("held", held)):
                budget.labels(part).set(float(value))
        except Exception:
            budget.clear()
        time.sleep(15)


def target(value: Any) -> str:
    """Collapse unknown identifiers before creating labels or spans."""
    from app import tools, usage

    if isinstance(value, str) and (value in tools.TOOLS or value in usage.PRICES or value in ROLES
                                   or value in ("multi", "mcp", "api")):
        return value
    return "other"


def headers() -> dict[str, str]:
    """Forward only traceparent and a trusted traffic class to internal MCP services."""
    carrier: dict[str, str] = {}
    with suppress(Exception):
        propagation.inject(carrier)
    carrier.pop("tracestate", None)
    if "traceparent" in carrier:
        carrier["x-traffic"] = traffic.get() if traffic.get() in ("evaluation", "simulation") else "application"
    return carrier


def settled(model: str, incoming: int, outgoing: int, usd: float) -> None:
    """Count only successfully committed settlements, once per attempt."""
    with suppress(Exception):
        fields = current.get()
        if fields is None:
            return
        fields.update(input_tokens=incoming, output_tokens=outgoing, cost_usd=usd)
        labels = (fields["traffic"], target(model))
        tokens.labels(*labels, "input").inc(incoming)
        tokens.labels(*labels, "output").inc(outgoing)
        cost.labels(*labels).inc(usd)


def outcome(fields: dict[str, Any], result: Any) -> None:
    """Keep metric failures independent of business outcomes."""
    if fields:
        with suppress(Exception):
            classify(fields, result)


def classify(fields: dict[str, Any], result: Any) -> None:
    """Extract fixed result codes without copying replies, messages or arguments."""
    if getattr(result, "error_code", None):
        fields["error"] = result.error_code
    if not isinstance(result, dict):
        return
    if result.get("ok") is False:
        fields["error"] = result.get("error", {}).get("code", "other")
    if "stop_reason" in result:
        stop = result["stop_reason"]
        fields["stop"] = stop if stop in STOPS else "other"
        if stop == "error":
            fields["error"] = result.get("reply", "").partition(":")[0]
    if fields["operation"] == "agent":
        stops.labels(fields["traffic"], fields["stop"]).inc()
        fields["steps"] = len(result.get("trace", []))
        steps.labels(fields["traffic"], fields["target"]).observe(fields["steps"])


def publish(span: trace.Span | None, fields: dict[str, Any], seconds: float) -> None:
    """Emit only controlled operation fields. Trace IDs remain log metadata."""
    fields = {k: v for k, v in fields.items() if k in {
        "traffic", "operation", "target", "outcome", "error", "model", "prompt", "status",
        "steps", "stop", "retry", "decision", "specialist", "previous", "provider_ms",
        "input_tokens", "output_tokens", "cost_usd"}}
    if "error" in fields:
        if fields["error"] not in ERRORS:
            fields["error"] = "other"
        fields["outcome"] = "error"
    if fields.get("decision") in ("approved", "rejected", "expired"):
        decisions.labels(fields["traffic"], fields["decision"]).inc()
    if fields.get("retry", 0):
        retries.labels(fields["traffic"], fields["target"]).inc()
    if "provider_ms" in fields:
        provider_time.labels(fields["traffic"], fields["target"]).observe(fields["provider_ms"]/1000)
    labels = (fields["traffic"], fields["operation"], fields["target"])
    events.labels(*labels, fields["outcome"]).inc()
    duration.labels(*labels).observe(seconds)
    if span:
        span.set_attributes(fields)
        if "error" in fields:
            span.set_status(trace.StatusCode.ERROR)
    if logger:
        fields["duration_ms"] = round(seconds * 1000, 2)
        logger.emit(body=fields["operation"], attributes=fields)


@contextmanager
def node(operation: str, subject: str = "api", *, parent: Any = None,
         retry: int = 0) -> Iterator[dict[str, Any]]:
    """Scope one operation without recording exceptions or changing their propagation."""
    if tracer is None:
        yield {}
        return
    source = traffic.get()
    if source not in ("application", "simulation", "evaluation"):
        source = "other"
    operation = operation if operation in OPERATIONS else "other"
    fields = dict(operation=operation, target=target(subject), outcome="ok", traffic=source)
    if operation == "provider":
        fields["retry"] = retry
    token = current.set(fields)
    start = time.perf_counter()
    span = None
    with suppress(Exception):
        span = tracer.start_span(operation, context=parent)
    try:
        with trace.use_span(span or trace.INVALID_SPAN, record_exception=False, set_status_on_exception=False):
            try:
                yield fields
            except BaseException:
                fields["error"] = "other"
                raise
            finally:
                with suppress(Exception):
                    publish(span, fields, time.perf_counter() - start)
    finally:
        current.reset(token)
        if span:
            with suppress(Exception):
                span.end()


def observe(operation: str, key: str = "") -> Callable:
    """Wrap synchronous boundaries while preserving signatures used by the evaluator."""
    def decorate(function: Callable) -> Callable:
        """Bind the stable operation name once."""
        @wraps(function)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            """Record results independently of application control flow."""
            subject = kwargs.get(key, args[0] if args else "") if key else "api"
            with node(operation, subject) as fields:
                result = function(*args, **kwargs)
                outcome(fields, result)
                return result
        return wrapped
    return decorate


class Requests:
    """ASGI boundary that ignores URLs, arbitrary headers and request bodies."""

    def __init__(self, app: Callable, service: str = "api") -> None:
        """Name the process independently from request input."""
        self.app, self.service = app, service

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        """Accept a remote parent only on the internal MCP transport."""
        if scope["type"] != "http" or scope["path"] == "/health" or tracer is None:
            return await self.app(scope, receive, send)
        parent = None
        source = traffic.get()
        if self.service != "api":
            raw = dict(scope["headers"])
            value = raw.get(b"traceparent", b"").decode("ascii", "ignore")
            with suppress(Exception):
                parent = propagation.extract({"traceparent": value})
            source = raw.get(b"x-traffic", b"").decode("ascii", "ignore") or source
        token = traffic.set(source if source in ("evaluation", "simulation") else "application")
        try:
            with node("http", self.service, parent=parent) as fields:
                async def status(message: dict) -> None:
                    """Record a status class only."""
                    if message["type"] == "http.response.start":
                        fields["status"] = message["status"] // 100
                        if fields["status"] >= 4:
                            fields["error"] = "other"
                    await send(message)
                await self.app(scope, receive, status)
        finally:
            traffic.reset(token)
