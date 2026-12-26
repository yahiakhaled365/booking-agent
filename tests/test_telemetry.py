"""Offline trace and privacy checks, with no external exporter."""

import asyncio
import logging
from io import StringIO
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import generate_latest
from psycopg import Connection

from app import agent, llm, telemetry as t, tools
from app.main import app

SECRET = "Synthetic-Name-Secret-4466"


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> InMemorySpanExporter:
    """Attach only a process-local tracer and simulated log sink."""
    provider = TracerProvider()
    sink = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(sink))
    monkeypatch.setattr(t, "tracer", provider.get_tracer("test"))
    monkeypatch.setattr(t, "logger", Mock())
    return sink


@pytest.mark.parametrize("architecture", ["single", "multi"])
def test_hierarchy(clinic: Connection, spans: InMemorySpanExporter,
                   monkeypatch: pytest.MonkeyPatch, architecture: str) -> None:
    """Check actual portal, agent and tool nesting with synthetic private data."""
    monkeypatch.setattr(agent, "ARCHITECTURE", architecture)
    call = {"id": SECRET, "function": {"name": "get_my_bookings", "arguments": "{}"}}
    answers = [{"reply": SECRET, "tool_calls": calls, "usage": {}, "latency_ms": 1}
               for calls in ([call], [])]
    monkeypatch.setattr(llm, "complete", Mock(side_effect=answers))
    client = TestClient(app)
    login = client.post("/demo/session", json={"patient_id": 1}).json()
    response = client.post("/chat", headers={"X-Session-Token": login["token"]},
                           json={"patient_id": 1, "session_id": login["session_id"],
                                 "message": "Show my bookings " + SECRET})
    assert response.json()["reply"] == SECRET
    items = spans.get_finished_spans()
    names = {s.name: s for s in items}
    for child, parent in (("agent", "http"), ("orchestrator", "agent"), ("step", "orchestrator"),
                          ("dispatch", "step"), ("tool", "dispatch")):
        parents = {s.context.span_id: s.name for s in items}
        for span in (s for s in items if s.name == child):
            assert parents[span.parent.span_id] == parent
        assert child in names
    assert names["agent"].attributes["steps"] == 2
    assert names["agent"].attributes["target"] == architecture
    evidence = str([s.to_json() for s in items]) + str(t.logger.mock_calls)
    assert SECRET not in evidence and login["token"] not in evidence


def test_propagation(spans: InMemorySpanExporter) -> None:
    """Check that each internal transport continues only approved context."""
    async def endpoint(*args: object) -> None:
        """Record one service operation."""
        with t.node("mcp_server"):
            pass

    with t.node("mcp_client"):
        headers = t.headers()
        assert set(headers) == {"traceparent", "x-traffic"}
        headers.update(authorization=SECRET, baggage=SECRET)
        scope = {"type": "http", "path": "/mcp", "headers":
                 [(k.encode(), v.encode()) for k, v in headers.items()]}
        asyncio.run(t.Requests(endpoint, "coverage")(scope, endpoint, endpoint))
    server, http, client = spans.get_finished_spans()
    assert server.parent.span_id == http.context.span_id
    assert http.parent.span_id == client.context.span_id
    assert server.context.trace_id == client.context.trace_id


def test_private_failures(spans: InMemorySpanExporter) -> None:
    """Discard raw errors, caller-supplied tool names and framework exception data."""
    with pytest.raises(ValueError, match=SECRET):
        with t.node("dispatch", SECRET):
            raise ValueError(SECRET)
    assert not tools.run_tool(SECRET, {"patient_id": SECRET}, 1)["ok"]
    for item in spans.get_finished_spans():
        assert item.attributes["target"] == "other" and not item.events
        assert item.status.is_ok is False and SECRET not in item.to_json()
    assert SECRET not in str(t.logger.mock_calls)
    assert SECRET.encode() not in generate_latest(t.registry)
    record = logging.makeLogRecord(dict(msg="%s", args=(SECRET,), exc_text=SECRET, stack_info=SECRET))
    assert t.redact(record) and SECRET not in logging.Formatter().format(record)


def test_export_failure(clinic: Connection, spans: InMemorySpanExporter,
                        monkeypatch: pytest.MonkeyPatch) -> None:
    """Failed exporters and metrics must preserve successes and business errors."""
    t.logger.emit.side_effect = ConnectionError(SECRET)
    assert tools.run_tool("get_my_bookings", {}, 1)["ok"]
    monkeypatch.setattr(t.tracer, "start_span", Mock(side_effect=RuntimeError(SECRET)))
    monkeypatch.setattr(t, "publish", Mock(side_effect=RuntimeError(SECRET)))
    assert tools.run_tool("get_my_bookings", {}, 1)["ok"]
    assert tools.run_tool("book_slot", {"slot_id": 1}, 1)["error"]["code"] == "APPROVAL_REQUIRED"
    assert t.current.get() is None


def test_source_isolation(spans: InMemorySpanExporter) -> None:
    """Keep application, evaluation and simulation populations separate."""
    for source in ("application", "evaluation", "simulation"):
        token = t.traffic.set(source)
        try:
            with t.node("tool", "check_coverage"):
                pass
        finally:
            t.traffic.reset(token)
        labels = dict(traffic=source, operation="tool", target="check_coverage", outcome="ok")
        assert t.registry.get_sample_value("clinic_events_total", labels) >= 1
    assert [s.attributes["traffic"] for s in spans.get_finished_spans()] == [
        "application", "evaluation", "simulation"]


def test_framework_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real logging handlers strip exception payloads and disable access lines."""
    stream = StringIO()
    loggers = {key: logging.Logger(key) for key in ("", "uvicorn", "uvicorn.access", "uvicorn.error")}
    for item in loggers.values():
        item.addHandler(logging.StreamHandler(stream))
    with monkeypatch.context() as patch:
        patch.setattr(logging, "getLogger", lambda name="": loggers[name])
        t.protect_logs()
    for item in loggers.values():
        try:
            raise RuntimeError(SECRET)
        except RuntimeError:
            item.exception("Authorization %s", SECRET)
    assert stream.getvalue().splitlines() == ["Service diagnostic"] * 3


def test_attribute_boundary(spans: InMemorySpanExporter) -> None:
    """Drop unapproved metadata and any unrecognized operation or error."""
    with t.node(SECRET, SECRET) as fields:
        fields.update(error=SECRET, patient=SECRET, sql=SECRET, message=SECRET, authorization=SECRET)
    item, = spans.get_finished_spans()
    assert item.name == "other"
    assert SECRET not in item.to_json() + str(t.logger.mock_calls)
    assert SECRET.encode() not in generate_latest(t.registry)


def test_startup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unavailable exporter cannot prevent startup."""
    monkeypatch.setattr(t, "tracer", None)
    monkeypatch.setenv("MONITORING", "1")
    start = Mock(side_effect=OSError(SECRET))
    monkeypatch.setattr(t, "start", start)
    t.configure("api")
    start.assert_called_once_with("api", 9100)
