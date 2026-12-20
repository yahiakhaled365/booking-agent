from datetime import datetime
from typing import Iterator
from uuid import uuid4

import pytest
from psycopg import Connection, sql

from app import clock
from app.db import connect
from app.seed import initialize


@pytest.fixture
def clinic(monkeypatch: pytest.MonkeyPatch) -> Iterator[Connection]:
    """Share one isolated schema across all connections, including worker threads."""
    name = "tools_test_" + uuid4().hex
    schema = sql.Identifier(name)
    monkeypatch.setattr(clock, "clinic_now", lambda: datetime(2026, 12, 20, 12))
    monkeypatch.setenv("PGOPTIONS", f"-c search_path={name}")
    with connect() as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        assert db.execute("SELECT current_schema()").fetchone() == (name,)
        initialize(db)
        db.commit()  # Other connections must see the test data.
        try:
            yield db
        finally:
            db.rollback()
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
