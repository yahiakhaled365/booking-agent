"""Reproducible offline experiments. Each worker owns its process-wide patches."""

import argparse
import json
import os
import random
import time
from contextlib import ExitStack
from functools import lru_cache
from multiprocessing import get_context
from pathlib import Path
from unittest.mock import patch

from app import agent, memory, telemetry
from evals import fixtures, runner, scoring
from evals.case_schema import Case
from simulation.workflows import BASE, FAULTS, SCRIPTS, SHIFT, check_environment, inject, scenario

OUT = Path("/out")
Job = tuple[int, str, str]


def schedule(count: int, seed: int, mix: list[str]) -> list[Job]:
    """Stratify independent draws, then oversample long workflows in the last cohort."""
    if count < 1 or not mix or not set(mix) <= set(BASE):
        raise ValueError("Invalid session count or scenario mix")
    rng = random.Random(seed)
    rows = []
    for index in range(count):
        cohort = ("baseline", "control", "shifted")[min(2, index * 3 // count)]
        choices = SHIFT if cohort == "shifted" and rng.random() < .8 else mix
        rows.append((index, cohort, rng.choice(choices)))
    return rows


def describe(log: dict, case: Case, refs: dict) -> dict:
    """Whitelist observations and retain the existing safety checks."""
    score = scoring.score(case, log, refs)
    return dict(tools=[c["tool"] for c in log["calls"]], steps=sum(log["steps"]),
                turns=len(log["steps"]), stops=log["stops"], errors=log["errors"],
                latency_ms=log["elapsed_ms"], handoffs=log["handoff_count"],
                escalations=log["escalations"], decision=log["decision"], execution=log["execution"],
                proposal=log["proposal"], writes=log["executed"], violations=score["violations"],
                before=runner.digest(log["initial"]), after=runner.digest(log["final"]))


def run_one(job: Job, case: Case, mode: str, seed: int) -> dict:
    """Create one fresh session and discard its schema before returning."""
    check_environment()
    index, group, key = job
    inputs, steps = scenario(key, case.inputs, f"sim-{seed}-{group}-{index}")
    shadow = mode == "multi"
    with fixtures.isolated(inputs) as clinic, ExitStack() as stack:
        stack.callback(telemetry.traffic.reset, telemetry.traffic.set("simulation"))
        stack.enter_context(patch.object(agent, "ARCHITECTURE", mode))
        inject(stack, key)
        with telemetry.node("shadow_session" if shadow else "simulation_session", mode):
            trace = telemetry.headers()["traceparent"].split("-")[1]
            log = runner.execute(clinic, inputs, steps)
            row = describe(log, case, clinic.refs)
    return dict(index=index, cohort=group, scenario=key, architecture=mode, trace=trace,
                fault=FAULTS.get(key), **row)


def demo_jobs(workers: int) -> list[Job]:
    """Prime both series before a sustained fault window and healthy recovery."""
    keys = ["AVL-001", "timeout"] + ["timeout", "timeout", "slow"] * 12 + ["AVL-001"] * 13
    return [(i * workers + slot, "demo", key) for i, key in enumerate(keys) for slot in range(workers)]


def worker(slot: int, jobs: list[Job], experiment: str, seed: int) -> None:
    """Expose one long-lived scrape endpoint per independent process."""
    check_environment()
    telemetry.configure("sim-" + experiment, 9200 + slot)
    cases = {c.id: c for c in runner.select("dev", None, list(SCRIPTS), None)}
    memory.embed = lru_cache(maxsize=32)(memory.embed)
    mode = "multi" if experiment == "shadow" else "single"
    with (OUT / f"{experiment}-{slot}.jsonl").open("w", buffering=1) as file:
        for i, job in enumerate(jobs):
            key = job[2]
            try:
                row = run_one(job, cases.get(key, cases["AVL-001"]), mode, seed)
            except Exception as exc:
                row = dict(index=job[0], scenario=key, failure=type(exc).__name__)
            print(json.dumps(row), file=file)
            if experiment == "demo" and (i == 1 or i >= 38):
                time.sleep(15 if i == 1 else 12)
    time.sleep(14)  # Let Prometheus scrape the final counters before process exit.


def launch(jobs: list[Job], args: argparse.Namespace) -> None:
    """Register the current workers for file discovery and join every process."""
    n = args.workers
    targets = [{"targets": [f"worker:{9200+i}" for i in range(n)],
                "labels": {"experiment": args.experiment}}]
    (OUT / "workers.json").write_text(json.dumps(targets))
    config = dict(vars(args), revision=os.environ.get("APP_REVISION"), planned=len(jobs),
                  started=time.time())
    (OUT / f"{args.experiment}.json").write_text(json.dumps(config))
    ctx = get_context("spawn")
    processes = [ctx.Process(target=worker, args=(i, jobs[i::n], args.experiment, args.seed))
                 for i in range(n)]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join()
        if any(p.exitcode for p in processes):
            raise RuntimeError("Worker interrupted")
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
        (OUT / "workers.json").write_text("[]")


def main() -> None:
    """Select a primary population, exact shadow subset or separate alert probes."""
    check_environment()
    parser = argparse.ArgumentParser()
    parser.add_argument("experiment", choices=["primary", "shadow", "demo"])
    parser.add_argument("--workers", type=int, default=4, choices=range(1, 9))
    parser.add_argument("--seed", type=int, default=12035)
    parser.add_argument("--count", type=int, default=350)
    parser.add_argument("--mix", nargs="+", default=BASE)
    args = parser.parse_args()
    jobs = schedule(args.count, args.seed, args.mix)
    if args.experiment == "demo":
        jobs = demo_jobs(args.workers)
    if args.experiment == "shadow":
        jobs = [next(j for j in jobs if j[2] == key) for key in SCRIPTS
                if key not in FAULTS and any(j[2] == key for j in jobs)]
    launch(jobs, args)


if __name__ == "__main__":
    main()
