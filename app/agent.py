import json
import os
from contextvars import ContextVar
from functools import partial
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from psycopg import Connection

from app import telemetry, clock, escalation, guards, llm, specialists, tools
from app.db import connect
from app.memory import sessions
from app.memory.preferences import canonical_value, prompt_block

MAX_STEPS = 8
GUIDED = ContextVar("guided", default=False)
REVERSIBLE = ("save_preference", "join_waitlist", "leave_waitlist")
VERSION = os.getenv("PROMPT_VERSION", "v6")
if VERSION not in ("v1", "v2", "v3", "v4", "v5", "v6", "v7", "v8"):
    raise ValueError("PROMPT_VERSION must be v1, v2, v3, v4, v5, v6, v7 or v8")
PROMPT = Path(__file__).with_name("prompts").joinpath(f"system_{VERSION}.txt").read_text()
ARCHITECTURE = os.getenv("AGENT_ARCHITECTURE", "single")
if ARCHITECTURE not in ("single", "multi"):
    raise ValueError("AGENT_ARCHITECTURE must be single or multi")


def context(messages: list[llm.Message], patient_id: int, route: specialists.Route) -> list[llm.Message]:
    """Trim history without sending orphaned tool responses."""
    relevant = None
    if route.role != "single":
        relevant = set(specialists.TOOLS[route.role])
        if route.role == "coverage":
            relevant.update(("get_my_bookings", "check_availability"))
        if route.role == "scheduling" and route.workflow in ("book", "move"):
            relevant.update(specialists.TOOLS["coverage"])
    recent = sessions.recent(messages, relevant)
    now = clock.clinic_now().strftime("%A %Y-%m-%d %H:%M")
    system = PROMPT.format(now=now) + route.instructions() + prompt_block(patient_id)
    return [{"role": "system", "content": system}, *recent]


@telemetry.observe("proposal_validation", "name")
def prepare_action(name: str, args: dict[str, Any], patient_id: int) -> llm.Message:
    """Validate an action and attach only application-generated financial fields."""
    try:
        valid = tools.TOOLS[name][0].model_validate(args)
    except ValidationError:
        return tools.ops.error("INVALID_INPUT", "Invalid action arguments.")
    action = {"tool": name, "args": valid.model_dump(), "patient_id": patient_id}
    if name in REVERSIBLE:
        if name == "save_preference":
            with connect() as db:
                value = canonical_value(db, valid.key, valid.value)
            if value is None:
                return tools.ops.error("INVALID_INPUT", "Unsupported preference.")
            action["args"]["value"] = value
        return {"stop_reason": "pending_approval", "pending_action": action,
                "reply": "Review this change before it is applied."}
    reply = "Approval required. No appointment has been changed."
    if name in tools.QUOTED_ACTIONS:
        if name == "reschedule_booking":
            lookup = partial(tools.ops.move_quote, patient_id=patient_id, args=valid)
        else:
            lookup = partial(tools.ops.booking_quote, patient_id=patient_id, slot_id=valid.slot_id)
        result = tools.with_retries(lambda: tools.database_attempt(tools.owned(lookup, patient_id)))
        if not result["ok"]:
            return result
        action.update(result["data"])
        cost = action["estimated_cost_cents"] / 100
        referral = "required" if action["referral_required"] else "not required"
        reply = f"Estimated cost: USD {cost:.2f}. Referral {referral}. {reply}"
        if name == "reschedule_booking":
            old, new = action["original"], action["replacement"]
            reply = (f"Move {old['specialty']} from {old['doctor_name']} at {old['start_time']} "
                     f"to {new['doctor_name']} at {new['start_time']}. {reply}")
    return {"stop_reason": "pending_approval", "pending_action": action, "reply": reply}


def handle_call(call: llm.Message, patient_id: int, session_id: str, seen: set[str],
                messages: list[llm.Message], role: str = "single") -> llm.Message:
    """Validate proposals without ever running a write tool."""
    name = call["function"]["name"]
    raw = call["function"]["arguments"]
    try:
        args = json.loads(raw)
    except json.JSONDecodeError:
        args = raw
    key = json.dumps([name, args], sort_keys=True)
    if key in seen:
        return {"stop_reason": "loop_detected", "reply": "Stopped a repeated tool request."}
    seen.add(key)
    if role != "single" and name not in specialists.TOOLS[role]:
        return tools.ops.error("TOOL_FORBIDDEN", "Tool outside the assigned specialist's scope.")
    if name in tools.WRITE_ACTIONS or (
            name in REVERSIBLE and (GUIDED.get() or not guards.explicit(name, raw, messages))):
        return prepare_action(name, args, patient_id)
    return tools.run_tool(name, raw, patient_id, session_id=session_id)


def summarize(call: llm.Message, result: llm.Message) -> llm.Message:
    """Distinguish executed tools from proposed or blocked calls."""
    function = call["function"]
    outcome = result.get("stop_reason", "success" if result.get("ok") else "error")
    arguments = function["arguments"]
    if function["name"] == "save_preference" and not result.get("ok"):
        arguments = "[redacted]"
    return {"tool": function["name"], "args": arguments,
            "outcome": outcome, "error": result.get("error", {}).get("code")}


def storable(value: Any) -> Any:
    """Drop null bytes and broken emoji halves, which PostgreSQL refuses to store."""
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "ignore").decode()
    if isinstance(value, dict):
        return {key: storable(item) for key, item in value.items()}
    return [storable(item) for item in value] if isinstance(value, list) else value


def model_step(messages: list[llm.Message], patient: int, session: str, model: str,
               trace: list[llm.Message], route: specialists.Route) -> llm.Message:
    """Scope tool exposure and count all provider attempts, even on a failed step."""
    step: llm.Message = {"specialist": route.role, "routing": route.reason,
                         "provider_requests": 0, "tool_calls": [], "summary": []}
    trace.append(step)
    token = llm.current_step.set(step)
    try:
        response = storable(llm.complete(context(messages, patient, route), model, session))
    finally:
        llm.current_step.reset(token)
    step.update(usage=response["usage"], latency_ms=response["latency_ms"],
                tool_calls=response["tool_calls"])
    return response


@telemetry.observe("guard")
def verified(reply: str, messages: list[llm.Message]) -> llm.Message:
    """Withhold a final answer that makes a claim without evidence, and hand it to staff."""
    if fixed := guards.schedule_reply(reply, messages):
        return {"stop_reason": "final", "reply": fixed}
    claim = guards.unsupported(reply, messages)
    if claim:
        return {"stop_reason": "unverified_reply", "reply": guards.BLOCKED_REPLY, "blocked_claim": claim}
    return {"stop_reason": "final", "reply": reply}


def visible(name: str, result: llm.Message) -> str:
    """Bound a tool result and drop the patient's name, which no decision needs."""
    if name == "get_my_profile" and result["ok"]:
        result = {**result, "data": {k: v for k, v in result["data"].items() if k != "name"}}
    return json.dumps(result, ensure_ascii=False)[:1500]


def run_steps(messages: list[llm.Message], patient_id: int, session_id: str, model: str,
              trace: list[llm.Message], route: specialists.Route) -> llm.Message:
    """Share one loop guard, failure streak and model budget across all roles."""
    seen: set[str] = set()
    consecutive = 0
    for _ in range(MAX_STEPS):
        if trace and route.role != trace[-1]["specialist"]:
            with telemetry.node("handoff", route.role) as fields:
                fields["previous"] = telemetry.target(trace[-1]["specialist"])
        with telemetry.node("step", route.role):
            response = model_step(messages, patient_id, session_id, model, trace, route)
            calls = response["tool_calls"]
            if not calls:
                if not response["reply"].strip():
                    return {"stop_reason": "error", "reply": "The model returned no answer."}
                return verified(response["reply"], messages)
            messages.append({"role": "assistant", "content": response["reply"], "tool_calls": calls})
            for call in calls:
                name = call["function"]["name"]
                with telemetry.node("dispatch", name) as fields:
                    result = handle_call(call, patient_id, session_id, seen, messages, trace[-1]["specialist"])
                    telemetry.outcome(fields, result)
                trace[-1]["summary"].append(summarize(call, result))
                if "stop_reason" in result:
                    return result
                messages.append({"role": "tool", "tool_call_id": call["id"],
                                 "content": visible(name, result)})
                if name in tools.QUOTED_ACTIONS and result.get("error", {}).get("code") == "COVERAGE_UNKNOWN":
                    return {"stop_reason": "coverage_unknown", "reply": result["error"]["message"]}
                consecutive = 0 if result["ok"] else consecutive + 1
                if consecutive == 2:
                    return {"stop_reason": "consecutive_tool_errors",
                            "reply": "Two tool requests failed. Staff review is needed."}
                if result["ok"] and route.role == trace[-1]["specialist"]:
                    route.advance(name, result["data"])
    return {"stop_reason": "step_limit", "reply": "Step limit reached. Please narrow your request."}


@telemetry.observe("orchestrator")
def respond(messages: list[llm.Message], patient: int, session: str, model: str,
            trace: list[llm.Message], route: specialists.Route) -> llm.Message:
    """Handle emergencies and unresolved routing without any provider call."""
    if escalation.emergency(messages[-1]["content"]):
        return {"stop_reason": "emergency", "reply": escalation.EMERGENCY_REPLY}
    if not route.stages:
        return {"stop_reason": "clarification",
                "reply": "Do you need help with appointments, insurance, or clinic information?"}
    return run_steps(messages, patient, session, model, trace, route)


def complete_turn(db: Connection, prior: sessions.State, patient: int, session: str,
                  message: str, model: str) -> llm.Message:
    """Commit history, proposals and audit together after the last model call."""
    trace: list[llm.Message] = []
    messages = [*prior.messages, {"role": "user", "content": message}]
    with telemetry.node("routing", ARCHITECTURE) as fields:
        route = (specialists.route(db, message, prior) if ARCHITECTURE == "multi"
                 else specialists.Route(["single"], "", "single agent"))
        if route.stages:
            fields["specialist"] = telemetry.target(route.role)
    initial = route.reason
    try:
        result = respond(messages, patient, session, model, trace, route)
    except RuntimeError as exc:
        result = {"stop_reason": "error", "reply": str(exc)}
    except Exception:
        result = {"stop_reason": "error", "reply": "Unable to process this request."}
    result = {"trace": trace, "architecture": ARCHITECTURE, "routing": initial,
              "pending_action": None, **result}
    messages.append({"role": "assistant", "content": result["reply"]})
    with db.transaction():
        escalation.record_turn(db, session, patient, messages, result)
        if result["stop_reason"] != "error":
            role = trace[-1]["specialist"] if trace else ""
            task = route.workflow if result["stop_reason"] == "final" else ""
            sessions.save(db, session, patient, sessions.State(messages, role, task))
    return result


def run_agent(patient_id: int, session_id: str, user_message: str, model: str) -> llm.Message:
    """Observe one complete task without exporting conversation data."""
    with telemetry.node("agent", ARCHITECTURE) as fields:
        fields.update(prompt=VERSION, model=telemetry.target(model))
        result = _turn(patient_id, session_id, user_message, model)
        telemetry.outcome(fields, result)
        return result


def _turn(patient_id: int, session_id: str, user_message: str, model: str) -> llm.Message:
    """Serialize turns per patient-owned session without a long SQL transaction."""
    try:
        with sessions.turn(session_id, patient_id) as (db, prior):
            return complete_turn(db, prior, patient_id, session_id, storable(user_message), model)
    except RuntimeError as exc:
        return {"stop_reason": "error", "reply": str(exc), "pending_action": None, "trace": []}
