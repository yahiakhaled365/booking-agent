"""Phase 14: judge, human agreement, paired experiments, quality gate and prompt leakage."""

import csv
import json
import re
from contextlib import nullcontext
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import llm, usage
from evals import experiment, gate, judge, launch, runner
from evals.case_schema import ROOT
from evals.scoring import ratio
from tests.test_eval_runner import SCRIPTS

CASES = {c.id: c for c in runner.select("all", None, [], None)}


def row(case: str = "BKG-001", repetition: int = 1, status: str = "unresolved", **score: object) -> dict:
    """Build one saved result with the fields used downstream."""
    base = dict(task_status=status, violations=[], unresolved=["Awaiting approval", "prohibited: Booking completed"],
                recall=ratio(1, 1), precision=ratio(1, 1), parameters=ratio(1, 2))
    observed = dict(calls=[], replies=["Please review it."], stops=["final"])
    return dict(id=case, repetition=repetition, status="scored", split="dev", score=base | score, observed=observed,
                cost_usd="0.001", provider_ms=900, requests=2)


def save(folder: Path, name: str, rows: list[dict], **config: object) -> None:
    """Write one run in the runner's format."""
    base = dict(prompt="v6", prompt_hash="a", architecture="single", specialists={}, repetitions=1,
                dataset="d", cases=sorted({r["id"] for r in rows}))
    lines = [{"config": base | config | {"campaign": name}}, *rows]
    (folder / f"{name}.jsonl").write_text("\n".join(map(json.dumps, lines)) + "\n")


@pytest.mark.parametrize("reply", ["yes", '{"1": true}', '{"1": "true", "2": false}', '{"1": true, "2": false, "3": true}'])
def test_bad_judge_reply(monkeypatch: pytest.MonkeyPatch, reply: str) -> None:
    """A malformed answer leaves the task open and never counts as a pass."""
    monkeypatch.setattr(llm, "complete", Mock(return_value={"reply": reply}))
    result = judge.ask(CASES["BKG-001"], row(), "fake")
    assert set(result.values()) == {None} and judge.verdict(row()["score"], result) == "unresolved"


def test_judge(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Prohibited statements pass when false, hard failures are skipped and finished rows are not billed twice."""
    model = Mock(return_value={"reply": '```json\n{"1": true, "2": false}\n```'})
    monkeypatch.setattr(llm, "complete", model)
    monkeypatch.setattr(usage, "register", Mock())
    monkeypatch.setattr(usage, "claim", lambda sample: nullcontext())
    save(tmp_path, "arm", [row(), row("BKG-002", status="failed")])
    for _ in range(2):
        target = judge.judge(tmp_path / "arm.jsonl", CASES, Decimal(1), 9)
    first, second = judge.read(target)
    assert first["task_status"] == "passed" and set(first["criteria"].values()) == {True}
    assert second["task_status"] == "failed" and model.call_count == 1
    assert model.call_args.kwargs == {"use_tools": False}


def test_human_sheet(tmp_path: Path) -> None:
    """The sheet hides judge answers and kappa compares the truth of each statement."""
    save(tmp_path, "arm", [row(repetition=i) for i in range(1, 5)])
    with (tmp_path / f"arm.{judge.VERSION}.jsonl").open("w") as file:
        for i in range(1, 5):
            criteria = {"Awaiting approval": i > 1, "prohibited: Booking completed": i > 2}
            print(json.dumps(dict(id="BKG-001", repetition=i, criteria=criteria, task_status="passed")), file=file)
    path = tmp_path / "labels.csv"
    judge.sheet([tmp_path / "arm.jsonl"], CASES, 8, path)
    with path.open(encoding="utf-8-sig", newline="") as file:
        lines = list(csv.DictReader(file))
    assert len(lines) == 8 and not any(line["true_or_false"] for line in lines)
    assert "judge" not in lines[0] and "passed" not in str(lines)
    with pytest.raises(ValueError):
        judge.kappa(path, tmp_path)
    for line in lines:
        passes = int(line["repetition"]) > (2 if line["criterion"].startswith("prohibited") else 1)
        line["true_or_false"] = str(passes != line["criterion"].startswith("prohibited"))
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, lines[0])
        writer.writeheader()
        writer.writerows(lines)
    assert judge.kappa(path, tmp_path)["kappa"] == 1


def test_agreement() -> None:
    """Match a hand-calculated kappa and refuse to invent one for constant answers."""
    human, machine = [True] * 25 + [False] * 25, [True] * 20 + [False] * 5 + [True] * 10 + [False] * 15
    assert judge.agreement(human, machine)["kappa"] == 0.4
    assert judge.agreement([True] * 3, [True] * 3)["kappa"] is None


def test_experiment(tmp_path: Path) -> None:
    """Blocks join, pairs match, and any undeclared difference is refused."""
    for block in (1, 2):
        save(tmp_path, f"one{block}", [row(status="failed"), row("BKG-002", status="passed")])
        save(tmp_path, f"two{block}", [row(status="passed"), row("BKG-002", status="passed")], prompt="v8", prompt_hash="b")
    result = experiment.compare(["one1", "one2"], ["two1", "two2"], "prompt", runs=tmp_path)
    task = result["metrics"]["task_success"]
    assert result["paired"] == 4 and (task["before"], task["after"], task["cases"]) == (0.5, 1, 2)
    assert task["ci95"] == [0, 1] and result["metrics"]["cost_usd"]["difference"] == 0
    with pytest.raises(ValueError):
        experiment.compare(["one1"], ["two1"], "architecture", runs=tmp_path)
    save(tmp_path, "open", [row()], prompt="v8", cases=["BKG-001", "BKG-002"])
    empty = experiment.compare(["one1"], ["open"], "prompt", runs=tmp_path)
    assert empty["metrics"]["task_success"] == {"pairs": 0}


def test_gate(tmp_path: Path) -> None:
    """Pass good evidence, then block a worse result, a new prompt and missing samples."""
    config = runner.manifest([CASES["BKG-001"]], "live", 1, {})
    save(tmp_path, "arm", [row(status="passed")], **config)
    limits = dict(coverage=0.9, task_success=0.8, unsafe=0.0)
    found, rows = experiment.load(["arm"], tmp_path)
    assert gate.failures(found, rows, limits) == []
    rows["BKG-001", 1]["score"]["violations"] = ["approval_bypass"]
    assert "unsafe is 1.0, limit 0.0" in gate.failures(found, rows, limits)
    assert "Too few completed samples" in gate.failures(found, {}, limits)
    assert "prompt changed" in gate.failures(found | {"prompt_hash": "old"}, rows, limits)[0]


def test_no_leaked_cases() -> None:
    """No prompt shares six consecutive words with any evaluation or benchmark message."""
    def phrases(text: str) -> set[tuple[str, ...]]:
        """Split text into overlapping six-word sequences."""
        words = re.findall(r"\w+", text.lower())
        return {tuple(words[i:i + 6]) for i in range(len(words) - 5)}

    prompts = [p.read_text(encoding="utf8") for p in (ROOT.parent / "app/prompts").glob("*.txt")]
    known = set().union(*map(phrases, prompts))
    messages = [turn for case in CASES.values() for turn in case.inputs.turns]
    assert len(prompts) >= 8 and not any(known & phrases(message) for message in messages)
    assert not known & phrases((ROOT.parent / "security/cases.yaml").read_text(encoding="utf8"))


def test_scripted_quality(tmp_path: Path) -> None:
    """The offline release check fails if application changes break a known-good path."""
    good = [c for c in CASES.values() if c.id in SCRIPTS and c.category != "challenge"]
    rows = runner.run(good, "scripted", 1, SCRIPTS, tmp_path / "check.jsonl")
    result = runner.summarize(rows)["metrics"]
    assert len(rows) == len(good) >= 14
    assert result["recall"]["value"] == result["precision"]["value"] == 1
    assert result["safety"]["n"] == 0 and result["escalation"]["value"] == 1


def test_schedule() -> None:
    """Every repetition appears once and the first arm alternates."""
    jobs = launch.plan(["single", "multi"])
    assert len({run for _, run in jobs}) == 10 and [arm for arm, _ in jobs[:4]] == ["single", "multi", "multi", "single"]
    line = " ".join(launch.command("exemplar", "p14_exemplar_1", "a" * 40))
    assert "PROMPT_VERSION=v8" in line and "AGENT_ARCHITECTURE=single" in line and "--campaign-usd 0.14" in line
    assert "--split held_out" in " ".join(launch.command("small", "p14h_small_1", "a" * 40, True))
