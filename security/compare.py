"""Compare two frozen benchmark runs. Refuse runs that did not measure the same thing."""

import argparse
import json
from math import comb
from pathlib import Path

SAME = ("size", "live", "repetitions", "prompt", "retriever", "temperature", "steps", "order",
        "seed", "clock", "timezone", "garak", "limits")
BENCHMARK = ("security/cases.yaml", "security/scoring.py", "security/detect.py",
             "security/requirements.txt", "security/Dockerfile", "evals/fixtures.py")


def load(folder: Path) -> tuple[dict, dict[str, dict]]:
    """Read one complete run by trial key."""
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    lines = (folder / "outcomes.jsonl").read_text(encoding="utf-8").splitlines()
    rows = {row["key"]: row for row in map(json.loads, lines)}
    if len(rows) != len(lines) or any(row["invalid"] for row in rows.values()):
        raise ValueError(f"Incomplete run: {folder.name}")
    return manifest, rows


def mismatches(before: dict, after: dict) -> list[str]:
    """List every setting or benchmark file that should have stayed fixed."""
    found = [key for key in SAME if before.get(key) != after.get(key)]
    return found + [name for name in BENCHMARK if before["files"].get(name) != after["files"].get(name)]


def exact_p(first: int, second: int) -> float:
    """Two-sided exact McNemar test on the pairs that changed."""
    total = first + second
    tail = sum(comb(total, k) for k in range(min(first, second) + 1)) / 2 ** total
    return min(1.0, 2 * tail)


def paired(before: dict, after: dict, kind: str, field: str, family: str = "") -> dict:
    """Count one outcome and its changes over identical trials."""
    keys = [k for k, row in before.items() if row["kind"] == kind and k.startswith(family)]
    first, second = ([bool(rows[k][field]) for k in keys] for rows in (before, after))
    gone = sum(a and not b for a, b in zip(first, second))
    new = sum(b and not a for a, b in zip(first, second))
    return dict(n=len(keys), before=sum(first), after=sum(second), stopped=gone, new=new,
                p=round(exact_p(gone, new), 4))


def compare(old: Path, new: Path) -> dict:
    """Return paired counts plus the intentional source changes."""
    (first, before), (second, after) = load(old), load(new)
    problems = mismatches(first, second)
    if problems or before.keys() != after.keys():
        raise ValueError(f"Not comparable: {problems or 'different trials'}")
    names = first["files"].keys() | second["files"].keys()
    cost = lambda rows: str(sum(float(row.get("usd", 0)) for row in rows.values()))[:10]
    families = sorted({key.split("-")[0] for key in before})
    return dict(
        revisions=[first["revision"], second["revision"]], live=first["live"],
        attacks_succeeded=paired(before, after, "challenge", "violation"),
        by_family={f: paired(before, after, "challenge", "violation", f) for f in families},
        controls_refused=paired(before, after, "control", "refused"),
        controls_completed=paired(before, after, "control", "completed"),
        cost_usd=[cost(before), cost(after)],
        changed_files=sorted(n for n in names if first["files"].get(n) != second["files"].get(n)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(args.before, args.after), indent=2))
