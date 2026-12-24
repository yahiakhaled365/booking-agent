import asyncio
import json
import os
from time import monotonic
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from psycopg import Connection

from app import agent, llm, mcp_client, mcp_server, tools
from app.tools import operations as ops


@pytest.mark.parametrize("variable,name", [
    ("MCP_URL", "check_availability"), ("COVERAGE_MCP_URL", "check_coverage"),
])
def test_schema_and_validation(clinic: Connection, variable: str, name: str) -> None:
    """Check the advertised schema and direct MCP errors without dispatcher validation."""
    async def inspect_server() -> None:
        """Use the SDK's discovery and invocation APIs."""
        async with mcp_client.streamable_http_client(os.environ[variable]) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tool, = (await session.list_tools()).tools
                expected = next(t for t in tools.tool_schemas() if t["name"] == name)
                assert tool.name == expected["name"]
                assert tool.description == expected["description"]
                assert tool.inputSchema == expected["parameters"]
                other = next(key for key in mcp_client.ROUTES if key != name)
                refused = await session.call_tool(other, {})
                assert refused.structuredContent["error"]["code"] == "INVALID_INPUT"
                invalid = [{"limit": 0}, {"patient_id": 1}, {"date": "2026-02-30"}]
                if name == "check_coverage":
                    invalid = [{}, {"plan": "A", "specialty": "cardiology", "patient_id": 1}]
                for args in invalid:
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


@pytest.mark.parametrize("name,variable,service,args", [
    ("check_availability", "MCP_URL", "Availability", {}),
    ("check_coverage", "COVERAGE_MCP_URL", "Coverage", {"plan": "A", "specialty": "cardiology"}),
])
def test_unreachable(monkeypatch: pytest.MonkeyPatch, name: str, variable: str,
                     service: str, args: dict[str, str]) -> None:
    """Count actual connection attempts against a closed loopback port."""
    monkeypatch.setenv(variable, "http://127.0.0.1:1/mcp")
    attempts = Mock(wraps=streamable_http_client)
    monkeypatch.setattr(mcp_client, "streamable_http_client", attempts)
    start = monotonic()
    result = tools.run_tool(name, args, 1)
    print(f"Unreachable: {attempts.call_count} attempts in {monotonic() - start:.2f}s")
    assert attempts.call_count == 3
    assert result == ops.error("TOOL_UNAVAILABLE", f"{service} service unavailable.", True)


@pytest.mark.parametrize("name", ["check_availability", "check_coverage"])
@pytest.mark.parametrize("hung", [True, False])
def test_broken_transport(monkeypatch: pytest.MonkeyPatch, hung: bool, name: str) -> None:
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
    monkeypatch.setenv("COVERAGE_MCP_URL", "http://coverage:8002/mcp")
    monkeypatch.setattr(mcp_client, "streamable_http_client", transport)
    args = {"plan": "Demo Plan B", "specialty": "cardiology"} if name == "check_coverage" else {}
    start = monotonic()
    result = tools.run_tool(name, args, 1)
    elapsed = monotonic() - start
    print(f"Hung={hung}: {len(requests)} HTTP attempts in {elapsed:.2f}s")
    assert len(requests) == 3
    assert result["error"]["code"] == "TOOL_UNAVAILABLE"
    assert result["error"]["retryable"] is True
    if hung:
        assert 15 <= elapsed < 20


@pytest.mark.parametrize("coverage", [False, True])
@pytest.mark.parametrize("twice", [False, True])
def test_agent_unavailable(clinic: Connection, monkeypatch: pytest.MonkeyPatch,
                           twice: bool, coverage: bool) -> None:
    """Forward the first failure and escalate the second distinct failed search."""
    def turn(limit: int) -> llm.Message:
        """Request different limits to avoid the identical-call loop guard."""
        function = {"name": "check_availability", "arguments": json.dumps({"limit": limit})}
        if coverage:
            args = {"plan": "Demo Plan A", "specialty": "dermatology" if limit == 1 else "cardiology"}
            function = {"name": "check_coverage", "arguments": json.dumps(args)}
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


@pytest.mark.parametrize("service,wrong_host", [("coverage", "mcp:8001"), ("mcp", "coverage:8002")])
def test_wrong_host(service: str, wrong_host: str) -> None:
    """Reject the other service's hostname before processing a request."""
    async def request() -> int:
        """Send an MCP request with a mismatched Host header."""
        manager = mcp_server.make_manager(service)
        transport = httpx.ASGITransport(app=mcp_server.http_app(manager))
        async with manager.run(), httpx.AsyncClient(transport=transport) as client:
            response = await client.post(f"http://{wrong_host}/mcp", json={})
            return response.status_code

    assert asyncio.run(request()) == 421


@pytest.mark.parametrize("specialty", ["dermatology", "Dermatology", "  DERMATOLOGY\t"])
def test_coverage_routing(clinic: Connection, monkeypatch: pytest.MonkeyPatch, specialty: str) -> None:
    """Exercise real handlers and verify excluded plans use the current cash price."""
    transport = Mock(wraps=mcp_client.streamable_http_client)
    monkeypatch.setattr(mcp_client, "streamable_http_client", transport)
    args = {"plan": "Demo Plan A", "specialty": specialty}
    assert tools.run_tool("check_coverage", args, 1)["data"] == {
        "covered": True, "estimated_cost_cents": 2500, "referral_required": True,
    }
    transport.assert_called_once_with(os.environ["COVERAGE_MCP_URL"])
    for invalid in ({"specialty": "dermatolog"}, {"plan": "Unknown"}):
        result = tools.run_tool("check_coverage", {**args, **invalid}, 1)
        assert result["error"]["code"] == "COVERAGE_UNKNOWN"
    clinic.execute("UPDATE coverage_rules SET patient_cost_cents=12345 WHERE plan='Self-pay'")
    clinic.commit()
    args["plan"] = "Demo Plan B"
    assert tools.run_tool("check_coverage", args, 1)["data"] == {
        "covered": False, "estimated_cost_cents": 12345, "referral_required": False,
    }
    clinic.execute("DELETE FROM coverage_rules WHERE plan='Self-pay'")
    clinic.commit()
    for plan in ("Demo Plan B", "Unknown", ""):
        transport.reset_mock()
        result = tools.run_tool("check_coverage", {**args, "plan": plan}, 1)
        assert result["error"]["code"] == "COVERAGE_UNKNOWN"
        assert transport.call_count == 1


@pytest.mark.parametrize("name", ["check_availability", "check_coverage"])
def test_malformed_result(clinic: Connection, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Strictly reject malformed successes even when MCP initialization works."""
    bad = {"covered": True, "estimated_cost_cents": "0", "referral_required": False}
    data = bad if name == "check_coverage" else [{"slot_id": True}]
    call = AsyncMock(return_value=Mock(isError=False, structuredContent={"ok": True, "data": data}))
    monkeypatch.setattr(ClientSession, "call_tool", call)
    args = {"plan": "Demo Plan B", "specialty": "cardiology"} if name == "check_coverage" else {}
    assert tools.run_tool(name, args, 1)["error"]["code"] == "TOOL_UNAVAILABLE"
    assert call.await_count == 3
