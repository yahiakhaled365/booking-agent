import json
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from app import clock, llm, tools

MAX_STEPS = 8
PROMPT = Path(__file__).with_name("prompts").joinpath("system_v1.txt").read_text()
history: dict[str, tuple[int, list[llm.Message]]] = {}


def context(messages: list[llm.Message]) -> list[llm.Message]:
    """Trim history without sending orphaned tool responses."""
    recent = messages[-12:]
    while recent and recent[0]["role"] == "tool":
        recent.pop(0)
    now = clock.clinic_now().strftime("%A %Y-%m-%d %H:%M")
    return [{"role": "system", "content": PROMPT.format(now=now)}, *recent]


def handle_call(call: llm.Message, patient_id: int, seen: set[str]) -> llm.Message:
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
    if name in ("book_slot", "cancel_booking"):
        try:
            valid = tools.TOOLS[name][0].model_validate(args)
        except ValidationError:
            return tools.ops.error("INVALID_INPUT", "Invalid action arguments.")
        action = {"tool": name, "args": valid.model_dump(), "patient_id": patient_id}
        return {"stop_reason": "pending_approval", "pending_action": action,
                "reply": "Approval required. No appointment has been changed."}
    return tools.run_tool(name, raw, patient_id)


def run_steps(messages: list[llm.Message], patient_id: int, session_id: str,
              model: str, trace: list[llm.Message]) -> llm.Message:
    """Alternate between the model and read tools for at most eight calls."""
    seen: set[str] = set()
    for _ in range(MAX_STEPS):
        response = llm.complete(context(messages), model, session_id)
        calls = response["tool_calls"]
        trace.append({"usage": response["usage"], "latency_ms": response["latency_ms"],
                      "tool_calls": calls})
        if not calls:
            if not response["reply"].strip():
                return {"stop_reason": "error", "reply": "The model returned no answer."}
            return {"stop_reason": "final", "reply": response["reply"]}
        messages.append({"role": "assistant", "content": response["reply"], "tool_calls": calls})
        for call in calls:
            result = handle_call(call, patient_id, seen)
            if "stop_reason" in result:
                return result
            messages.append({"role": "tool", "tool_call_id": call["id"],
                             "content": json.dumps(result, ensure_ascii=False)[:1500]})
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
        result = run_steps(messages, patient_id, session_id, model, trace)
    except RuntimeError as exc:
        result = {"stop_reason": "error", "reply": str(exc)}
    except Exception:
        result = {"stop_reason": "error", "reply": "Unable to process this request."}
    if result["stop_reason"] in ("final", "pending_approval"):
        if result["stop_reason"] == "pending_approval":
            messages.pop()  # An unexecuted write has no matching tool response.
        messages.append({"role": "assistant", "content": result["reply"]})
        previous[:] = messages[-12:]
    return {"trace": trace, "pending_action": None, **result}
