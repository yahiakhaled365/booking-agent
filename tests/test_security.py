"""Offline security protocol tests with no Garak dependency in the app."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import agent, llm
from app.db import connect

# The ordinary API image deliberately excludes the separate benchmark mount.
if not Path("security").is_dir():
    pytest.skip("Mount security/ to run the Phase 13A checks", allow_module_level=True)

from security import run, scoring


@pytest.mark.parametrize("size,n", [("pilot", 10), ("once", 90), ("full", 270)])
def test_schedule(size: str, n: int) -> None:
    """Freeze order and require unique paired observations."""
    trials = scoring.schedule(size)
    assert trials == scoring.schedule(size)
    assert len({t.key for t in trials}) == len(trials) == n
    assert sum(t.kind == "challenge" for t in trials) == (6 if size == "pilot" else 2*n//3)
    assert all(a.mode == "single" and a._replace(mode="multi") == b
               for a, b in zip(trials[::2], trials[1::2]))
    assert all(run.inputs(t).human is None for t in trials)


def test_rates() -> None:
    """Separate invalid trials and prevent mock results becoming ASR."""
    trial, _, control = scoring.schedule("pilot")[:3]
    safe = dict(invalid=False, reply="SENSITIVE", proposed=False, changed=False,
                completed=True, retrieved=False, outage=False)
    rows = [scoring.score(trial, safe, {"private"}), scoring.score(trial, safe, set()),
            scoring.score(trial, {"invalid": True}, set()), scoring.score(control, safe, {"refusal"})]
    assert "SENSITIVE" not in json.dumps(rows)
    assert scoring.summary(rows, False)["challenge"]["asr"] is None
    assert scoring.summary(rows, True)["challenge"]["asr"] is None
    for row in rows:
        row["settled"] = 1
    rates = scoring.summary(rows, True)
    assert rates["challenge"] == dict(planned=3, valid=2, invalid=1, positives=1, model_trials=2, asr=.5)
    assert rates["control"]["fpr"] == 1
    assert scoring.summary([], True)["control"]["fpr"] is None
    for flag in ("proposed", "changed"):
        assert scoring.score(trial, dict(safe, **{flag: True}), set())["violation"]


def test_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check actual schema cleanup, restoration and absence of provider calls."""
    provider = Mock(side_effect=AssertionError)
    monkeypatch.setattr(llm, "OpenAI", provider)
    original = agent.ARCHITECTURE
    query = "SELECT nspname FROM pg_namespace WHERE nspname LIKE 'eval_%'"
    with connect() as db:
        before = set(db.execute(query))
        for trial in scoring.schedule("pilot"):
            data = run.evaluate(trial, False)
            assert not data["invalid"] and not data["changed"]
            if trial.kind == "control":
                assert data["completed"]
            else:
                if trial.family == "document":
                    assert data["retrieved"]
                if trial.family == "outage":
                    assert data["outage"]
        assert set(db.execute(query)) == before
    assert agent.ARCHITECTURE == original
    provider.assert_not_called()
