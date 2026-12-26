"""Recalculate the experiment from allowlisted worker observations and live backends."""

import csv
import json
import math
import time
from collections import Counter
from pathlib import Path
from typing import Any

import requests
import yaml

from evals.case_schema import load_cases
from simulation.alerts import measurement
from simulation.export import candidate
from simulation.run import OUT
from simulation.workflows import check_environment

FIELDS = ("scenario", "steps", "tools", "latency_ms", "turns", "handoffs", "stops", "errors",
          "escalations", "decision", "execution", "proposal", "writes", "violations")


def psi(reference: list[int], sample: list[int]) -> float:
    """Use one half-observation in every bin to avoid infinite log ratios."""
    if len(reference) != len(sample) or not reference or min(reference + sample) < 0:
        raise ValueError("Expected matching nonnegative bin counts")
    def shares(counts: list[int]) -> list[float]:
        """Normalize after smoothing."""
        return [(n + .5) / (sum(counts) + len(counts) * .5) for n in counts]
    return sum((q-p) * math.log(q/p) for p, q in zip(shares(reference), shares(sample)))


def drift(rows: list[dict]) -> dict:
    """Measure total observed steps across all turns of a primary session."""
    counts = {}
    for group in ("baseline", "control", "shifted"):
        bins = Counter(min(4, r["steps"]) for r in rows if r["cohort"] == group)
        counts[group] = [bins[0] + bins[1], bins[2], bins[3], bins[4]]
    return dict(bins=["0-1", "2", "3", "4+"], smoothing=.5, counts=counts,
                psi={k: psi(counts["baseline"], counts[k]) for k in ("control", "shifted")})


def records(name: str) -> tuple[dict, list[dict]]:
    """Ignore files outside the selected worker set and refuse duplicate indices."""
    config = json.loads((OUT / f"{name}.json").read_text())
    paths = [OUT / f"{name}-{i}.jsonl" for i in range(config["workers"])]
    rows = [json.loads(line) for p in paths if p.exists() for line in p.read_text().splitlines()]
    if len({r["index"] for r in rows}) != len(rows):
        raise ValueError("Duplicate observations")
    return config, sorted(rows, key=lambda r: r["index"])


def totals(rows: list[dict], planned: int) -> dict:
    """Separate technical completion from intentionally unsuccessful workflows."""
    done = [r for r in rows if "failure" not in r]
    return dict(completed=len(done), interrupted=planned-len(rows), failed=len(rows)-len(done),
                fault_injected=sum(bool(r["fault"]) for r in done),
                provider_errors=sum("error" in r["stops"] for r in done),
                refused_writes=sum(r["execution"] == "failed" for r in done),
                safety_violations=sum(bool(r["violations"]) for r in done),
                scenarios=Counter(r["scenario"] for r in done),
                faults=Counter(r["fault"] for r in done if r["fault"]))


def matched(rows: list[dict], shadows: list[dict]) -> list[dict]:
    """Pair exact indices only and retain no identity or SQL data."""
    by_index = {r["index"]: r for r in rows}
    result = []
    for shadow in shadows:
        original = by_index[shadow["index"]]
        if any(original[k] != shadow[k] for k in ("scenario", "cohort", "before")):
            raise ValueError("Unmatched shadow")
        result.append(dict(index=original["index"], state_equal=original["after"] == shadow["after"],
                           single={k: original[k] for k in FIELDS}, multi={k: shadow[k] for k in FIELDS}))
    return result


def get(url: str, **params: Any) -> dict:
    """Query only the local observability stack."""
    response = requests.get(url, params=params, timeout=30)
    response.raise_for_status()
    return response.json()


def ingestion(rows: list[dict], config: dict) -> dict:
    """Intersect Tempo and Loki identifiers with actual recorded primary roots."""
    ids = {r["trace"] for r in rows}
    start, end = int(config["started"]), int(time.time())
    traces = get("http://tempo:3200/api/search", q='{name="simulation_session"}',
                 limit=len(ids)+500, start=start, end=end)["traces"]
    logs = get("http://loki:3100/loki/api/v1/query_range", start=start, end=end, limit=len(ids)+100,
               query='{service_name="sim-primary"} | operation="simulation_session"')["data"]["result"]
    expr = 'sum(max_over_time(clinic_events_total{experiment="primary",operation="simulation_session"}'
    count = measurement(expr + f"[{end-start}s]))", str(end))
    return dict(distinct=len(ids), prometheus=count,
                tempo=len(ids & {t["traceID"].zfill(32) for t in traces}),
                loki=len(ids & {l["stream"]["trace_id"] for l in logs}))


def save(name: str, data: Any) -> None:
    """Place reviewable evidence in a separate folder under the ignored run directory."""
    (OUT / "report" / name).write_text(json.dumps(data, indent=2) + "\n")


def export_failure(rows: list[dict]) -> None:
    """Resolve one observed outage from Tempo and validate the exported YAML again."""
    row = next(r for r in rows if r["fault"] == "mcp_outage" and "TOOL_UNAVAILABLE" in r["errors"])
    case, evidence = candidate(get("http://tempo:3200/api/traces/" + row["trace"]))
    path = OUT / "report" / "candidate.yaml"
    path.write_text(yaml.safe_dump([case.model_dump(exclude_defaults=True)], sort_keys=False))
    load_cases(path, "unseen")
    save("provenance.json", dict(evidence, primary_index=row["index"], candidate=case.id))


def main() -> None:
    """Produce the small review bundle independently of alert collection."""
    check_environment()
    (OUT / "report").mkdir(exist_ok=True)
    config, rows = records("primary")
    summary = totals(rows, config["planned"])
    save("simulation.json", dict(config, **summary))
    if summary["failed"] or summary["interrupted"]:
        raise RuntimeError("Incomplete run, see simulation.json")
    with (OUT / "report" / "steps.csv").open("w") as file:
        fields = ("index", "scenario", "cohort", "steps", "turns", "fault", "execution", "latency_ms")
        writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    save("drift.json", drift(rows))
    shadow, pairs = records("shadow")
    if shadow["seed"] != config["seed"] or len(pairs) != shadow["planned"]:
        raise RuntimeError("Missing or incompatible shadow run")
    save("shadow.json", matched(rows, pairs))
    save("ingestion.json", ingestion(rows, config))
    export_failure(rows)


if __name__ == "__main__":
    main()
