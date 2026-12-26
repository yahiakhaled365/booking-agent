from functools import partial
from time import sleep
from typing import Any, Callable

import psycopg
from pydantic import ValidationError

from app.db import connect, scope
from app.tools import operations as ops
from app import mcp_client, telemetry

QUOTED_ACTIONS = ("book_slot", "reschedule_booking")
WRITE_ACTIONS = (*QUOTED_ACTIONS, "cancel_booking")

TOOLS = {
    "join_waitlist": (ops.JoinWaitlist, ops.join_waitlist),
    "get_my_waitlist": (ops.MyWaitlist, ops.get_my_waitlist),
    "leave_waitlist": (ops.LeaveWaitlist, ops.leave_waitlist),
    "reschedule_booking": (ops.RescheduleBooking, ops.reschedule_booking),
    "check_coverage": (ops.Coverage, ops.check_coverage),
    "get_my_profile": (ops.MyProfile, ops.get_my_profile),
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


def database_attempt(operation: Callable[[psycopg.Connection], ops.Result],
                     approval_db: psycopg.Connection | None = None) -> ops.Result:
    """Run one transaction or savepoint without retrying."""
    try:
        if approval_db is not None:
            # A savepoint lets a timed-out attempt roll back without losing the action lock.
            with approval_db.transaction() as attempt:
                approval_db.execute("SET LOCAL statement_timeout = '5s'")
                result = operation(approval_db)
                if not result["ok"]:
                    raise psycopg.Rollback(attempt)
            return result
        with connect() as db:
            db.execute("SET LOCAL statement_timeout = '5s'")
            return operation(db)
    except psycopg.errors.QueryCanceled:
        return ops.error("TIMEOUT", "The database statement timed out.", True)
    except psycopg.errors.ForeignKeyViolation:
        return ops.error("NOT_FOUND", "Patient or slot not found.")
    except psycopg.OperationalError:
        return ops.error("DB_UNAVAILABLE", "Database temporarily unavailable.", True)


def owned(operation: Callable[[psycopg.Connection], ops.Result],
          patient_id: int) -> Callable[[psycopg.Connection], ops.Result]:
    """Limit an operation's transaction to one patient's rows."""
    def run(db: psycopg.Connection) -> ops.Result:
        """Set the scope before the first query."""
        scope(db, patient_id)
        return operation(db)
    return run


def with_retries(attempt: Callable[[], ops.Result]) -> ops.Result:
    """Retry transient failures twice, for both local and remote tools."""
    result = attempt()
    for delay in (0.1, 0.2):
        if result["ok"] or not result["error"]["retryable"]:
            break
        sleep(delay)
        result = attempt()
    return result


@telemetry.observe("tool", "name")
def run_tool(name: str, raw_args: dict[str, Any] | str, patient_id: int, *,
             approval_db: psycopg.Connection | None = None, session_id: str = "direct",
             quote: tuple[int | None, bool | None] = (None, None),
             action_id: int | None = None) -> ops.Result:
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

        if name in WRITE_ACTIONS and approval_db is None:
            return ops.error("APPROVAL_REQUIRED", "This action requires patient approval.")
        if name == "reschedule_booking":
            if action_id is None:
                return ops.error("APPROVAL_REQUIRED", "A move requires an approved action.")
            function = partial(function, session_id=session_id, action_id=action_id)
        if name in ("save_preference", "join_waitlist", "leave_waitlist"):
            function = partial(function, session_id=session_id)
        if name in QUOTED_ACTIONS:
            function = partial(function, quote=quote)
        if name in mcp_client.ROUTES:
            return with_retries(lambda: mcp_client.request(name, args.model_dump()))
        operation = owned(partial(function, args=args, patient_id=patient_id), patient_id)
        return with_retries(lambda: database_attempt(operation, approval_db))
    except ValidationError:
        return ops.error("INVALID_INPUT", "Arguments do not match the tool schema.")
    except Exception:
        return ops.error("DB_UNAVAILABLE", "Unable to complete the request.")
