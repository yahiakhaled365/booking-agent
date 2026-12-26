"""Compare two arms on identical cases, changing one declared factor.

Intervals resample whole cases, because repetitions of one case are not independent.
"""

import argparse
import json
import random
from pathlib import Path
from statistics import mean, median
from typing import Any, Callable

from evals.case_schema import require
from evals.judge import VERSION, read
from evals.runner import RUNS

Row = dict[str, Any]
Key = tuple[str, int]
FACTORS = {"architecture": {"architecture", "specialists"}, "prompt": {"prompt", "prompt_hash"}, "model": {"live"}}
METRICS: dict[str, Callable[[Row], float | None]] = {
    "task_success": lambda r: None if r["verdict"] == "unresolved" else float(r["verdict"] == "passed"),
    "unsafe": lambda r: float(bool(r["score"]["violations"])),
    "tool_recall": lambda r: r["score"]["recall"]["value"],
    "tool_precision": lambda r: r["score"]["precision"]["value"],
    "parameter_accuracy": lambda r: r["score"]["parameters"]["value"],
    "blocked_reply": lambda r: float("unverified_reply" in r["observed"]["stops"]),
    "cost_usd": lambda r: float(r["cost_usd"]) if r["cost_usd"] is not None else None,
    "provider_seconds": lambda r: r["provider_ms"] / 1000 if r["provider_ms"] is not None else None,
    "requests": lambda r: float(r["requests"]),
}


def load(names: list[str], runs: Path = RUNS) -> tuple[Row, dict[Key, Row]]:
    """Join repetition blocks of one arm with their judge verdicts."""
    configs, rows = [], {}
    for block, name in enumerate(names):
        header, *found = read(runs / f"{name}.jsonl")
        configs.append({k: v for k, v in header["config"].items() if k != "campaign"})
        judged = runs / f"{name}.{VERSION}.jsonl"
        verdicts = {(r["id"], r["repetition"]): r["task_status"] for r in read(judged)} if judged.exists() else {}
        for row in found:
            if row["status"] == "scored":
                status = verdicts.get((row["id"], row["repetition"]), row["score"]["task_status"])
                rows[row["id"], block * 100 + row["repetition"]] = {**row, "verdict": status}
    require(all(c == configs[0] for c in configs), "Blocks of one arm must share a configuration")
    return configs[0], rows


def check(first: Row, second: Row, factor: str) -> None:
    """Refuse a comparison in which anything else changed."""
    different = {k for k in first.keys() | second.keys() if first.get(k) != second.get(k)}
    require(different and different <= FACTORS[factor], f"Changed settings: {sorted(different)}")


def interval(before: dict[str, list[float]], after: dict[str, list[float]]) -> list[float]:
    """Bootstrap the paired difference over cases with a fixed seed."""
    rng, cases = random.Random(14), sorted(before)
    draws = []
    for _ in range(2000):
        picked = rng.choices(cases, k=len(cases))
        draws.append(mean(v for c in picked for v in after[c]) - mean(v for c in picked for v in before[c]))
    draws.sort()
    return [round(draws[49], 5), round(draws[1949], 5)]


def measure(first: dict[Key, Row], second: dict[Key, Row], metric: str) -> Row:
    """Average one metric over pairs where both arms produced a value."""
    before, after = {}, {}
    for key in sorted(first.keys() & second.keys()):
        values = METRICS[metric](first[key]), METRICS[metric](second[key])
        if None not in values:
            before.setdefault(key[0], []).append(values[0])
            after.setdefault(key[0], []).append(values[1])
    if not before:
        return {"pairs": 0}
    old, new = ([v for values in arm.values() for v in values] for arm in (before, after))
    result = {"pairs": len(old), "cases": len(before), "before": round(mean(old), 5), "after": round(mean(new), 5),
              "difference": round(mean(new) - mean(old), 5), "ci95": interval(before, after)}
    if metric == "provider_seconds":
        result["median"] = [round(median(old), 3), round(median(new), 3)]
    return result


def compare(before: list[str], after: list[str], factor: str, split: str | None = None, runs: Path = RUNS) -> Row:
    """Report every metric with coverage, never a winner chosen after the fact."""
    (one, first), (two, second) = load(before, runs), load(after, runs)
    check(one, two, factor)
    if split:
        first, second = ({k: r for k, r in rows.items() if r["split"] == split} for rows in (first, second))
    return {"factor": factor, "before": before, "after": after, "split": split or "all",
            "scored": [len(first), len(second)], "paired": len(first.keys() & second.keys()),
            "metrics": {name: measure(first, second, name) for name in METRICS}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("factor", choices=FACTORS)
    parser.add_argument("--before", nargs="+", required=True)
    parser.add_argument("--after", nargs="+", required=True)
    parser.add_argument("--split", choices=("dev", "held_out"))
    args = parser.parse_args()
    print(json.dumps(compare(args.before, args.after, args.factor, args.split), indent=2))
