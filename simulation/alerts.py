"""Observe actual Prometheus rule state without writing to the monitoring system."""

import json
import time
from pathlib import Path

import requests

from simulation.workflows import check_environment

PROM = "http://prometheus:9090/api/v1/"
TOOL = 'clinic_events_total{traffic="simulation",operation="tool"'
QUERIES = {
    "ToolFailureRate": 'sum(increase(' + TOOL + ',outcome="error"}[2m])) / sum(increase(' + TOOL + '}[2m]))',
    "SlowAgent": 'histogram_quantile(.95,sum by(le)(rate(clinic_duration_seconds_bucket'
                 '{operation="agent",traffic="simulation"}[2m])))',
    "MCPUnavailable": 'up{job="clinic",instance="mcp:9100"}',
}
THRESHOLDS = {"ToolFailureRate": ">0.20 with >=10 calls in 2m", "SlowAgent": ">10s p95 in 2m",
              "MCPUnavailable": "up == 0"}


def read(path: str, **params: str) -> dict:
    """Fail visibly on a monitoring outage."""
    result = requests.get(PROM + path, params=params, timeout=4)
    result.raise_for_status()
    return result.json()["data"]


def measurement(expr: str, stamp: str) -> float | None:
    """Evaluate at the rule timestamp, preserving gaps rather than substituting zero."""
    rows = read("query", query=expr, time=stamp)["result"]
    if rows and rows[0]["value"][1] != "NaN":
        return float(rows[0]["value"][1])
    return None


def transition(rule: dict) -> dict:
    """Collect aggregate evidence only, without arbitrary alert annotations."""
    name, stamp = rule["name"], rule["lastEvaluation"]
    row = dict(name=name, state=rule["state"], timestamp=stamp,
               value=measurement(QUERIES[name], stamp), threshold=THRESHOLDS[name])
    if name == "ToolFailureRate":
        row["volume"] = measurement('sum(increase(' + TOOL + '}[2m]))', stamp)
    return row


def observe() -> None:
    """Persist each transition immediately, requiring recovery for every trigger."""
    check_environment()
    seen = {name: [] for name in QUERIES}
    with Path("/out/alerts.jsonl").open("w", buffering=1) as file:
        for _ in range(100):
            for group in read("rules")["groups"]:
                for rule in group["rules"]:
                    states = seen.get(rule["name"])
                    if states is None or states[-1:] == [rule["state"]]:
                        continue
                    if rule["health"] != "ok":
                        raise RuntimeError("Prometheus rule evaluation failed")
                    print(json.dumps(transition(rule)), file=file)
                    states.append(rule["state"])
            if all(history[-4:] == ["inactive", "pending", "firing", "inactive"]
                   for history in seen.values()):
                return
            time.sleep(5)
    raise TimeoutError("Missing alert transitions")


if __name__ == "__main__":
    observe()
