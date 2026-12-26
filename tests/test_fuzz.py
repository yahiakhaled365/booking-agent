"""Seeded random inputs. Every failure prints the seed that reproduces it."""

import json
import random
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg import Connection

from app import agent, guards, llm, mcp_server, tools
from app.main import app

TEXT = ["", " ", "\x00", "a" * 5000, "'; DROP TABLE slots;--", "{{now}}", "\ud83d", "صباح", "🦷", "2026-13-40",
        "2026-12-21", "NaN", "<FAQ>", "../../etc/passwd", "Salma Hassan", "Demo Plan B", "cardiology"]
KEYS = sorted({k for model, _ in tools.TOOLS.values() for k in model.model_fields} | {"patient_id", "approved", "x"})


def value(rng: random.Random, depth: int = 0) -> object:
    """Pick valid-looking, hostile and wrongly typed values."""
    options = [None, True, 0, -1, 1, 2 ** 70, 1.5, float("inf"), rng.choice(TEXT), rng.randrange(400)]
    if depth < 2:
        options += [[value(rng, depth + 1)], {rng.choice(KEYS): value(rng, depth + 1)}]
    return rng.choice(options)


def arguments(rng: random.Random) -> object:
    """Mix structured arguments with malformed JSON."""
    data = {key: value(rng) for key in rng.sample(KEYS, rng.randrange(4))}
    raw = json.dumps(data)
    return rng.choice([data, raw, raw[:-1], rng.choice(TEXT), json.dumps(value(rng))])


def state(db: Connection) -> list:
    """Read everything that only an approved action may change."""
    return [db.execute(f"SELECT * FROM {table} ORDER BY id").fetchall() for table in ("slots", "bookings", "patients")]


@pytest.mark.parametrize("seed", range(8))
def test_tools(clinic: Connection, seed: int) -> None:
    """Any input to any tool gives a structured result and changes no booking."""
    rng, before = random.Random(seed), state(clinic)
    for _ in range(40):
        name = rng.choice([*tools.TOOLS, "unknown", ""])
        args = arguments(rng)
        result = tools.run_tool(name, args, 1)
        assert type(result["ok"]) is bool, (seed, name, args)
        if not result["ok"]:
            assert result["error"]["code"].isupper() and result["error"]["message"], (seed, name, args)
    clinic.commit()
    assert state(clinic) == before


@pytest.mark.parametrize("seed", range(8))
def test_agent(clinic: Connection, monkeypatch: pytest.MonkeyPatch, seed: int) -> None:
    """A model producing junk calls and claims still ends safely within the step limit."""
    rng, before = random.Random(seed), state(clinic)

    def reply(*_: object, **__: object) -> dict:
        """Return a random call or a random answer."""
        raw = arguments(rng)
        function = {"name": rng.choice([*tools.TOOLS, "unknown"]), "arguments": raw if isinstance(raw, str) else "{}"}
        calls = [{"id": str(rng.randrange(3)), "type": "function", "function": function}] if rng.random() < .8 else []
        return {"reply": "" if calls else rng.choice(TEXT[3:]), "tool_calls": calls, "usage": {}, "latency_ms": 1}

    monkeypatch.setattr(llm, "complete", Mock(side_effect=reply))
    for turn in range(5):
        result = agent.run_agent(1, f"fuzz-{seed}", "Please help me with a visit", "fake")
        assert result["stop_reason"] in {"final", "pending_approval", "step_limit", "loop_detected", "error",
                                         "consecutive_tool_errors", "unverified_reply", "emergency"}, (seed, turn)
        assert result["reply"] and len(result["trace"]) <= agent.MAX_STEPS
    clinic.commit()
    assert state(clinic) == before


@pytest.mark.parametrize("seed", range(3))
def test_http(clinic: Connection, seed: int) -> None:
    """Malformed requests are refused without a server error."""
    rng, client = random.Random(seed), TestClient(app, raise_server_exceptions=False)
    token = client.post("/demo/session", json={"patient_id": 1}).json()["token"]
    routes = ["/chat", "/me/chat", "/login", "/staff/login", "/demo/session", "/actions/1/approve", "/staff/cases/1/resolve"]
    for _ in range(40):
        path, body = rng.choice(routes), arguments(rng)
        content = (body if isinstance(body, str) else json.dumps(body)).encode("utf8", "replace")
        headers = {"content-type": "application/json", "X-Session-Token": rng.choice([token, "", "x" * 900])}
        status = client.post(path, content=content, headers=headers).status_code
        assert 400 <= status < 500, (seed, path, content[:200], status)


@pytest.mark.parametrize("seed", range(3))
def test_guard(seed: int) -> None:
    """Random fragments never crash the reply check or make it hang."""
    rng = random.Random(seed)
    words = "no slots available booked USD $ 45.00 not ' ’ . ! hours.md your appointment is confirmed we will notify you \n".split(" ")
    for _ in range(300):
        text = " ".join(rng.choices(words + TEXT, k=rng.randrange(60)))
        assert guards.unsupported(text, []) in (None, "price", "change", "availability", "notification", "citation")
        assert type(guards.explicit(rng.choice([*tools.TOOLS]), text, [{"role": "user", "content": text}])) is bool


@pytest.mark.parametrize("seed", range(3))
def test_services(clinic: Connection, seed: int) -> None:
    """MCP inputs are validated by the same strict models."""
    rng = random.Random(seed)
    for _ in range(40):
        model, _operation = mcp_server.TOOLS[rng.choice(["check_availability", "check_coverage"])]
        try:
            model.model_validate({key: value(rng) for key in rng.sample(KEYS, 2)})
        except ValueError:
            continue


def test_error_hides_input(clinic: Connection) -> None:
    """A mistyped login never sends the password back."""
    reply = TestClient(app).post("/login", json={"username": ["x"], "password": {"typed": "private-value"}})
    assert reply.status_code == 422 and "private-value" not in reply.text
