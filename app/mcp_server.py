import asyncio
import time
from typing import Any

import uvicorn
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import ValidationError
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.tools import database_attempt
from app.tools import operations as ops

server = Server("clinic-availability")


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    """Expose only the existing availability operation and its public schema."""
    return [types.Tool(name="check_availability", description=ops.check_availability.__doc__,
                       inputSchema=ops.Availability.model_json_schema())]


@server.call_tool(validate_input=False)
async def call_tool(name: str, arguments: dict[str, Any]) -> ops.Result:
    """Use Pydantic so validation errors retain the clinic's result format."""
    if name != "check_availability":
        return ops.error("INVALID_INPUT", "Unknown tool.")
    start = time.perf_counter()
    try:
        args = ops.Availability.model_validate(arguments)
        return await asyncio.to_thread(database_attempt, lambda db: ops.check_availability(db, args))
    except ValidationError:
        return ops.error("INVALID_INPUT", "Arguments do not match the tool schema.")
    finally:
        elapsed = (time.perf_counter() - start) * 1000
        print(f"check_availability {elapsed:.1f}ms", flush=True)


def make_manager() -> StreamableHTTPSessionManager:
    """Permit only the internal Compose host for MCP requests."""
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                         allowed_hosts=["mcp:8001"])
    return StreamableHTTPSessionManager(app=server, stateless=True, json_response=True,
                                        security_settings=security)


def http_app(manager: StreamableHTTPSessionManager) -> ASGIApp:
    """Route only the MCP transport and the Python health probe."""
    async def handle(scope: Scope, receive: Receive, send: Send) -> None:
        """Keep the health probe independent of clinic records."""
        if scope["path"] == "/mcp":
            await manager.handle_request(scope, receive, send)
        elif scope["path"] == "/health":
            await PlainTextResponse("ok")(scope, receive, send)
        else:
            await PlainTextResponse("Not found", status_code=404)(scope, receive, send)

    return handle


async def main() -> None:
    """Run the manager for the lifetime of the internal HTTP listener."""
    manager = make_manager()
    config = uvicorn.Config(http_app(manager), host="0.0.0.0", port=8001,
                            lifespan="off", access_log=False, log_level="warning")
    async with manager.run():
        await uvicorn.Server(config).serve()


if __name__ == "__main__":
    asyncio.run(main())
