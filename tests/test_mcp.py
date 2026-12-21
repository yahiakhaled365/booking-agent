import asyncio
import json
import os
from time import monotonic
from unittest.mock import Mock

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from psycopg import Connection

from app import agent, llm, mcp_client, tools
from app.tools import operations as ops


def test_schema_and_validation(clinic: Connection) -> None:
    """Check the advertised schema and direct MCP errors without dispatcher validation."""
    async def inspect_server() -> None:
        """Use the SDK's discovery and invocation APIs."""
        async with mcp_client.streamable_http_client(os.environ["MCP_URL"]) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tool, = (await session.list_tools()).tools
                expected = next(t for t in tools.tool_schemas() if t["name"] == "check_availability")
                assert tool.name == expected["name"]
                assert tool.description == expected["description"]
                assert tool.inputSchema == expected["parameters"]
                for args in ({"limit": 0}, {"patient_id": 1}, {"date": "2026-02-30"}):
                    reply = await session.call_tool(tool.name, args)
                    assert reply.structuredContent == ops.error(
                        "INVALID_INPUT", "Arguments do not match the tool schema."
                    )

    asyncio.run(inspect_server())


def test_matches_direct(clinic: Connection) -> None:
    """Compare a real MCP result with the original SQL operation."""
    args = {"specialty": "cardiology", "limit": 3}
    expected = ops.check_availability(clinic, ops.Availability(**args))
    assert len(expected["data"]) == 3
    assert tools.run_tool("check_availability", args, 1) == expected


def test_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Count actual connection attempts against a closed loopback port."""
    monkeypatch.setenv("MCP_URL", "http://127.0.0.1:1/mcp")
    attempts = Mock(wraps=streamable_http_client)
    monkeypatch.setattr(mcp_client, "streamable_http_client", attempts)
    start = monotonic()
    result = tools.run_tool("check_availability", {}, 1)
    print(f"Unreachable: {attempts.call_count} attempts in {monotonic() - start:.2f}s")
    assert attempts.call_count == 3
    assert result == ops.error("TOOL_UNAVAILABLE", "Availability service unavailable.", True)


@pytest.mark.parametrize("hung", [True, False])
def test_broken_transport(monkeypatch: pytest.MonkeyPatch, hung: bool) -> None:
    """Count HTTP attempts when initialization hangs or returns invalid JSON."""
    requests = []

    async def broken(request: httpx.Request) -> httpx.Response:
        """Simulate a stalled peer or an invalid protocol response."""
        requests.append(request)
        if hung:
            await asyncio.sleep(60)
        return httpx.Response(200, headers={"content-type": "application/json"}, text="bad")

    def transport(url: str) -> object:
        """Use the real SDK with a deliberately broken HTTP transport."""
        client = httpx.AsyncClient(transport=httpx.MockTransport(broken))
        return streamable_http_client(url, http_client=client)

    monkeypatch.setenv("MCP_URL", "http://mcp:8001/mcp")
    monkeypatch.setattr(mcp_client, "streamable_http_client", transport)
    start = monotonic()
    result = tools.run_tool("check_availability", {}, 1)
    elapsed = monotonic() - start
    print(f"Hung={hung}: {len(requests)} HTTP attempts in {elapsed:.2f}s")
    assert len(requests) == 3
    assert result["error"]["code"] == "TOOL_UNAVAILABLE"
    assert result["error"]["retryable"] is True
    if hung:
        assert 15 <= elapsed < 20


@pytest.mark.parametrize("twice", [False, True])
def test_agent_unavailable(clinic: Connection, monkeypatch: pytest.MonkeyPatch, twice: bool) -> None:
    """Forward the first failure and escalate the second distinct failed search."""
    def turn(limit: int) -> llm.Message:
        """Request different limits to avoid the identical-call loop guard."""
        function = {"name": "check_availability", "arguments": json.dumps({"limit": limit})}
        calls = [{"type": "function", "id": str(limit), "function": function}] if limit else []
        return {"reply": "" if calls else "Unavailable", "usage": {}, "latency_ms": 1, "tool_calls": calls}

    fake = Mock(side_effect=[turn(1), turn(2 if twice else 0)])
    monkeypatch.setattr(agent, "history", {})
    monkeypatch.setattr(llm, "complete", fake)
    monkeypatch.setattr(mcp_client, "streamable_http_client", Mock(side_effect=ConnectionError))
    result = agent.run_agent(1, "test", "Find a slot", "fake")
    last = fake.call_args.args[0][-1]
    assert last["role"] == "tool"
    assert json.loads(last["content"])["error"]["code"] == "TOOL_UNAVAILABLE"
    assert result["escalated"] == twice
    if twice:
        assert clinic.execute("SELECT reason FROM escalations").fetchall() == [("consecutive_tool_errors",)]
