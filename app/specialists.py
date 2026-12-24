"""Deterministic coordination of three model roles inside one agent loop."""

import json
import re
from dataclasses import dataclass, field
from typing import Any

from psycopg import Connection

from app.memory.sessions import State

TOOLS = {
    "scheduling": ("check_availability", "get_my_bookings", "book_slot", "cancel_booking",
                   "reschedule_booking", "join_waitlist", "get_my_waitlist", "leave_waitlist"),
    "coverage": ("get_my_profile", "check_coverage"),
    "policy": ("search_faq", "save_preference"),
}
INSTRUCTIONS = {
    "scheduling": "Resolve appointment and waitlist requests. Find the existing booking for a move. "
                  "Find a matching slot before a proposal. Coverage handles insurance checks.",
    "coverage": "Resolve personal eligibility and insurance questions. For booking or moving, "
                "use the profile then check the intended specialty from scheduling results.",
    "policy": "Answer clinic policy questions using the FAQ and manage explicit preferences.",
}
SHARED = ("Use only your assigned tools. Other specialists handle the remaining work. "
          "Reuse relevant results already obtained for this request. Prior results are reference "
          "only. Ask for clarification when intent or the target is unclear. "
          "Include completed parts of the request in the final answer.")


@dataclass
class Route:
    """Consume a finite plan. Only scheduling can resume after coverage."""

    stages: list[str]
    workflow: str
    reason: str
    done: set[str] = field(default_factory=set)

    @property
    def role(self) -> str:
        """Identify the only specialist permitted to dispatch this step."""
        return self.stages[0]

    def instructions(self) -> str:
        """Describe the active responsibility without trusting a generated handoff."""
        if self.role == "single":
            return ""
        suffix = f" Workflow: {self.workflow}. Current role: {self.role}."
        if len(self.stages) > 1:
            suffix += f" Next: {self.stages[1]}. Gather your part through tools before answering."
        if self.role == "scheduling" and "coverage" in self.stages:
            suffix += " Wait for the coverage specialist before proposing a change."
        elif self.role == "scheduling" and "check_coverage" in self.done:
            suffix += " Use the existing lookup results. Propose the requested change if the target is clear."
        return "\n" + SHARED + " " + INSTRUCTIONS[self.role] + suffix

    def advance(self, name: str, data: Any) -> None:
        """Move forward only on successful application results, never model routing text."""
        if data:
            self.done.add(name)
        if len(self.stages) == 1:
            return
        if self.role == "policy":
            ready = True
        elif self.role == "scheduling":
            ready = self.workflow == "information" or "check_availability" in self.done
            if self.workflow == "move":
                ready = ready and "get_my_bookings" in self.done
        else:
            ready = self.done >= {"get_my_profile", "check_coverage"}
        if ready:
            self.stages.pop(0)
            self.reason = f"completed {name}"


def workflow(text: str) -> str:
    """Recognize change requests separately from questions about clinic rules."""
    if re.search(r"\b(reschedul\w*|move|switch|change (?:my |the )?(?:visit|appointment|booking))\b", text):
        return "move"
    if re.search(r"\bcancel\b", text):
        return "cancel"
    if re.search(r"\b(book|reserve|schedule|make an appointment|take (?:it|that|the))\b", text):
        return "book"
    return ""


def progress(prior: State) -> set[str]:
    """Recover successful lookups as hints, including a follow-up about price."""
    done = set()
    results = set()
    for message in reversed(prior.messages):
        if message["role"] == "user":
            if done == {"get_my_profile", "check_coverage"} and prior.specialist == "coverage":
                continue
            break
        if message["role"] == "tool":
            try:
                result = json.loads(message["content"])
            except ValueError:
                continue  # Truncated tool output is not evidence of completion.
            if result.get("ok") and result.get("data"):
                results.add(message["tool_call_id"])
        if message.get("tool_calls"):
            for call in message["tool_calls"]:
                if call["id"] in results:
                    done.add(call["function"]["name"])
            results.clear()
    return done


def route(db: Connection, message: str, prior: State) -> Route:
    """Combine explicit intent, domain dependencies and prior conversational focus."""
    text = " ".join(message.casefold().split())
    action = workflow(text)
    policy = re.search(r"\b(policy|policies|rules|hours|closed|location|address|parking|documents|faq|"
                       r"prefer\w*|remember|save|language|bring|late|refund|when do you open)\b", text)
    insurance = re.search(r"\b(cover\w*|insurance|plan|profile|referrals?|cost\w*|price|pay|eligible|how much)\b", text)
    schedule = re.search(r"\b(availability|available|openings?|free|slots?|wait\s*list|queue|offers?|"
                         r"appointments?|visits?|bookings?|earliest|see|times?|open times)\b", text)
    if policy and not re.search(r"\b(and|also|then|plus)\b", text):
        if re.search(r"\b(policy|policies|rules|hours|late|refund|when do you open)\b", text):
            return Route(["policy"], "information", "policy question")
    roles = ["policy"] if policy else []
    if action or schedule:
        roles.append("scheduling")
    if insurance and action not in ("book", "move"):
        roles.append("coverage")
    if not roles:
        return resolve_focus(db, prior, text)
    if action in ("book", "move") and not policy and re.search(r"\b(it|that|this|those|one)\b", text):
        return follow_up(prior, action, text)
    if action in ("book", "move"):
        roles.extend(["coverage", "scheduling"])
    return Route(roles, action or "information", "user request")


def resolve_focus(db: Connection, prior: State, text: str) -> Route:
    """Use prior context and the current doctor directory for elliptical requests."""
    if prior.workflow in ("book", "move", "cancel"):
        return follow_up(prior, prior.workflow, text)
    if prior.specialist in TOOLS:
        names = db.execute("SELECT name FROM doctors")
        if any(name.casefold() in text for name, in names):
            return Route(["scheduling"], "information", "doctor follow-up")
        return follow_up(prior, prior.workflow, text)
    directory = db.execute("SELECT name,specialty FROM doctors")
    if any(name.casefold() in text or specialty.casefold() in text for name, specialty in directory):
        return Route(["scheduling"], "information", "clinic directory")
    return Route([], "", "unclear domain")


def follow_up(prior: State, action: str, text: str) -> Route:
    """Continue a selection without repeating completed work or authorizing a write."""
    if action not in ("book", "move"):
        return Route([prior.specialist], action or "information", "follow-up")
    done = progress(prior)
    stages = ["scheduling", "coverage", "scheduling"]
    if "check_availability" in done and (action == "book" or "get_my_bookings" in done):
        if not re.search(r"\b(instead|different|another|earlier|later|tomorrow|\w+day)\b", text):
            stages.pop(0)
            if done >= {"get_my_profile", "check_coverage"}:
                stages.pop(0)
        else:
            done.intersection_update({"get_my_bookings"})
    return Route(stages, action, "follow-up", done)
