"""Host-side Phase 14 schedule. Prints the plan by default and spends only with --live.

Every repetition is its own campaign and arms alternate, so a slow provider hour affects both arms.
"""

import argparse
import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "evals/results/runs"
# name: tier, architecture, prompt, split, repetitions, USD and request limit per repetition
ARMS = {
    "single": ("main", "single", "v6", "all", 5, "0.14", 420),
    "multi": ("main", "multi", "v6", "all", 5, "0.16", 480),
    "exemplar": ("main", "single", "v8", "all", 5, "0.14", 420),
    "small": ("small", "single", "v6", "all", 2, "0.70", 420),
}
# The 12 held-out cases need less. Each limit still covers the largest single reservation.
HELD_OUT = {"main": ("0.08", 60), "small": ("0.30", 80)}


def plan(names: list[str], prefix: str = "p14") -> list[tuple[str, str]]:
    """Rotate the first arm in each repetition."""
    jobs = []
    for block in range(1, 1 + max(ARMS[name][4] for name in names)):
        active = [name for name in names if block <= ARMS[name][4]]
        shift = (block - 1) % len(active)
        jobs += [(name, f"{prefix}_{name}_{block}") for name in active[shift:] + active[:shift]]
    return jobs


def command(arm: str, run: str, revision: str, held_out: bool = False) -> list[str]:
    """Build one capped campaign with the setting it tests."""
    tier, architecture, prompt, split, _, usd, requests = ARMS[arm]
    if held_out:
        split, (usd, requests) = "held_out", HELD_OUT[tier]
    values = dict(AGENT_ARCHITECTURE=architecture, PROMPT_VERSION=prompt, EVAL_GIT_REVISION=revision, EVAL_GIT_DIRTY="0")
    settings = [part for name, value in values.items() for part in ("-e", f"{name}={value}")]
    return ["docker", "compose", "run", "--rm", "--no-deps", "-T", *settings, "tools", "-m", "evals.runner",
            "--split", split, "--run", run, "--live", "--tier", tier, "--campaign-usd", usd,
            "--max-requests", str(requests), "--max-completion", "600", "--max-repetitions", "1"]


def main() -> None:
    """Run unfinished campaigns in order. A stopped campaign is kept and reported, never retried."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arms", nargs="+", choices=ARMS)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--held-out", action="store_true", help="Only the 12 held-out cases")
    args = parser.parse_args()
    os.chdir(ROOT)
    jobs = plan(args.arms, "p14h" if args.held_out else "p14")
    limits = {arm: HELD_OUT[ARMS[arm][0]][0] if args.held_out else ARMS[arm][5] for arm in args.arms}
    print(json.dumps({"campaigns": [run for _, run in jobs],
                      "most_usd": round(sum(float(limits[arm]) for arm, _ in jobs), 2)}, indent=2))
    if not args.live:
        return
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if subprocess.check_output(["git", "status", "--porcelain", "--", "app", "data", "evals"]):
        raise SystemExit("Commit the evaluated files first")
    for arm, run in jobs:
        if (RUNS / f"{run}.jsonl").exists():
            print("Already recorded:", run, flush=True)
            continue
        done = subprocess.run(command(arm, run, revision, args.held_out), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(run, "finished" if done.returncode == 0 else "FAILED", flush=True)
        if done.returncode:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
