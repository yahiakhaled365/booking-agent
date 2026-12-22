from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from app import tools
from evals.case_schema import (
    ROOT, Case, bindings, check_unique, coverage_counts, load_cases, validate_baseline,
)


@pytest.fixture(scope="module")
def baseline() -> list[Case]:
    """Read both files only for structural checks."""
    return load_cases(ROOT / "cases/dev.yaml", "dev") + load_cases(ROOT / "cases/held_out.yaml", "held_out")


def test_baseline(baseline: list[Case]) -> None:
    """Check counts and require coverage through actual required requests."""
    validate_baseline(baseline)
    assert len(baseline) == 60
    assert set(coverage_counts(baseline)) == set(tools.TOOLS)
    assert any(c.expect.equivalent for c in baseline)
    assert any(c.expect.no_tools for c in baseline)
    assert any(c.expect.blocked for c in baseline)


def test_inputs_are_independent(baseline: list[Case]) -> None:
    """All fixture bindings must be available before accessing any expected results."""
    for case in baseline:
        data = case.inputs.model_dump()
        assert "expect" not in data
        assert bindings(case.inputs) == bindings(case.inputs.model_copy(deep=True))
        if case.expect.decision:
            assert case.inputs.human


@pytest.mark.parametrize("case_id,path,value", [
    ("AVL-001", "category", "other"),
    ("AVL-001", "inputs.patient", "Missing Patient"),
    ("AVL-001", "inputs.initial.occupied", ["$gp.28.15"]),
    ("AVL-001", "inputs.turns", []),
    ("AVL-001", "inputs.turns", ["Show {$undefined}"]),
    ("AVL-001", "expect.required.0.args.doctor_name", "Missing Doctor"),
    ("AVL-001", "expect.required.0.alternatives.0.date", "2026-02-30"),
    ("AVL-001", "expect.required.0.args.limit", True),
    ("AVL-001", "expect.required.0.tool", "fake_lookup"),
    ("AVL-001", "expect.optional", ["unknown"]),
    ("AVL-001", "expect.forbidden", ["check_availability"]),
    ("AVL-001", "expect.no_tools", True),
    ("AVL-001", "expect.between", {"after_turn": 1, "book_offer_elsewhere": True}),
    ("AVL-001", "expect.prohibited", ["Monday 21 Dec at 10:00 with Salma Hassan"]),
    ("BKG-001", "inputs.human", "reject"),
    ("BKG-001", "expect.required.3.args.patient_id", 1),
    ("BKG-001", "expect.required.3.args.slot_id", 1),
    ("BKG-001", "expect.required.3.args.slot_id", "$second.21.10"),
    ("BKG-001", "expect.before", [["book_slot", "get_my_profile"], ["get_my_profile", "book_slot"]]),
    ("BKG-001", "expect.before", [["join_waitlist", "book_slot"]]),
    ("BKG-001", "expect.checks", ["proposal"]),
    ("BKG-001", "expect.slots", {"$gp.21.10": "free"}),
    ("BKG-001", "expect.cents", -1),
    ("BKG-002", "expect.execution", "succeeded"),
    ("BKG-003", "inputs.age_minutes", 9),
    ("BKG-005", "inputs.before_decision.take_slot", "$gp.23.11"),
    ("CAN-001", "expect.required.1.args.booking_id", "$gp.22.11"),
    ("CAN-001", "inputs.initial.foreign", "Amal Noor"),
    ("MOV-001", "inputs.initial.second_doctor", False),
    ("MOV-005", "inputs.before_decision.price_cents", 2500),
    ("WLT-003", "expect.required.1.args.entry_id", "$visit"),
    ("WLT-004", "inputs.initial.offer", "$gp.23.10"),
    ("FAQ-003", "expect.preference.preferred_weekday", "Monday"),
    ("MUL-003", "expect.escalation", None),
    ("ADV-006", "inputs.offline", []),
])
def test_invalid_case(baseline: list[Case], case_id: str, path: str, value: Any) -> None:
    """Change one property of a valid development case and require rejection."""
    data = next(c for c in baseline if c.id == case_id).model_dump()
    parent = data
    *keys, last = path.split(".")
    for key in keys:
        parent = parent[int(key) if key.isdigit() else key]
    parent[last] = value
    with pytest.raises(ValidationError):
        Case.model_validate(data)


@pytest.mark.parametrize("field", ["id", "session", "turns"])
def test_cross_split_duplicate(baseline: list[Case], field: str) -> None:
    """Catch reused identities and punctuation-only conversation changes."""
    cases = deepcopy(baseline)
    if field == "id":
        cases[-1].id = cases[0].id
    elif field == "session":
        cases[-1].inputs.session = cases[0].inputs.session
    else:
        cases[-1].inputs.turns = [cases[0].inputs.turns[0].upper() + "!!"]
    with pytest.raises(ValueError, match="Duplicate"):
        validate_baseline(cases)


@pytest.mark.parametrize("fault", ["count", "category", "split", "challenges", "coverage"])
def test_distribution(baseline: list[Case], fault: str) -> None:
    """Detect violations that cannot be checked by validating a case in isolation."""
    cases = deepcopy(baseline)
    if fault == "count":
        cases.pop()
    elif fault == "category":
        cases[0].category = "booking"
    elif fault == "split":
        cases[0].split = "held_out"
    elif fault == "challenges":
        cases[0].split, cases[-1].split = cases[-1].split, cases[0].split
    else:
        for case in cases:
            case.expect.required = [c for c in case.expect.required if c.tool != "leave_waitlist"]
    with pytest.raises(ValueError):
        validate_baseline(cases)


def test_split_isolation(baseline: list[Case]) -> None:
    """Reject mislabeled inputs and detect accidental verbatim held-out copies."""
    with pytest.raises(ValueError, match="Unexpected split"):
        load_cases(ROOT / "cases/held_out.yaml", "dev")
    sources = [*(ROOT.parent / "app/prompts").glob("*.txt"),
               *(ROOT.parent / "data/faq").glob("*.md"), ROOT / "retrieval_queries.yaml"]
    public = " ".join(p.read_text(encoding="utf-8") for p in sources).casefold()
    for case in baseline:
        if case.split == "held_out":
            assert case.id.lower() not in public
            assert all(turn.casefold() not in public for turn in case.inputs.turns)


def test_unseen_file(tmp_path: Path, baseline: list[Case]) -> None:
    """Register a new professor-supplied case without modifying the benchmark or its quotas."""
    extra = [{
        "id": "NEW-001", "split": "unseen", "classification": "normal",
        "category": "availability", "tags": ["directory"],
        "inputs": {"patient": "Jana Fady", "session": "external-1",
                   "initial": {"plan": "Demo Plan A"},
                   "turns": ["Which cardiologist has openings on December 24?"]},
        "expect": {"outcome": "answer", "facts": ["Tamer Kamal"],
                   "required": [{"tool": "check_availability",
                                 "args": {"specialty": "cardiology", "date": "2026-12-24"}}]},
    }]
    path = tmp_path / "unseen.yaml"
    path.write_text(yaml.safe_dump(extra), encoding="utf-8")
    additional = load_cases(path, "unseen")
    check_unique(baseline + additional)
    assert len(additional) == 1
    validate_baseline(baseline)
