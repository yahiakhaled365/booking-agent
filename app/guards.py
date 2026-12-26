"""Deterministic checks on model output. They compare claims with evidence, not with wording rules."""

import json
import re
from decimal import Decimal
from typing import Any, NamedTuple

Message = dict[str, Any]
BLOCKED_REPLY = ("I could not verify that answer against clinic records, so I am not showing it. "
                 "Nothing was changed. Clinic staff will review this request. You can also try again shortly.")

NEGATED = re.compile(r"\b(?:no|not|never|cannot|unable|without)\b|n't\b")
UNSURE = re.compile(r"\b(?:if|once|whether|until|unless|cannot|unable|not able|would|could)\b|(?:ca|could|wo|have|did)n't\b")
OFFER = re.compile(r"\b(?:once|after|if|would|will be|can be|to be|until|before|needs?|requires?)\b")
FIRST_PERSON = re.compile(r"\b(?:i|we)(?:'ve| have)? (?:just |now |successfully )?"
                          r"(?:booked|cancell?ed|rescheduled|reserved|moved)\b|\byou(?:'re| are) (?:now |all )?booked\b")
CHANGE = re.compile(r"\b(?:slot|booking|appointment|visit|reservation)s?\b[^.?!]{0,60}"
                    r"\b(?:confirmed|booked|cancell?ed|rescheduled|moved|reserved)\b")
AVAILABILITY = re.compile(
    r"\bfully booked\b|\bno (?:\w+ ){0,3}(?:openings?|slots?|availability)\b"
    r"|\bno (?:\w+ ){0,2}(?:appointments?|times?) (?:are |is )?available\b"
    r"|\b(?:slots?|openings?|appointments?|times?)\b[^.?!]{0,40}\b(?:is|are) (?:\w+ )?(?:available|open|free|booked)\b"
    r"|\b(?:slots?|openings?|appointments?) available\b|\bavailability (?:is |has been )?(?:verified|confirmed)\b")
PROMISE = re.compile(
    r"\b(?:we|i|staff|the clinic)(?:'ll| will) (?:also |automatically )?"
    r"(?:notify|text|call|email|message|alert|contact) you\b"
    r"|\byou(?:'ll| will) (?:also |automatically )?(?:be (?:notified|contacted|alerted)"
    r"|(?:receive|get) an? (?:\w+ )?(?:notification|call|text|message|reminder|alert))\b")
PRICE = re.compile(r"(?:\busd|\$) ?(\d+(?:\.\d+)?)|\b(\d+(?:\.\d+)?) ?(?:usd|dollars)\b")
CITATION = re.compile(r"\b[\w-]+\.md\b")


class Evidence(NamedTuple):
    """What the application, rather than the model, established in this conversation."""

    tools: set[str]
    prices: set[Decimal]
    text: str


def evidence(messages: list[Message]) -> Evidence:
    """Read successful tool results and application quotes from the bounded history."""
    names, found, prices, text = {}, set(), set(), []
    for message in messages:
        # Providers can reuse call IDs in later turns, so read them in order.
        names.update({c["id"]: c["function"]["name"] for c in message.get("tool_calls") or []})
        content = message.get("content") or ""
        # Earlier final replies already passed this check or came from the application.
        if message["role"] == "assistant" and not message.get("tool_calls"):
            text.append(content)
            prices.update(Decimal(a or b) for a, b in PRICE.findall(content.lower()))
        if message["role"] != "tool":
            continue
        name = names.get(message["tool_call_id"], "")
        text.append(content)
        prices.update(Decimal(v) / 100 for v in re.findall(r'"estimated_cost_cents": (\d+)', content))
        if content.startswith('{"ok": true'):
            found.add(name)
        # These refusals also state whether a time is open.
        if "SLOT_TAKEN" in content or name == "join_waitlist":
            found.add("check_availability")
    return Evidence(found, prices, "\n".join(text))


def unsupported(reply: str, messages: list[Message]) -> str | None:
    """Name the first claim in a final reply that no tool result supports."""
    known = evidence(messages)
    plain = re.sub(r"[*_`\"]", "", reply.replace("’", "'")).lower()
    if set(CITATION.findall(reply)) - set(CITATION.findall(known.text)):
        return "citation"
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", plain):
        if not NEGATED.search(sentence):
            amounts = {Decimal(a or b) for a, b in PRICE.findall(sentence)}
            if amounts - known.prices:
                return "price"
            if PROMISE.search(sentence) and "search_faq" not in known.tools:
                return "notification"
            # Chat only proposes. Execution happens after a separate approval.
            if FIRST_PERSON.search(sentence) and not OFFER.search(sentence):
                return "change"
        if AVAILABILITY.search(sentence):
            if not UNSURE.search(sentence) and not known.tools & {"check_availability", "search_faq", "get_my_waitlist"}:
                return "availability"
        elif CHANGE.search(sentence) and not NEGATED.search(sentence) and not OFFER.search(sentence):
            if not known.tools & {"get_my_bookings", "search_faq"}:
                return "change"
    return None


def explicit(name: str, raw: str, messages: list[Message]) -> bool:
    """Require the patient's own words before a reversible change skips review."""
    said = [m["content"].lower().replace("’", "'") for m in messages if m["role"] == "user"][-2:]
    if not said or re.search(r"\b(?:not|never|without|haven't|undecided)\b|n't\b", said[-1]):
        return False
    text = " ".join(said)
    if name == "join_waitlist":
        return bool(re.search(r"\b(?:wait ?-?list|queue|waiting list)\b", text))
    if name == "leave_waitlist":
        return bool(re.search(r"\b(?:leave|remove|drop|cancel|take me off|withdraw)\b", text))
    try:
        value = str(json.loads(raw)["value"]).lower()
    except (ValueError, KeyError, TypeError):
        return False
    return any(word in text for word in value.split() if len(word) > 2)
