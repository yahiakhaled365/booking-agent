import json
import os
from functools import partial
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from app import clock, escalation, llm, tools
from app.memory.preferences import prompt_block

MAX_STEPS = 8
VERSION = os.getenv("PROMPT_VERSION", "v6")
if VERSION not in ("v1", "v2", "v3", "v4", "v5", "v6", "v7"):
    raise ValueError("PROMPT_VERSION must be v1, v2, v3, v4, v5, v6 or v7")
PROMPT = Path(__file__).with_name("prompts").joinpath(f"system_{VERSION}.txt").read_text()
history: dict[str, tuple[int, list[llm.Message]]] = {}


def context(messages: list[llm.Message], patient_id: int) -> list[llm.Message]:
    """Trim history without sending orphaned tool responses."""
    recent = messages[-12:]
    while recent and recent[0]["role"] == "tool":
        recent.pop(0)
    now = clock.clinic_now().strftime("%A %Y-%m-%d %H:%M")
    system = PROMPT.format(now=now) + prompt_block(patient_id)
    return [{"role": "system", "content": system}, *recent]


def prepare_action(name: str, args: dict[str, Any], patient_id: int) -> llm.Message:
    """Validate an action and attach only application-generated financial fields."""
    try:
        valid = tools.TOOLS[name][0].model_validate(args)
    except ValidationError:
        return tools.ops.error("INVALID_INPUT", "Invalid action arguments.")
    action = {"tool": name, "args": valid.model_dump(), "patient_id": patient_id}
    reply = "Approval required. No appointment has been changed."
    if name in tools.QUOTED_ACTIONS:
        if name == "reschedule_booking":
            lookup = partial(tools.ops.move_quote, patient_id=patient_id, args=valid)
        else:
            lookup = partial(tools.ops.booking_quote, patient_id=patient_id, slot_id=valid.slot_id)
        result = tools.with_retries(lambda: tools.database_attempt(lookup))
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


def handle_call(call: llm.Message, patient_id: int, session_id: str, seen: set[str]) -> llm.Message:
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
    if name in tools.WRITE_ACTIONS:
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


def run_steps(messages: list[llm.Message], patient_id: int, session_id: str,
              model: str, trace: list[llm.Message]) -> llm.Message:
    """Alternate between the model and read tools for at most eight calls."""
    seen: set[str] = set()
    consecutive = 0
    for _ in range(MAX_STEPS):
        response = llm.complete(context(messages, patient_id), model, session_id)
        calls = response["tool_calls"]
        trace.append({"usage": response["usage"], "latency_ms": response["latency_ms"],
                      "tool_calls": calls, "summary": []})
        if not calls:
            if not response["reply"].strip():
                return {"stop_reason": "error", "reply": "The model returned no answer."}
            return {"stop_reason": "final", "reply": response["reply"]}
        messages.append({"role": "assistant", "content": response["reply"], "tool_calls": calls})
        for call in calls:
            result = handle_call(call, patient_id, session_id, seen)
            trace[-1]["summary"].append(summarize(call, result))
            if "stop_reason" in result:
                return result
            messages.append({"role": "tool", "tool_call_id": call["id"],
                             "content": json.dumps(result, ensure_ascii=False)[:1500]})
            if (call["function"]["name"] in tools.QUOTED_ACTIONS
                    and result.get("error", {}).get("code") == "COVERAGE_UNKNOWN"):
                return {"stop_reason": "coverage_unknown", "reply": result["error"]["message"]}
            consecutive = 0 if result["ok"] else consecutive + 1
            if consecutive == 2:
                return {"stop_reason": "consecutive_tool_errors",
                        "reply": "Two tool requests failed. Staff review is needed."}
    return {"stop_reason": "step_limit", "reply": "Step limit reached. Please narrow your request."}


def run_agent(patient_id: int, session_id: str, user_message: str, model: str) -> dict[str, Any]:
    """Keep completed turns in memory and isolate sessions by patient."""
    trace: list[llm.Message] = []
    owner, previous = history.setdefault(session_id, (patient_id, []))
    user = {"role": "user", "content": user_message}
    messages = [*previous, user]
    try:
        if owner != patient_id:
            raise RuntimeError("Session belongs to another patient.")
        if escalation.emergency(user_message):
            result = {"stop_reason": "emergency", "reply": escalation.EMERGENCY_REPLY}
        else:
            result = run_steps(messages, patient_id, session_id, model, trace)
    except RuntimeError as exc:
        result = {"stop_reason": "error", "reply": str(exc)}
    except Exception:
        result = {"stop_reason": "error", "reply": "Unable to process this request."}
    result = {"trace": trace, "pending_action": None, **result}
    if result["stop_reason"] != "error":
        if result["stop_reason"] in ("pending_approval", "loop_detected"):
            messages.pop()  # A blocked call has no corresponding tool response.
        messages.append({"role": "assistant", "content": result["reply"]})
    escalation.record_turn(session_id, patient_id, messages, result)
    if result["stop_reason"] != "error":
        previous[:] = messages[-12:]
    return result
