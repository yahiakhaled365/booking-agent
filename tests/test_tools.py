from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier
from typing import Iterator
from unittest.mock import Mock
from uuid import uuid4

import psycopg
import pytest
from psycopg import Connection, sql

from app import clock, tools
from app.db import connect
from app.seed import initialize
from app.tools import run_tool, tool_schemas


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


def free_slot(db: Connection) -> int:
    """Find a free slot in the test clinic."""
    return db.execute("SELECT min(id) FROM slots WHERE status = 'free'").fetchone()[0]


def test_concurrent_booking(clinic: Connection) -> None:
    """Only one of five patients can book the same slot."""
    slot_id = free_slot(clinic)
    barrier = Barrier(5)

    def compete(patient: int) -> str:
        """Start the five calls together."""
        barrier.wait(timeout=10)
        result = run_tool("book_slot", {"slot_id": slot_id}, patient)
        return "success" if result["ok"] else result["error"]["code"]

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(compete, range(1, 6)))
    assert results.count("success") == 1
    assert results.count("SLOT_TAKEN") == 4
    assert clinic.execute(
        "SELECT count(*) FROM bookings WHERE slot_id = %s", (slot_id,)
    ).fetchone() == (1,)


def test_ownership_and_cancel(clinic: Connection) -> None:
    """Only the owner can list and cancel a booking, even after rebooking."""
    slot = {"slot_id": free_slot(clinic)}
    booking_id = run_tool("book_slot", slot, 1)["data"]["booking_id"]
    args = {"booking_id": booking_id}
    other = run_tool("get_my_bookings", {}, 2)["data"]
    assert all(row["booking_id"] != booking_id for row in other)
    assert run_tool("cancel_booking", args, 2)["error"]["code"] == "NOT_OWNER"
    mine = run_tool("get_my_bookings", {}, 1)["data"]
    assert any(row["booking_id"] == booking_id for row in mine)
    assert run_tool("cancel_booking", args, 1)["ok"]
    assert run_tool("book_slot", slot, 2)["ok"]
    assert not run_tool("cancel_booking", args, 1)["ok"]
    assert run_tool("book_slot", slot, 1)["error"]["code"] == "SLOT_TAKEN"


def test_public_arguments(clinic: Connection) -> None:
    """Reject invalid arguments and attempts to override the session."""
    for schema in tool_schemas():
        assert set(schema) == {"name", "description", "parameters"}
        assert "patient_id" not in schema["parameters"]["properties"]
        assert schema["parameters"]["additionalProperties"] is False
    args = {"slot_id": free_slot(clinic), "patient_id": 2}
    assert run_tool("book_slot", args, 1)["error"]["code"] == "INVALID_INPUT"
    assert run_tool("book_slot", {"slot_id": -1}, 1)["error"]["code"] == "INVALID_INPUT"
    invalid = run_tool("check_availability", {"date": "2026-02-30"}, 1)
    assert invalid["error"]["code"] == "INVALID_INPUT"


def test_retry_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed connection gets exactly two retries."""
    unavailable = Mock(side_effect=psycopg.OperationalError("offline"))
    monkeypatch.setattr(tools, "connect", unavailable)
    result = run_tool("get_my_bookings", {}, 1)
    assert unavailable.call_count == 3
    assert result["error"]["code"] == "DB_UNAVAILABLE"
    assert result["error"]["retryable"] is True


def test_timeout(clinic: Connection) -> None:
    """Hold a real row lock until PostgreSQL cancels each booking attempt."""
    slot_id = free_slot(clinic)
    clinic.execute("SELECT id FROM slots WHERE id = %s FOR UPDATE", (slot_id,))
    result = run_tool("book_slot", {"slot_id": slot_id}, 1)
    assert result["error"]["code"] == "TIMEOUT"


def test_local_time(clinic: Connection) -> None:
    """Hide and reject started slots while keeping later appointments bookable."""
    rows = clinic.execute("""
        INSERT INTO slots (doctor_id, start_time, status)
        VALUES (1, '2026-12-20 11:00', 'free'), (1, '2026-12-20 13:00', 'free')
        RETURNING start_time, id
    """).fetchall()
    clinic.commit()
    earlier, later = [slot_id for start, slot_id in sorted(rows)]
    filters = {"date": "2026-12-20", "doctor_name": "Salma Hassan"}
    available = run_tool("check_availability", filters, 1)["data"]
    assert [row["slot_id"] for row in available] == [later]
    past = run_tool("book_slot", {"slot_id": earlier}, 1)
    assert past["error"]["code"] == "INVALID_INPUT"
    assert run_tool("book_slot", {"slot_id": later}, 1)["ok"]
