from typing import Any

from psycopg import Connection
from psycopg.types.json import Json

from app import tools, telemetry
from app.db import connect, scope
from app.tools.operations import error


def audit(db: Connection, session: str, patient: int, event: str, detail: dict[str, Any]) -> None:
    """Append an event within the transaction it describes."""
    db.execute(
        "INSERT INTO audit_log (session_id, patient_id, event, detail) VALUES (%s,%s,%s,%s)",
        (session, patient, event, Json(detail)),
    )


@telemetry.observe("proposal")
def propose(db: Connection, session: str, action: dict[str, Any]) -> int:
    """Save the validated proposal and record its assigned ID."""
    patient = action["patient_id"]
    action_id, = db.execute(
        "INSERT INTO pending_actions (session_id, patient_id, tool, args, "
        "estimated_cost_cents, referral_required) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
        (session, patient, action["tool"], Json(action["args"]),
         action.get("estimated_cost_cents"), action.get("referral_required")),
    ).fetchone()
    audit(db, session, patient, "proposed", {"id": action_id, **action})
    return action_id


@telemetry.observe("escalation")
def handoff(db: Connection, session: str, patient: int, reason: str, context: dict[str, Any]) -> None:
    """Persist a staff handoff and its audit event in the caller's transaction."""
    escalation_id, = db.execute(
        "INSERT INTO escalations (session_id, patient_id, reason, context) "
        "VALUES (%s,%s,%s,%s) RETURNING id", (session, patient, reason, Json(context)),
    ).fetchone()
    audit(db, session, patient, "escalated", {"id": escalation_id, "reason": reason})


@telemetry.observe("execution")
def execute_approved(db: Connection, action_id: int, session: str, owner: int, tool: str,
                     args: dict[str, Any], quote: tuple[int | None, bool | None]) -> dict[str, Any]:
    """Record execution separately from the irrevocable human decision."""
    result = tools.run_tool(tool, args, owner, approval_db=db, quote=quote,
                            session_id=session, action_id=action_id)
    db.execute("UPDATE pending_actions SET execution_succeeded = %s WHERE id = %s",
               (result["ok"], action_id))
    detail = {"id": action_id, "tool": tool, "result": result}
    audit(db, session, owner, "tool_call", detail)
    if result.get("error", {}).get("code") == "COVERAGE_UNKNOWN":
        handoff(db, session, owner, "coverage_unknown", detail)
    return result


@telemetry.observe("decision")
def decide(action_id: int, patient: int, approve: bool) -> dict[str, Any]:
    """Lock the proposal through the decision, optional write and audit."""
    with connect() as db:
        scope(db, patient)
        row = db.execute(
            "SELECT session_id, patient_id, tool, args, status, estimated_cost_cents, "
            "referral_required FROM pending_actions "
            "WHERE id = %s FOR UPDATE", (action_id,),
        ).fetchone()
        if not row:
            return error("NOT_FOUND", "Action not found.")
        session, owner, tool, args, status, cents, required = row
        if patient != owner:
            return error("NOT_OWNER", "This action belongs to another patient.")
        if status == "pending":
            status, = db.execute("""
                UPDATE pending_actions SET decided_at = clock_timestamp(),
                    status = CASE WHEN created_at + interval '10 minutes' <= clock_timestamp()
                                  THEN 'expired' ELSE %s END
                WHERE id = %s RETURNING status
            """, ("approved" if approve else "rejected", action_id)).fetchone()
            audit(db, session, owner, status, {"id": action_id})
            if (fields := telemetry.current.get()) is not None:
                fields["decision"] = status
                fields["target"] = telemetry.target(tool)
            if status == "approved":
                return execute_approved(db, action_id, session, owner, tool, args, (cents, required))
            if status == "rejected":
                return {"ok": True, "data": {"id": action_id, "status": status}}
        if status == "expired":
            return error("EXPIRED", "The action has expired.")
        return error("ALREADY_DECIDED", "The action has already been decided.")
