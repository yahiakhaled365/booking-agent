from functools import partial
from time import sleep
from typing import Any, Callable

import psycopg
from pydantic import ValidationError

from app.db import connect
from app.tools import operations as ops

TOOLS = {
    "search_faq": (ops.SearchFAQ, ops.search_faq),
    "check_availability": (ops.Availability, ops.check_availability),
    "book_slot": (ops.BookSlot, ops.book_slot),
    "cancel_booking": (ops.CancelBooking, ops.cancel_booking),
    "get_my_bookings": (ops.MyBookings, ops.get_my_bookings),
    "save_preference": (ops.SavePreference, ops.save_preference),
}


def tool_schemas() -> list[dict[str, Any]]:
    """Describe the public arguments without exposing session information."""
    return [
        {"name": name, "description": function.__doc__, "parameters": model.model_json_schema()}
        for name, (model, function) in TOOLS.items()
    ]


def _attempt(function: Callable[..., ops.Result], args: ops.ToolInput, patient_id: int,
             approval_db: psycopg.Connection | None) -> ops.Result:
    """Run one transaction and roll back before reporting database errors."""
    try:
        if approval_db is not None:
            # A savepoint lets a timed-out attempt roll back without losing the action lock.
            with approval_db.transaction():
                approval_db.execute("SET LOCAL statement_timeout = '5s'")
                return function(approval_db, args, patient_id)
        with connect() as db:
            db.execute("SET LOCAL statement_timeout = '5s'")
            return function(db, args, patient_id)
    except psycopg.errors.QueryCanceled:
        return ops.error("TIMEOUT", "The database statement timed out.", True)
    except psycopg.errors.ForeignKeyViolation:
        return ops.error("NOT_FOUND", "Patient or slot not found.")
    except psycopg.OperationalError:
        return ops.error("DB_UNAVAILABLE", "Database temporarily unavailable.", True)


def run_tool(name: str, raw_args: dict[str, Any] | str, patient_id: int, *,
             approval_db: psycopg.Connection | None = None, session_id: str = "direct") -> ops.Result:
    """Validate public arguments and supply the trusted session ID separately."""
    try:
        if not isinstance(name, str) or name not in TOOLS:
            return ops.error("INVALID_INPUT", "Unknown tool.")
        if type(patient_id) is not int or not 0 < patient_id <= 2147483647:
            return ops.error("INVALID_INPUT", "Invalid session.")
        model, function = TOOLS[name]
        if isinstance(raw_args, str):
            args = model.model_validate_json(raw_args)
        else:
            args = model.model_validate(raw_args)

        if name in ("book_slot", "cancel_booking") and approval_db is None:
            return ops.error("APPROVAL_REQUIRED", "This action requires patient approval.")
        if name == "save_preference":
            function = partial(function, session_id=session_id)
        result = _attempt(function, args, patient_id, approval_db)
        for delay in (0.1, 0.2):
            if result["ok"] or not result["error"]["retryable"]:
                break
            sleep(delay)
            result = _attempt(function, args, patient_id, approval_db)
        return result
    except ValidationError:
        return ops.error("INVALID_INPUT", "Arguments do not match the tool schema.")
    except Exception:
        return ops.error("DB_UNAVAILABLE", "Unable to complete the request.")
