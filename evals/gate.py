"""Block a release when quality falls or when the prompt changed without a new evaluation."""

import argparse
import json
from pathlib import Path
from statistics import mean
from typing import Any

from app import agent
from evals.case_schema import ROOT
from evals.experiment import METRICS, Key, load
from evals.runner import digest, select

FOLDER = ROOT / "evidence/phase14"
HIGHER = ("task_success", "tool_recall", "tool_precision", "parameter_accuracy")


def metrics(rows: dict[Key, dict[str, Any]]) -> dict[str, float]:
    """Average each gated metric over the rows that have it."""
    result = {}
    for name in (*HIGHER, "unsafe"):
        values = [v for v in map(METRICS[name], rows.values()) if v is not None]
        if values:
            result[name] = round(mean(values), 4)
    return result


def failures(config: dict[str, Any], rows: dict[Key, dict[str, Any]], limits: dict[str, float]) -> list[str]:
    """Compare committed evidence with the current prompt, cases and minimum quality."""
    found = []
    if config["prompt_hash"] != digest(agent.PROMPT):
        found.append("The default prompt changed. Run and commit a new evaluation.")
    if config["dataset"] != digest([c.model_dump() for c in select("all", None, config["cases"], None)]):
        found.append("The cases changed. Run and commit a new evaluation.")
    planned = len(config["cases"]) * config["repetitions"]
    if len(rows) < limits["coverage"] * planned * len({k[1] // 100 for k in rows} or {0}):
        found.append("Too few completed samples")
    measured = metrics(rows)
    for name, limit in limits.items():
        if name != "coverage":
            value = measured.get(name)
            if value is None or (value < limit if name in HIGHER else value > limit):
                found.append(f"{name} is {value}, limit {limit}")
    return found


def main() -> None:
    """Exit nonzero so CI blocks the change."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=FOLDER)
    args = parser.parse_args()
    settings = json.loads((args.folder / "gate.json").read_text(encoding="utf-8"))
    config, rows = load(settings["runs"], args.folder)
    found = failures(config, rows, settings["limits"])
    print(json.dumps(metrics(rows)))
    if found:
        raise SystemExit("\n".join(found))
    print("Evaluation gate passed")


if __name__ == "__main__":
    main()
