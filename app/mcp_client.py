import asyncio
import os
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app.tools.operations import Result, error

TIMEOUT_SECONDS = 5


async def call_availability(arguments: dict[str, Any]) -> Result:
    """Bound the entire MCP exchange, including initialization and shutdown."""
    async with asyncio.timeout(TIMEOUT_SECONDS):
        async with streamable_http_client(os.environ["MCP_URL"]) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                response = await session.call_tool("check_availability", arguments)
    result = response.structuredContent
    if not response.isError and result:
        if result.get("ok") is True and isinstance(result.get("data"), list):
            return result
        if result.get("ok") is False and isinstance(result.get("error"), dict):
            if {"code", "message", "retryable"} <= result["error"].keys():
                return result
    raise ValueError("Invalid availability response")


def availability(arguments: dict[str, Any]) -> Result:
    """Make exactly one attempt. The tool dispatcher owns all retries."""
    try:
        return asyncio.run(call_availability(arguments))
    except Exception:
        return error("TOOL_UNAVAILABLE", "Availability service unavailable.", True)
