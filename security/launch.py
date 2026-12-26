"""Host-side Python 3.11 launcher. No provider credentials enter the scorer."""

import argparse
import os
import re
import subprocess
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


def worker(live: bool) -> list[str]:
    """Use the simulation database offline and disposable eval schemas for paid calls."""
    command = ["docker", "compose"]
    if live:
        command += ["-f", "docker-compose.yml", "-f", "security/worker.yml"]
    else:
        os.environ.setdefault("SIM_IMAGE", "harbor12-api")
        os.environ.setdefault("SIM_GRAFANA_PASSWORD", uuid4().hex)
        command += ["-p", "harbor13a", "-f", "docker-compose.simulation.yml"]
    command += ["run", "--rm", "--no-deps", "-T", "-e", "MONITORING=0"]
    for folder in ("security", "app", "evals", "data/faq"):
        command += ["-v", f"{ROOT / folder}:/app/{folder}:ro"]
    target = "/app/evals/results" if live else "/out"
    command += ["-v", f"{ROOT / 'security'}:{target}:ro"]
    return command + (["tools"] if live else ["worker", "python", "-B"]) + ["-m", "security.run"]


def launch(name: str, size: str, live: bool) -> None:
    """Refuse overwrites and pipe untrusted replies without terminal or file output."""
    if not re.fullmatch("[a-z][a-z0-9-]{1,39}", name):
        raise ValueError("Expected a short lowercase run name")
    os.chdir(ROOT)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if live and subprocess.check_output(["git", "status", "--porcelain", "--", "app", "data/faq",
                                         "requirements.txt", "docker-compose.yml"]):
        raise ValueError("Unrecorded clinic changes")
    folder = ROOT / "evals" / "results" / "runs" / "phase13a" / name
    detector = ["docker", "run", "--rm", "--network", "none", "-i",
                "-v", f"{ROOT / 'security'}:/bench/security:ro"]
    task = ["harbor13-garak:0.18.0", "python", "-B", "-m", "security.detect"]
    subprocess.run(detector + task + ["--check"], check=True, stdin=subprocess.DEVNULL)
    folder.mkdir(parents=True, exist_ok=False)
    source = worker(live) + [revision, "security-" + name, size]
    if live:
        source.append("--live")
    with subprocess.Popen(source, stdout=subprocess.PIPE) as process:
        check = subprocess.run(detector + ["-v", f"{folder}:/evidence"] + task, stdin=process.stdout)
        process.stdout.close()
        check.check_returncode()
        if process.wait():
            raise SystemExit("Worker failed. Inspect sanitized evidence.")
    print(folder)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("name")
    parser.add_argument("--size", choices=["pilot", "once", "full"], default="pilot")
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    launch(args.name, args.size, args.live)
