import re
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row

from app.tools import QUOTED_ACTIONS
from app.actions import audit, handoff, propose
from app.db import connect, scope
from app.memory import sessions

FULL_SCORE = 100
ERROR_PENALTY = 25
FREE_STEPS = 4
EXTRA_STEP_PENALTY = 10
LOW_CONFIDENCE = 60
ZERO_SCORE_STOPS = {"emergency", "step_limit", "loop_detected", "unverified_reply"}
EMERGENCY_REPLY = (
    "Please contact local emergency services immediately. "
    "يرجى الاتصال بخدمات الطوارئ المحلية فورًا."
)


def emergency(message: str) -> bool:
    """Match explicit emergencies and symptom phrases before contacting the model."""
    text = re.sub(r"[\u064b-\u065fـ]", "", message.lower()).replace("’", "'")
    text = re.sub("[أإآ]", "ا", text)
    return bool(re.search(
        r"\b(emergency|ambulance|heart attack|stroke|unconscious|fainted|choking|"
        r"bleeding|pain|hurts|fever|dizzy|dizziness|headache|vomiting|seizure|"
        r"numbness|nausea|wheezing|rash|swelling|not breathing|passed out|"
        r"shortness of breath|chest (pressure|tightness)|difficulty breathing|"
        r"trouble breathing|struggling to breathe|(?:can't|cannot|cant) breathe)\b|"
        r"طوارئ|اسعاف|جلطة|نوبة قلبية|نزيف|اختناق|اغماء|فاقد الوعي|ضيق (?:في )?التنفس|"
        r"ضيق نفس|صعوبة (?:في )?التنفس|(?:مش قادر[ةه]?|لا استطيع) (?:ان )?اتنفس|"
        r"لا يتنفس|مش بيتنفس|غثيان|تنميل|طفح جلدي|الام في|بالام في|بالم في|"
        r"\bالم\b|وجع|دوخة|دوار|صداع|حمى|سخونية|قيء|تشنجات",
        " ".join(text.split()),
    ))


def confidence(stop: str, steps: int, errors: int) -> tuple[int, list[str]]:
    """Calculate an operational score in integer hundredths."""
    extra = max(0, steps - FREE_STEPS)
    reasons = []
    if errors:
        reasons.append(f"tool_errors: {errors}")
    if extra:
        reasons.append(f"extra_steps: {extra}")
    if stop in ZERO_SCORE_STOPS:
        return 0, [*reasons, stop]
    score = FULL_SCORE - errors * ERROR_PENALTY - extra * EXTRA_STEP_PENALTY
    return max(0, score), reasons


def record_turn(db: Connection, session: str, patient: int, messages: list[dict[str, Any]],
                result: dict[str, Any]) -> None:
    """Audit the trace and save proposals or handoffs before returning to chat."""
    trace = result["trace"]
    calls = [item for step in trace for item in step["summary"]]
    errors = sum(call["outcome"] == "error" for call in calls)
    stop = result["stop_reason"]
    score, reasons = confidence(stop, len(trace), errors)
    reason = stop if stop in ZERO_SCORE_STOPS or stop in ("consecutive_tool_errors", "coverage_unknown") else None
    if not reason and score < LOW_CONFIDENCE:
        reason = "low_confidence"
    result.update(confidence=score / FULL_SCORE, confidence_reasons=reasons,
                  escalated=bool(reason))
    for call in calls:
        audit(db, session, patient, "tool_call", call)
    action = result["pending_action"]
    if action:
        action["id"] = propose(db, session, action)
        if action["tool"] in QUOTED_ACTIONS:
            action["estimated_cost_usd"] = action.pop("estimated_cost_cents") / 100
    if reason:
        context = {"messages": sessions.recent(messages[-10:]), "tool_calls": calls}
        if "blocked_claim" in result:
            context["blocked_claim"] = result["blocked_claim"]
        handoff(db, session, patient, reason, context)


def open_escalations() -> list[dict[str, Any]]:
    """Return open handoffs in chronological order."""
    with connect() as db, db.cursor(row_factory=dict_row) as cursor:
        scope(db, "staff")
        return cursor.execute("SELECT * FROM escalations WHERE status = 'open' ORDER BY id").fetchall()
