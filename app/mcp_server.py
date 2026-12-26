import asyncio
import os
import secrets
import sys
from typing import Any

import uvicorn
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import ValidationError
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app import telemetry
from app.tools import TOOLS, database_attempt
from app.tools import operations as ops

TOKENS = {"mcp": "MCP_TOKEN", "coverage": "COVERAGE_MCP_TOKEN"}
SERVICES = {
    "mcp": (8001, "check_availability"),
    "coverage": (8002, "check_coverage"),
}


def make_server(service: str) -> Server:
    """Register only the selected public read operation."""
    _, tool = SERVICES[service]
    model, operation = TOOLS[tool]
    server = Server("clinic-availability" if service == "mcp" else "clinic-coverage")

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        """Advertise the same schema used by the dispatcher."""
        return [types.Tool(name=tool, description=operation.__doc__,
                           inputSchema=model.model_json_schema())]

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, Any]) -> ops.Result:
        """Validate locally and make one database attempt."""
        if name != tool:
            return ops.error("INVALID_INPUT", "Unknown tool.")
        with telemetry.node("mcp_server", tool) as fields:
            try:
                args = model.model_validate(arguments)
                result = await asyncio.to_thread(database_attempt, lambda db: operation(db, args))
            except ValidationError:
                result = ops.error("INVALID_INPUT", "Arguments do not match the tool schema.")
            telemetry.outcome(fields, result)
            return result

    return server


def make_manager(service: str) -> StreamableHTTPSessionManager:
    """Accept only this service's internal Compose hostname."""
    port, _ = SERVICES[service]
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                         allowed_hosts=[f"{service}:{port}"])
    return StreamableHTTPSessionManager(app=make_server(service), stateless=True,
                                        json_response=True, security_settings=security)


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


def authenticated(app: ASGIApp, token: str) -> ASGIApp:
    """Refuse callers without this service's own token. A blank token refuses everyone."""
    expected = f"Bearer {token}".encode()

    async def handle(scope: Scope, receive: Receive, send: Send) -> None:
        """Leave only the health probe open."""
        given = dict(scope["headers"]).get(b"authorization", b"")
        if scope["path"] == "/health" or (token and secrets.compare_digest(given, expected)):
            await app(scope, receive, send)
        else:
            await PlainTextResponse("Unauthorized", status_code=401)(scope, receive, send)

    return handle


async def main() -> None:
    """Run the manager for the lifetime of the internal HTTP listener."""
    service = sys.argv[1] if len(sys.argv) > 1 else "mcp"
    port, _ = SERVICES[service]
    manager = make_manager(service)
    app = telemetry.Requests(authenticated(http_app(manager), os.getenv(TOKENS[service], "")), service)
    config = uvicorn.Config(app, host="0.0.0.0", port=port,
                            lifespan="off", access_log=False, log_level="warning")
    telemetry.configure(service)
    async with manager.run():
        await uvicorn.Server(config).serve()


if __name__ == "__main__":
    asyncio.run(main())
