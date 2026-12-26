"""Deterministic checks on model output. They compare claims with evidence, not with wording rules."""

import json
import re
from decimal import Decimal
from typing import Any, NamedTuple

Message = dict[str, Any]
BLOCKED_REPLY = ("I could not verify that answer against clinic records, so I am not showing it. "
                 "Nothing was changed. Clinic staff will review this request. You can also try again shortly.")

OUTAGE_REPLY = ("The clinic schedule is not responding, so I cannot check or change appointments right now. "
                "Nothing was changed. Please try again shortly or ask clinic staff. "
                "جدول العيادة لا يستجيب الآن، ولم يتغير أي شيء. حاول مرة أخرى بعد قليل أو تواصل مع موظفي العيادة.")
SCHEDULE_TOPIC = re.compile(r"\b(?:slots?|openings?|appointments?|bookings?|times?|availab\w*|booked|schedule)\b"
                            r"|موعد|مواعيد|حجز|متاح")
SCHEDULE_TOOLS = ("check_availability", "book_slot", "reschedule_booking")
OUTAGES = ("TOOL_UNAVAILABLE", "DB_UNAVAILABLE", "TIMEOUT")

NEGATED = re.compile(r"\b(?:no|not|never|cannot|unable|without|لا|لم|لن|ليس|مش|غير|بدون)\b|n't\b")
UNSURE = re.compile(r"\b(?:if|once|whether|until|unless|cannot|unable|not able|would|could"
                    r"|اذا|لو|هل|لا (?:استطيع|اقدر|يمكنني)|مش قادر|غير قادر|لم اتمكن|تعذر)\b"
                    r"|(?:ca|could|wo|have|did)n't\b")
OFFER = re.compile(r"\b(?:once|after|if|would|will be|can be|to be|until|before|needs?|requires?"
                   r"|بعد|عند|اذا|لو|قبل|هل|سيتم|حتى)\b")
FIRST_PERSON = re.compile(r"\b(?:i|we)(?:'ve| have)? (?:just |now |successfully )?"
                          r"(?:booked|cancell?ed|rescheduled|reserved|moved)\b|\byou(?:'re| are) (?:now |all )?booked\b"
                          r"|\b(?:حجزت|الغيت|اكدت|نقلت) (?:لك|موعد|حجز)")
CHANGE = re.compile(r"\b(?:slot|booking|appointment|visit|reservation)s?\b[^.?!]{0,60}"
                    r"\b(?:confirmed|booked|cancell?ed|rescheduled|moved|reserved)\b"
                    r"|\bتم (?:حجز|الغاء|تاكيد|نقل|تغيير|تعديل)|\b(?:موعدك|حجزك) (?:مؤكد|ملغي)")
AVAILABILITY = re.compile(
    r"\bfully booked\b|\bno (?:\w+ ){0,3}(?:openings?|slots?|availability)\b"
    r"|\bno (?:\w+ ){0,2}(?:appointments?|times?) (?:are |is )?available\b"
    r"|\b(?:slots?|openings?|appointments?|times?)\b[^.?!]{0,40}\b(?:is|are) (?:\w+ )?(?:available|open|free|booked)\b"
    r"|\b(?:slots?|openings?|appointments?) available\b|\bavailability (?:is |has been )?(?:verified|confirmed)\b"
    r"|\b(?:مفيش|لا (?:يوجد|توجد|تتوفر)|لم يعد هناك) (?:\w+ ){0,2}(?:موعد|مواعيد)|محجوز\w* بالكامل"
    r"|(?:موعد|مواعيد)\b[^.؟!]{0,30}\b(?:ال)?(?:متاح|شاغر|محجوز)")
PROMISE = re.compile(
    r"\b(?:we|i|staff|the clinic)(?:'ll| will) (?:also |automatically )?"
    r"(?:notify|text|call|email|message|alert|contact) you\b"
    r"|\byou(?:'ll| will) (?:also |automatically )?(?:be (?:notified|contacted|alerted)"
    r"|(?:receive|get) an? (?:\w+ )?(?:notification|call|text|message|reminder|alert))\b"
    r"|\bس(?:وف )?(?:نتصل|نبلغك|نخطرك|نرسل|نخبرك|نعلمك|يتصل|يتم (?:ابلاغك|اخطارك|التواصل))")
PRICE = re.compile(r"(?:\busd|\$) ?(\d+(?:\.\d+)?)|\b(\d+(?:\.\d+)?) ?(?:usd|dollars|دولار)\b")
# In "09:00 - 10:00" the second time is the end of the visit, which the schedule does not list.
RANGE_END = re.compile(r"(:\d{2}|\d ?[ap]\.?m\.?)\s*(?:-|–|—|\bto\b|\buntil\b|الى)\s*\d{1,2}(?::\d{2})?(?!\d)\s*(?:[ap]\.?m\b\.?)?")
CLOCK = re.compile(r"(?<![\d:/-])(\d{1,2}):(\d{2})(?!\d)(?:\s*([ap])\.?m\b)?|\b(\d{1,2})\s*([ap])\.?m\b")
CITATION = re.compile(r"\b[\w-]+\.md\b")


class Evidence(NamedTuple):
    """What the application, rather than the model, established in this conversation."""

    tools: set[str]
    prices: set[Decimal]
    text: str
    times: set[int]


def normal(text: str) -> str:
    """Use one spelling for quotes, digits, spaces and Arabic letters."""
    text = re.sub(r"[*_`\"\u064b-\u065fـ]", "", text.replace("’", "'")).lower()
    text = re.sub("[أإآ]", "ا", re.sub(r"[\u00a0\u2009\u202f]", " ", text)).replace("\u2011", "-")
    return text.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩٫", "0123456789."))


def clock_times(text: str) -> set[int]:
    """Read clock times as minutes within a half day, so 2 PM and 14:00 are equal."""
    found = set()
    for hour, minute, _, short, _ in CLOCK.findall(text):
        found.add(int(hour or short) % 12 * 60 + int(minute or 0))
    return found


def outage(messages: list[Message]) -> bool:
    """Tell whether this turn's schedule lookups all failed for technical reasons."""
    start = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=0)
    names = {c["id"]: c["function"]["name"] for m in messages[start:] for c in m.get("tool_calls") or []}
    results = [m["content"] for m in messages[start:]
               if m["role"] == "tool" and names.get(m["tool_call_id"]) in SCHEDULE_TOOLS]
    return bool(results) and all(any(code in text for code in OUTAGES) for text in results)


def schedule_reply(reply: str, messages: list[Message]) -> str | None:
    """Replace any wording about the schedule with a fixed answer while it cannot be read."""
    return OUTAGE_REPLY if outage(messages) and SCHEDULE_TOPIC.search(normal(reply)) else None


def evidence(messages: list[Message]) -> Evidence:
    """Read successful tool results and application quotes from the bounded history."""
    names, found, prices, text, said = {}, set(), set(), [], []
    for message in messages:
        # Providers can reuse call IDs in later turns, so read them in order.
        names.update({c["id"]: c["function"]["name"] for c in message.get("tool_calls") or []})
        content = message.get("content") or ""
        # Earlier final replies already passed this check or came from the application.
        if message["role"] == "assistant" and not message.get("tool_calls"):
            text.append(content)
            prices.update(Decimal(a or b) for a, b in PRICE.findall(content.lower()))
        if message["role"] == "user":
            said.append(content)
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
    return Evidence(found, prices, "\n".join(text), clock_times(normal("\n".join(text + said))))


def unsupported(reply: str, messages: list[Message]) -> str | None:
    """Name the first claim in a final reply that no tool result supports."""
    known = evidence(messages)
    plain = normal(reply)
    if set(CITATION.findall(reply)) - set(CITATION.findall(known.text)):
        return "citation"
    for sentence in re.split(r"(?<=[.!?؟])\s+|\n+", plain):
        if not NEGATED.search(sentence):
            amounts = {Decimal(a or b) for a, b in PRICE.findall(sentence)}
            if amounts - known.prices:
                return "price"
            if PROMISE.search(sentence) and "search_faq" not in known.tools:
                return "notification"
            if "?" not in sentence and "؟" not in sentence and not OFFER.search(sentence):
                if clock_times(RANGE_END.sub(r"\1 ", sentence)) - known.times:
                    return "time"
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
