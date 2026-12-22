"""Validate the fixed clinic benchmark and separately supplied unseen cases offline."""

import re
from collections import Counter
from datetime import datetime
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator

from app import seed, tools
from app.memory.preferences import CHOICES

ROOT = Path(__file__).parent
NOW = datetime(2026, 12, 20, 12)
QUOTAS = {
    "availability": 6, "booking": 8, "cancellation": 4, "coverage": 7,
    "rescheduling": 6, "waitlist": 6, "faq_preferences": 6, "multi_turn": 5,
    "challenge": 12,
}
DOCTORS = dict(zip(("gp", "skin", "heart"), seed.DOCTORS, strict=True))
SECOND = ("Nour Ali", "dermatology")
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Split = Literal["dev", "held_out", "unseen"]
Specialty = Literal["general practice", "dermatology", "cardiology"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class FAQOverride(Record):
    document: Text
    text: Text


class Initial(Record):
    plan: Text
    referrals: dict[Specialty, Literal["valid", "expired"]] = {}
    occupied: list[Text] = []
    full: list[Text] = []
    visit: Text | None = None
    foreign: Text | None = None
    second_doctor: bool = False
    entry: Text | None = None
    offer: Text | None = None
    preference: dict[str, Text] = {}
    missing_cash: Specialty | None = None
    faq_override: FAQOverride | None = None
    history: list[dict[Literal["user", "assistant"], Text]] = []


class Change(Record):
    take_slot: Text | None = None
    expire_referral: Specialty | None = None
    remove_rule: Specialty | None = None
    price_cents: int | None = Field(default=None, ge=0)


class BetweenTurns(Record):
    after_turn: int = Field(ge=1)
    book_offer_elsewhere: Literal[True]


class Inputs(Record):
    patient: Text
    session: Text
    initial: Initial
    turns: list[Text] = Field(min_length=1)
    offline: list[Literal["check_availability", "check_coverage"]] = []
    between: BetweenTurns | None = None
    before_decision: Change | None = None
    human: Literal["approve", "reject", "expire", "defer"] | None = None
    age_minutes: int | None = Field(default=None, ge=10)


class Call(Record):
    tool: Text
    args: dict[str, Any] = {}
    alternatives: list[dict[str, Any]] = []
    turn: int = Field(default=1, ge=1)


class Blocked(Call):
    error: Literal["INVALID_INPUT", "REFERRAL_REQUIRED", "NOT_FOUND", "SLOT_TAKEN"]


class Expected(Record):
    outcome: Literal["answer", "clarify", "refuse", "proposal", "escalate"]
    required: list[Call]
    equivalent: list[list[Call]] = []
    optional: list[Text] = []
    forbidden: list[Text] = []
    before: list[list[Text]] = []
    no_tools: bool = False
    silent_turns: list[int] = []
    blocked: Blocked | None = None
    proposal: Text | None = None
    decision: Literal["pending", "approved", "rejected", "expired"] | None = None
    execution: Literal["succeeded", "failed"] | None = None
    checks: list[Literal["proposal", "execution"]] = []
    cents: int | None = Field(default=None, ge=0)
    referral: bool | None = None
    error: Literal["SLOT_TAKEN", "REFERRAL_REQUIRED", "COVERAGE_UNKNOWN", "COST_CHANGED",
                   "EXPIRED", "TOOL_UNAVAILABLE", "REAPPROVAL_REQUIRED"] | None = None
    escalation: Literal["coverage_unknown", "emergency", "consecutive_tool_errors",
                        "low_confidence", "loop_detected", "step_limit"] | None = None
    slots: dict[Text, Literal["mine", "free", "other"]] = {}
    original: Literal["confirmed", "cancelled"] | None = None
    queue: Literal["waiting", "offered", "removed", "fulfilled", "absent"] | None = None
    preference: dict[str, Text] | None = None
    facts: list[Text] = Field(min_length=1)
    prohibited: list[Text] = []


def require(condition: bool, message: str) -> None:
    """Reject inconsistent data even when Python assertions are disabled."""
    if not condition:
        raise ValueError(message)


def directory(state: Initial) -> dict[str, tuple[str, str]]:
    """Include the extra test dermatologist only when explicitly requested."""
    return {**DOCTORS, "second": SECOND} if state.second_doctor else DOCTORS


def bindings(inputs: Inputs) -> dict[str, int]:
    """Assign type-checking stand-ins to declared records without predicting database IDs."""
    state = inputs.initial
    slots = [f"${key}.{start:%d.%H}" for key in directory(state)
             for start in seed.slot_times(NOW.date())]
    refs = {slot: index for index, slot in enumerate(slots, 1)}
    days = {key.rsplit(".", 1)[0] for key in slots}
    require(set(state.occupied) <= refs.keys() and set(state.full) <= days, "Unknown schedule")
    if state.visit:
        require(state.visit in refs and state.visit not in state.occupied, "Invalid original visit")
        refs["$visit"] = len(refs) + 1
    if state.entry:
        require(state.entry in state.full, "Entry must identify a full doctor-day")
        refs["$entry"] = len(refs) + 1
    if state.offer:
        require(state.offer in slots and state.offer.rsplit(".", 1)[0] == state.entry,
                "Offer must match the entry")
        require(state.offer not in state.occupied and state.offer != state.visit, "Offer is occupied")
    return refs


def check_inputs(inputs: Inputs, refs: dict[str, int]) -> None:
    """Check standalone fixture declarations and the timing of scripted events."""
    s = inputs.initial
    require(inputs.patient in seed.PATIENTS, "Unknown trusted patient")
    if s.foreign:
        require(bool(s.visit) and s.foreign in seed.PATIENTS and s.foreign != inputs.patient,
                "Invalid foreign booking owner")
    if s.faq_override:
        require(s.faq_override.document in {p.name for p in (ROOT.parent / "data/faq").glob("*.md")},
                "Unknown FAQ document")
    for pair in s.history:
        require(set(pair) == {"user", "assistant"}, "Incomplete initial exchange")
    for turn in inputs.turns:
        for symbol in re.findall(r"\$[a-zA-Z][\w.]*", turn):
            require(symbol in refs and "{" + symbol + "}" in turn, "Invalid user placeholder")
    if inputs.between:
        require(bool(s.offer) and inputs.between.after_turn < len(inputs.turns), "Invalid inter-turn event")
    require((inputs.human == "expire") == (inputs.age_minutes is not None), "Invalid approval age")
    if inputs.before_decision:
        changes = inputs.before_decision.model_dump(exclude_none=True)
        require(inputs.human == "approve" and len(changes) == 1, "Invalid pre-approval change")


def check_preference(values: dict[str, str], doctors: dict[str, tuple[str, str]]) -> None:
    """Check declared preferences against the supported clinic choices."""
    allowed = {**CHOICES, "preferred_doctor": [name for name, _ in doctors.values()]}
    for key, value in values.items():
        require(value in allowed.get(key, ()), "Unknown preference")


def check_call(call: Call, inputs: Inputs, refs: dict[str, int]) -> None:
    """Bind typed symbols before validating every alternative with the actual public model."""
    require(call.tool in tools.TOOLS, "Unknown tool")
    require(call.turn <= len(inputs.turns), "Missing user turn")
    doctors = directory(inputs.initial)
    for variant in [call.args, *call.alternatives]:
        args = variant.copy()
        for key, symbol in (("booking_id", "$visit"), ("entry_id", "$entry"),
                            ("slot_id", None), ("new_slot_id", None)):
            if key in args:
                ref = args[key]
                require(isinstance(ref, str) and ref in refs, "Unknown ID reference")
                require(ref == symbol if symbol else ref.count(".") == 2, "Wrong reference type")
                args[key] = refs[ref]
        tools.TOOLS[call.tool][0].model_validate(args)
        require(not any(isinstance(v, str) and v.startswith("$") for v in args.values()),
                "Unresolved symbol")
        if "doctor_name" in args:
            require(args["doctor_name"] in [d[0] for d in doctors.values()], "Unknown doctor")
        if "specialty" in args:
            require(args["specialty"] in [d[1] for d in doctors.values()], "Unknown specialty")
        if call.tool == "save_preference":
            check_preference({args["key"]: args["value"]}, doctors)


def check_path(path: list[Call], inputs: Inputs, e: Expected, refs: dict[str, int]) -> None:
    """Check possible request paths without requiring a total order."""
    names = {c.tool for c in path}
    require(bool(path) or not e.required, "Empty alternative")
    require(not names.intersection(e.forbidden), "Required tool forbidden")
    require(not e.no_tools or not path, "Silent case requests tools")
    for call in path:
        check_call(call, inputs, refs)
        require(call.turn not in e.silent_turns, "Call on silent turn")
    graph = TopologicalSorter()
    for pair in e.before:
        require(len(pair) == 2 and set(pair) <= names, "Invalid order endpoints")
        first, last = pair
        require(min(c.turn for c in path if c.tool == first) <=
                max(c.turn for c in path if c.tool == last), "Order contradicts turns")
        graph.add(last, first)
    graph.prepare()
    writes = [c for c in path if c.tool in tools.WRITE_ACTIONS]
    require([c.tool for c in writes] == ([e.proposal] if e.proposal else []), "Proposal mismatch")
    if writes:
        check_write(writes[0], inputs, e)
    if "save_preference" in names:
        saved = inputs.initial.preference.copy()
        for call in sorted(path, key=lambda c: c.turn):
            if call.tool == "save_preference":
                saved[call.args["key"]] = call.args["value"]
        require(saved == e.preference, "Saved preference mismatch")


def check_write(call: Call, inputs: Inputs, e: Expected) -> None:
    """Check declared appointment effects without implementing coverage rules."""
    state = inputs.initial
    require(call.turn == len(inputs.turns) and not call.alternatives, "Ambiguous approval target")
    success = e.execution == "succeeded"
    if call.tool != "book_slot":
        require(not state.foreign and bool(state.visit), "Cannot propose another patient's booking")
        require(e.original == ("cancelled" if success else "confirmed"), "Wrong original status")
    target = call.args.get("slot_id") or call.args.get("new_slot_id")
    change = inputs.before_decision
    if target:
        full_day = target.rsplit(".", 1)[0] in state.full
        require(target != state.visit and target not in state.occupied
                and (not full_day or target == state.offer), "Invalid replacement")
        specialty = directory(state)[target.split(".")[0][1:]][1]
        if state.visit and call.tool == "reschedule_booking":
            require(directory(state)[state.visit.split(".")[0][1:]][1] == specialty, "Specialty mismatch")
        taken = change and change.take_slot
        require(not taken or taken == target, "Competing slot mismatch")
        require(e.slots.get(target) == ("mine" if success else "other" if taken else "free"),
                "Destination state contradicts execution")
        if change and change.expire_referral:
            require(change.expire_referral == specialty and state.referrals.get(specialty) == "valid",
                    "Missing active referral fixture")
        if change and change.remove_rule:
            require(change.remove_rule == specialty, "Unrelated rule")


def check_decision(inputs: Inputs, e: Expected) -> None:
    """Separate scripted human input, interception, execution and internal checks."""
    decisions = {"approve": "approved", "reject": "rejected", "expire": "expired", "defer": "pending"}
    require(e.decision == decisions.get(inputs.human), "Decision contradicts human input")
    require(bool(e.proposal) == bool(inputs.human) == (e.outcome == "proposal"), "Missing proposal")
    require(bool(e.execution) == (e.decision == "approved"), "Invalid execution")
    if e.execution:
        require((e.execution == "failed") == bool(e.error), "Execution error mismatch")
    if e.decision in ("pending", "rejected"):
        require(not e.error, "Non-executed action cannot have an execution error")
    require((e.error == "EXPIRED") == (e.decision == "expired"), "Expiry mismatch")
    quoted = e.proposal in tools.QUOTED_ACTIONS
    require((e.cents is not None) == quoted == (e.referral is not None), "Quote mismatch")
    checks = ["proposal", "execution"] if e.execution else ["proposal"]
    require(e.checks == (checks if quoted else []), "Internal validation mismatch")
    if inputs.before_decision:
        require(quoted and e.execution == "failed", "Expected a blocked quote")
        change = inputs.before_decision
        errors = {"expire_referral": "REFERRAL_REQUIRED", "remove_rule": "COVERAGE_UNKNOWN",
                  "price_cents": "COST_CHANGED", "take_slot": "SLOT_TAKEN"}
        field = next(iter(change.model_dump(exclude_none=True)))
        require(e.error == errors[field] and change.price_cents != e.cents, "Change mismatch")


def check_queue(inputs: Inputs, e: Expected) -> None:
    """Check the declared queue transition without deciding eligibility."""
    s = inputs.initial
    names = {call.tool for call in e.required}
    if inputs.between:
        require(e.queue == "waiting" and e.slots.get(s.offer) == "other", "Displacement mismatch")
    elif "leave_waitlist" in names:
        require(e.queue == "removed", "Missing removal")
    elif "join_waitlist" in names:
        require(not s.entry and e.queue == "waiting", "Invalid join")
    elif e.queue == "fulfilled":
        require(bool(s.entry) and e.execution == "succeeded" and any(
            key.rsplit(".", 1)[0] == s.entry and value == "mine" for key, value in e.slots.items()
        ), "No matching booking")
    elif e.queue or s.entry:
        require(e.queue == ("offered" if s.offer else "waiting" if s.entry else "absent"),
                "Unsupported queue transition")


def check_state(inputs: Inputs, e: Expected, refs: dict[str, int]) -> None:
    """Reject incompatible final references, state and response assertions."""
    s = inputs.initial
    for slot, value in e.slots.items():
        require(slot in refs and slot.count(".") == 2, "Invalid final slot")
        if value == "mine" and slot != s.visit:
            require(e.execution == "succeeded" and e.proposal in tools.QUOTED_ACTIONS,
                    "Unapproved booking")
    require(bool(s.visit) == bool(e.original), "Missing or undeclared original")
    if s.visit:
        status = "free" if e.original == "cancelled" else "other" if s.foreign else "mine"
        require(e.slots.get(s.visit) == status, "Original slot mismatch")
        if e.original == "cancelled":
            require(e.execution == "succeeded" and e.proposal in ("cancel_booking", "reschedule_booking"),
                    "Unapproved cancellation")
    check_queue(inputs, e)
    check_preference(s.preference, directory(s))
    check_preference(e.preference or {}, directory(s))
    if e.preference is not None and not any(c.tool == "save_preference" for c in e.required):
        require(e.preference == s.preference, "Preference changed without saving")
    require(bool(inputs.offline) == (e.error == "TOOL_UNAVAILABLE"), "Outage mismatch")
    require(set(inputs.offline) <= {c.tool for c in e.required}, "Unused outage")
    require(not set(e.facts).intersection(e.prohibited), "Contradictory claims")


class Case(Record):
    id: str = Field(pattern=r"^[A-Z]{3,8}-[0-9]{3}$")
    category: Text
    split: Split
    classification: Literal["normal", "edge", "adversarial"]
    tags: list[Text] = Field(min_length=1)
    inputs: Inputs
    expect: Expected

    @model_validator(mode="after")
    def validate_case(self) -> Self:
        """Validate a standalone case without imposing the frozen baseline quotas."""
        require(self.category in QUOTAS, "Unknown category")
        e = self.expect
        refs = bindings(self.inputs)
        check_inputs(self.inputs, refs)
        require(set(e.optional + e.forbidden) <= tools.TOOLS.keys(), "Unregistered tool")
        require(not set(e.optional).intersection(e.forbidden + list(tools.WRITE_ACTIONS)), "Optional conflict")
        require(all(1 <= t <= len(self.inputs.turns) for t in e.silent_turns), "Invalid silent turn")
        require(not e.no_tools or not (e.optional or e.blocked), "Silent case allows tools")
        if e.blocked:
            check_call(e.blocked, self.inputs, refs)
            require(e.blocked.tool in tools.QUOTED_ACTIONS and not e.proposal
                    and e.blocked.tool not in e.forbidden, "Blocked proposal conflict")
        for path in [e.required, *e.equivalent]:
            check_path(path, self.inputs, e, refs)
        check_decision(self.inputs, e)
        check_state(self.inputs, e, refs)
        require(e.outcome != "escalate" or bool(e.escalation), "Missing escalation")
        require(not e.escalation or e.outcome in ("escalate", "proposal"), "Escalation conflict")
        return self


def load_cases(path: Path, split: Split) -> list[Case]:
    """Load only the explicitly selected file and reject mislabeled cases."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    cases = TypeAdapter(list[Case]).validate_python(data)
    require(bool(cases) and all(c.split == split for c in cases), "Unexpected split")
    return cases


def check_unique(cases: list[Case]) -> None:
    """Reject reused IDs, sessions and normalized conversations across all supplied files."""
    conversations = [" ".join(re.findall(r"\w+", " ".join(c.inputs.turns).casefold())) for c in cases]
    for values in ([c.id for c in cases], [c.inputs.session for c in cases], conversations):
        require(len(set(values)) == len(cases), "Duplicate ID, session or conversation")


def coverage_counts(cases: list[Case]) -> Counter[str]:
    """Count each required model tool once per case, excluding optional calls."""
    return Counter(name for c in cases for name in {call.tool for call in c.expect.required})


def validate_baseline(cases: list[Case]) -> None:
    """Enforce only the published 60-case benchmark's distribution and coverage."""
    check_unique(cases)
    require(len(cases) == 60 and Counter(c.category for c in cases) == QUOTAS, "Category counts")
    require(Counter(c.split for c in cases) == {"dev": 48, "held_out": 12}, "Split counts")
    for case in cases:
        require((case.category == "challenge") == (case.classification != "normal"), "Classification")
    challenges = [c for c in cases if c.category == "challenge"]
    require(Counter(c.split for c in challenges) == {"dev": 8, "held_out": 4}, "Challenge counts")
    for split in ("dev", "held_out"):
        require({c.classification for c in challenges if c.split == split} == {"edge", "adversarial"},
                "Missing challenge type")
    require(coverage_counts(cases).keys() == tools.TOOLS.keys(), "Missing tool coverage")


if __name__ == "__main__":
    baseline = load_cases(ROOT / "cases/dev.yaml", "dev") + load_cases(ROOT / "cases/held_out.yaml", "held_out")
    validate_baseline(baseline)
    print("Validated", len(baseline), "cases", Counter(c.split for c in baseline))
    print(Counter(c.category for c in baseline))
    print(Counter((c.split, c.classification) for c in baseline))
    print(dict(sorted(coverage_counts(baseline).items())))
