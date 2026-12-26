from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from psycopg import Connection

from app import tools
from app.actions import decide, propose
from app.db import connect, scope
from app.tools import run_tool, tool_schemas


def approved(name: str, args: dict[str, int], patient: int) -> dict[str, Any]:
    """Exercise writes through a separately committed proposal for each patient."""
    with connect() as db:
        scope(db, patient)
        action = {"tool": name, "args": args, "patient_id": patient}
        if name == "book_slot":
            quote = tools.ops.booking_quote(db, patient, args["slot_id"])
            assert quote["ok"]
            action.update(quote["data"])
        action_id = propose(db, "test", action)
    return decide(action_id, patient, True)


def free_slot(db: Connection) -> int:
    """Find a free slot in the test clinic."""
    return db.execute(
        "SELECT min(s.id) FROM slots s JOIN doctors d ON d.id = s.doctor_id "
        "WHERE s.status = 'free' AND d.specialty = 'general practice'"
    ).fetchone()[0]


def test_concurrent_booking(clinic: Connection) -> None:
    """Only one of five patients can book the same slot."""
    slot_id = free_slot(clinic)
    barrier = Barrier(5)

    def compete(patient: int) -> str:
        """Start the five calls together."""
        barrier.wait(timeout=10)
        result = approved("book_slot", {"slot_id": slot_id}, patient)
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
    booking_id = approved("book_slot", slot, 1)["data"]["booking_id"]
    args = {"booking_id": booking_id}
    other = run_tool("get_my_bookings", {}, 2)["data"]
    assert all(row["booking_id"] != booking_id for row in other)
    assert approved("cancel_booking", args, 2)["error"]["code"] == "NOT_FOUND"
    mine = run_tool("get_my_bookings", {}, 1)["data"]
    assert any(row["booking_id"] == booking_id for row in mine)
    assert approved("cancel_booking", args, 1)["ok"]
    assert approved("book_slot", slot, 2)["ok"]
    assert not approved("cancel_booking", args, 1)["ok"]
    assert approved("book_slot", slot, 1)["error"]["code"] == "SLOT_TAKEN"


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
    result = approved("book_slot", {"slot_id": slot_id}, 1)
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
    past = approved("book_slot", {"slot_id": earlier}, 1)
    assert past["error"]["code"] == "INVALID_INPUT"
    assert approved("book_slot", {"slot_id": later}, 1)["ok"]


def test_profile(clinic: Connection) -> None:
    """Show only active specialty names belonging to the authenticated context."""
    assert run_tool("get_my_profile", {}, 1)["data"] == {
        "name": "Amal Noor", "insurance": "Demo Plan A", "valid_referrals": ["dermatology"],
    }
    for patient in (2, 13, 17):
        assert run_tool("get_my_profile", {}, patient)["data"]["valid_referrals"] == []
    assert run_tool("get_my_profile", {"patient_id": 1}, 2)["error"]["code"] == "INVALID_INPUT"
    clinic.execute("UPDATE referrals SET issued_at='2026-12-21' WHERE patient_id=1")
    clinic.commit()
    assert run_tool("get_my_profile", {}, 1)["data"]["valid_referrals"] == []
