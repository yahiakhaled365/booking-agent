from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, AsyncIterator, Iterator
from uuid import uuid4

import httpx
import pytest
from mcp.client.streamable_http import streamable_http_client
from psycopg import Connection, sql

from app import clock, mcp_client, mcp_server
from app.bootstrap import grant
from app.db import connect
from app.seed import initialize


@asynccontextmanager
async def isolated_transport(url: str) -> AsyncIterator[Any]:
    """Run the real MCP handlers in this process so they share the test schema and clock."""
    service = {"http://mcp:8001/mcp": "mcp", "http://coverage:8002/mcp": "coverage"}[url]
    manager = mcp_server.make_manager(service)
    transport = httpx.ASGITransport(app=mcp_server.http_app(manager))
    async with manager.run(), httpx.AsyncClient(transport=transport) as client:
        async with streamable_http_client(url, http_client=client) as streams:
            yield streams


@pytest.fixture
def clinic(monkeypatch: pytest.MonkeyPatch) -> Iterator[Connection]:
    """Share one schema. The test connection owns it while the application runs with its restricted role."""
    name = "tools_test_" + uuid4().hex
    schema = sql.Identifier(name)
    monkeypatch.setattr(clock, "clinic_now", lambda: datetime(2026, 12, 20, 12))
    monkeypatch.setenv("PGOPTIONS", f"-c search_path={name}")
    monkeypatch.setenv("DEMO_MODE", "1")
    monkeypatch.setenv("COVERAGE_MCP_URL", "http://coverage:8002/mcp")
    monkeypatch.setenv("MCP_URL", "http://mcp:8001/mcp")
    monkeypatch.setattr(mcp_client, "streamable_http_client", isolated_transport)
    with connect() as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        assert db.execute("SELECT current_schema()").fetchone() == (name,)
        initialize(db)
        grant(db)
        db.commit()  # Other connections must see the test data.
        monkeypatch.setenv("PGOPTIONS", f"-c search_path={name} -c role=clinic_app")
        try:
            yield db
        finally:
            db.rollback()
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
