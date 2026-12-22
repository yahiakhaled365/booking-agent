import asyncio
import os
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from pydantic import Field, TypeAdapter

from app.tools.operations import Result, ToolInput, error

TIMEOUT_SECONDS = 5


class Slot(ToolInput):
    slot_id: int = Field(gt=0)
    doctor_name: str
    specialty: str
    start_time: str


class Price(ToolInput):
    covered: bool
    estimated_cost_cents: int = Field(ge=0)
    referral_required: bool


class Failure(ToolInput):
    code: str
    message: str
    retryable: bool


ROUTES = {
    "check_availability": ("MCP_URL", "Availability", TypeAdapter(list[Slot])),
    "check_coverage": ("COVERAGE_MCP_URL", "Coverage", TypeAdapter(Price)),
}


async def exchange(name: str, arguments: dict[str, Any]) -> Result:
    """Bound initialization, invocation and shutdown by one deadline."""
    variable, _, adapter = ROUTES[name]
    async with asyncio.timeout(TIMEOUT_SECONDS):
        async with streamable_http_client(os.environ[variable]) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                response = await session.call_tool(name, arguments)
    result = response.structuredContent
    if not response.isError and result:
        if result.get("ok") is True and set(result) == {"ok", "data"}:
            adapter.validate_python(result["data"], strict=True)
            return result
        if result.get("ok") is False and set(result) == {"ok", "error"}:
            failure = Failure.model_validate(result["error"])
            retry = failure.retryable and failure.code in ("DB_UNAVAILABLE", "TIMEOUT")
            return error(failure.code, failure.message, retry)
    raise ValueError("Invalid MCP response")


def request(name: str, arguments: dict[str, Any]) -> Result:
    """Make one attempt and leave retries to the dispatcher."""
    try:
        return asyncio.run(exchange(name, arguments))
    except Exception:
        _, service, _ = ROUTES[name]
        return error("TOOL_UNAVAILABLE", f"{service} service unavailable.", True)
