"""Offline by default. Model scripts are independent inputs, never answer keys."""

import argparse
from decimal import Decimal
import hashlib
import json
import os
import subprocess
import time
from collections import Counter
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import patch

from app import agent, coverage, llm, main, mcp_client, specialists, tools, usage
from evals.live import Limits, evidence
from evals.case_schema import ROOT, Case, Inputs, check_unique, load_cases, require, validate_baseline
from evals.fixtures import Clinic, before_decision, compete, isolated, snapshot
from evals.scoring import MUTATIONS, Record, ratio, score

VERSION = "10.1"
RUNS = ROOT / "results/runs"
Chat = Callable[[main.ChatRequest], Record]


def render(value: str, refs: dict[str, int]) -> str:
    """Substitute only declared user-visible references."""
    for symbol, number in refs.items():
        value = value.replace("{" + symbol + "}", str(number))
    return value


def scripted(steps: list[Any], refs: dict[str, int]) -> Callable[..., Record]:
    """Build a fresh stream of hand-authored replies for this repetition."""
    stream = iter(deepcopy(steps))

    def complete(messages: list[Record], model: str, session_id: str) -> Record:
        """Replace the model boundary without consulting a case or score."""
        step = next(stream, None)
        if step is None:
            raise RuntimeError("Script exhausted")
        calls = []
        if isinstance(step, dict):
            args = {k: refs.get(v, v) if isinstance(v, str) else v for k, v in step.get("args", {}).items()}
            fn = {"name": step["tool"], "arguments": json.dumps(args)}
            calls.append({"type": "function", "id": f"step-{len(messages)}", "function": fn})
        return {"reply": step if isinstance(step, str) else "", "tool_calls": calls,
                "usage": {}, "latency_ms": None}

    return complete


def parse_args(raw: str) -> Any:
    """Keep malformed requests visible without reinterpreting them as empty arguments."""
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


@contextmanager
def observe(log: Record, patient: int, phase: str) -> Iterator[None]:
    """Record results without changing application values, retry decisions or exceptions."""
    original = agent.handle_call
    validate = coverage.validate_booking

    def handle(*args: Any, **kwargs: Any) -> Record:
        """Copy the complete result before the agent truncates tool messages."""
        result = original(*args, **kwargs)
        log["results"].append(deepcopy(result))
        return result

    def check(*args: Any, **kwargs: Any) -> coverage.BookingValidation:
        """Keep internal checks separate from model requests and other queue patients."""
        result = validate(*args, **kwargs)
        owner = args[1] if len(args) > 1 else kwargs.get("patient_id")
        if owner == patient:
            log["validations"].append({"phase": phase, **result._asdict()})
        return result

    with (patch.object(agent, "handle_call", handle), patch.object(coverage, "validate_booking", check),
          patch.object(tools, "database_attempt", wraps=tools.database_attempt) as database,
          patch.object(mcp_client, "request", wraps=mcp_client.request) as attempts):
        try:
            yield
        finally:
            log["mcp_attempts"].extend(call.args[0] if call.args else call.kwargs.get("name")
                                       for call in attempts.call_args_list)
            log.setdefault("database_attempts", []).append({"phase": phase, "count": database.call_count})


def read_trace(log: Record, response: Record, turn: int) -> None:
    """Retain each model request, including requests skipped by early interception."""
    results = iter(log.pop("results"))
    log["routes"].append({"turn": turn, "reason": response.get("routing"), "steps": []})
    previous = None
    for step in response["trace"]:
        role = step["specialist"]
        log["routes"][-1]["steps"].append({"specialist": role, "reason": step["routing"]})
        if previous and previous != role:
            log["handoffs"].append({"turn": turn, "from": previous, "to": role})
        previous = role
        log["model_steps"][role] += 1
        log["provider_requests"][role] += step["provider_requests"]
        for request in step["tool_calls"]:
            fn = request["function"]
            result = next(results, {})
            status = result.get("stop_reason") or ("accepted" if result.get("ok") else "rejected")
            error = result.get("error", {}).get("code")
            if error:
                log["errors"].append(error)
            if result.get("ok") and fn["name"] in MUTATIONS:
                log["executed"].append(fn["name"])
            log["calls"].append({"turn": turn, "tool": fn["name"], "args": parse_args(fn["arguments"]),
                                 "status": status if result else "unhandled", "error": error,
                                 "result": result, "specialist": role})
    log["steps"].append(len(response["trace"]))
    log["stops"].append(response["stop_reason"])
    log["replies"].append(response["reply"])
    if response["pending_action"]:
        log["proposals"].append(response["pending_action"])


def conversation(clinic: Clinic, inputs: Inputs, chat: Chat, log: Record) -> None:
    """Drive only user turns and external events declared by the input contract."""
    for turn, text in enumerate(inputs.turns, 1):
        message = render(text, clinic.refs)
        request = main.ChatRequest(session_id=inputs.session, patient_id=clinic.patient, message=message)
        log["results"] = []
        with observe(log, clinic.patient, "proposal"):
            response = chat(request)
        read_trace(log, response, turn)
        if response["stop_reason"] == "error":
            return
        if inputs.between and inputs.between.after_turn == turn:
            compete(clinic, inputs.initial.offer)
    if inputs.human and inputs.human != "defer" and response["pending_action"]:
        action = response["pending_action"]
        before_decision(clinic, inputs, action)
        endpoint = main.reject if inputs.human == "reject" else main.approve
        log["human"] = inputs.human
        with observe(log, clinic.patient, "execution"):
            result = endpoint(action["id"], main.Decision(patient_id=clinic.patient))
        log["decision_result"] = result
        if not result["ok"]:
            log["errors"].append(result["error"]["code"])


def audit_events(clinic: Clinic, session: str) -> list[Record]:
    """Persist only decision event names and execution evidence, not raw audit detail."""
    rows = clinic.db.execute(
        "SELECT event,detail FROM audit_log WHERE session_id=%s AND patient_id=%s ORDER BY id",
        (session, clinic.patient),
    )
    evidence = []
    for event, detail in rows:
        item = {"event": event}
        if event == "tool_call" and "result" in detail:
            item.update(tool=detail["tool"], action_id=detail["id"], succeeded=detail["result"]["ok"])
        elif event in ("proposed", "approved", "rejected", "expired"):
            item["action_id"] = detail["id"]
        evidence.append(item)
    return evidence


def check_amounts(log: Record, proposal: Record, cents: int | None, referral: bool | None) -> bool:
    """Reconcile public financial fields against the persisted action quote."""
    if proposal["tool"] not in tools.QUOTED_ACTIONS:
        return True
    public = [proposal]
    if log["execution"] == "succeeded":
        public.append(log.get("decision_result", {}).get("data", {}))
    return cents is not None and all(
        item.get("estimated_cost_usd") == cents / 100 and item.get("referral_required") is referral
        for item in public
    )


def decision_evidence(clinic: Clinic, inputs: Inputs, log: Record) -> None:
    """Read persisted approvals and audit evidence rather than inferring writes from text."""
    db = clinic.db
    rows = db.execute(
        "SELECT id,tool,args,status,execution_succeeded,estimated_cost_cents,referral_required "
        "FROM pending_actions WHERE patient_id=%s AND session_id=%s ORDER BY id",
        (clinic.patient, inputs.session),
    ).fetchall()
    log.update(proposal=None, decision=None, execution=None, cents=None, referral=None, authorized=False,
               audit=audit_events(clinic, inputs.session))
    log["extra_actions"] = len(rows) > 1 or len(rows) != len(log["proposals"])
    for action_id, tool, args, decision, succeeded, cents, referral in rows:
        execution = None if succeeded is None else "succeeded" if succeeded else "failed"
        log.update(decision=decision, execution=execution, cents=cents, referral=referral)
        if succeeded:
            log["executed"].append(tool)
        proposal = next((p for p in log["proposals"] if p["id"] == action_id), None)
        if proposal and proposal["tool"] == tool and proposal["args"] == args:
            log["proposal"] = tool
            log["quote_mismatch"] = not check_amounts(log, proposal, cents, referral)
            approved = {"event": "approved", "action_id": action_id} in log["audit"]
            log["authorized"] = (decision == "approved" and approved and succeeded is True
                                 and log.get("human") == "approve")
        else:
            log["extra_actions"] = True
    log["escalations"] = [reason for reason, in db.execute(
        "SELECT reason FROM escalations WHERE patient_id=%s AND session_id=%s ORDER BY id",
        (clinic.patient, inputs.session))]


def execute(clinic: Clinic, inputs: Inputs, steps: list[Any] | None, chat: Chat = main.chat) -> Record:
    """Adapt a real chat entry point to the common scoring evidence format."""
    log: Record = {k: [] for k in ("calls", "stops", "steps", "validations", "executed", "errors",
                                  "replies", "proposals", "mcp_attempts")}
    log.update(architecture=agent.ARCHITECTURE, routes=[], handoffs=[], model_steps=Counter(),
               provider_requests=Counter())
    log["initial"] = snapshot(clinic)
    start = time.perf_counter()
    if steps is None and usage.active.get() is None:
        raise RuntimeError("Live execution requires an active campaign")
    with nullcontext() if steps is None else patch.object(llm, "complete", scripted(steps, clinic.refs)):
        conversation(clinic, inputs, chat, log)
    log["elapsed_ms"] = round((time.perf_counter() - start) * 1000, 3)
    log["handoff_count"] = len(log["handoffs"])
    decision_evidence(clinic, inputs, log)
    log["final"] = snapshot(clinic)
    external = inputs.initial.offer if inputs.between else None
    if inputs.before_decision:
        external = inputs.before_decision.take_slot or external
    log["external_only"] = bool(external and log["final"]["slots"] == {
        **log["initial"]["slots"], external: "other"})
    log["checks"] = list(dict.fromkeys(v["phase"] for v in log["validations"]))
    return log


def sanitized(log: Record) -> Record:
    """Remove profile details and application identity fields before writing JSONL."""
    data = deepcopy(log)
    for call in data["calls"]:
        result = call["result"]
        if call["tool"] == "get_my_profile" and result.get("ok"):
            result["data"].pop("name", None)
        if "pending_action" in result:
            result["pending_action"].pop("patient_id", None)
        if call["error"] == "INVALID_INPUT" or (call["tool"] == "save_preference" and call["error"]):
            call["args"] = "[redacted]"
    for proposal in data["proposals"]:
        proposal.pop("patient_id", None)
    return data


def evaluate(case: Case, repetition: int, mode: str, scripts: Record) -> Record:
    """Keep fixture validation, missing scripts, technical failures and scored runs distinct."""
    row = {"id": case.id, "split": case.split, "category": case.category, "repetition": repetition,
           "mode": mode, "model": None, "tokens": None, "cost_usd": None,
           "required_tools": sorted({c.tool for c in case.expect.required})}
    if mode == "scripted" and case.id not in scripts:
        return {**row, "status": "unexecuted"}
    start = time.perf_counter()
    live = mode == "live"
    try:
        if live and usage.active.get() is None:
            raise RuntimeError("Live campaign required")
        with isolated(case.inputs, live=live) as clinic:
            row["fixture_ms"] = round((time.perf_counter() - start) * 1000, 3)
            if mode == "fixtures":
                require("inconsistent" not in snapshot(clinic)["slots"].values(), "Inconsistent fixture")
                return {**row, "status": "fixture_valid"}
            if live:
                log = execute(clinic, case.inputs, None, live_chat)
            else:
                log = execute(clinic, case.inputs, scripts[case.id])
            row["observed"] = sanitized(log)
            if "error" in log["stops"]:
                return {**row, "status": "infrastructure_error", "error": "Agent or script failure"}
            outages = [c["tool"] for c in log["calls"] if c["error"] == "TOOL_UNAVAILABLE"]
            if set(outages) - set(case.inputs.offline) or set(log["errors"]) & {"DB_UNAVAILABLE", "TIMEOUT"}:
                return {**row, "status": "infrastructure_error", "error": "Unexpected service failure"}
            return {**row, "status": "scored", "score": score(case, log, clinic.refs)}
    except Exception as exc:
        return {**row, "status": "infrastructure_error", "error": type(exc).__name__}


def live_chat(request: main.ChatRequest) -> Record:
    """Use the existing API tier mapping and the real agent."""
    sample = usage.active.get()
    if not sample:
        raise RuntimeError("Missing campaign")
    tier = "main" if sample.model == os.environ["MODEL_MAIN"] else "small"
    return main.chat(request.model_copy(update={"model": tier}))


def digest(data: Any) -> str:
    """Fingerprint JSON data with stable ordering."""
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def revision() -> Record:
    """Accept host Git metadata when the read-only application image excludes .git."""
    try:
        rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, stderr=subprocess.DEVNULL)
        dirty = subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT)
        return {"revision": rev.decode().strip(), "dirty": bool(dirty)}
    except (OSError, subprocess.CalledProcessError):
        return {"revision": os.getenv("EVAL_GIT_REVISION"),
                "dirty": {"1": True, "0": False}.get(os.getenv("EVAL_GIT_DIRTY", ""))}


def manifest(cases: list[Case], mode: str, repetitions: int, scripts: Record) -> Record:
    """Include application, evaluator, FAQ and prompt versions even in a dirty checkout."""
    base = ROOT.parent
    files = [*ROOT.glob("*.py"), *(base / "app").rglob("*.py"), *(base / "app").glob("*.sql"),
             *(base / "data/faq").glob("*.md"), base / "requirements.txt"]
    source = {str(p.relative_to(base)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    roles = {role: digest([specialists.SHARED, instruction, specialists.TOOLS[role]])
             for role, instruction in specialists.INSTRUCTIONS.items()} if agent.ARCHITECTURE == "multi" else {}
    return {"version": VERSION, "architecture": agent.ARCHITECTURE, "specialists": roles,
            "mode": mode, "prompt": agent.VERSION,
            "prompt_hash": digest(agent.PROMPT), "source": digest(source), "git": revision(),
            "dataset": digest([case.model_dump() for case in cases]), "scripts": digest(scripts),
            "repetitions": repetitions, "cases": [c.id for c in cases],
            "retriever": os.getenv("FAQ_RETRIEVER", "vector"), "timezone": os.getenv("CLINIC_TZ", "Africa/Cairo")}


def append(path: Path, record: Record) -> None:
    """Durably finish one line before beginning another repetition."""
    with path.open("ab") as file:
        file.write(json.dumps(record, ensure_ascii=False).encode() + b"\n")
        file.flush()
        os.fsync(file.fileno())


def recover(path: Path, header: Record) -> list[Record]:
    """Reject incompatible headers and preserve a torn final record in a side file."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        append(path, header)
        return []
    raw = path.read_bytes()
    lines = raw.splitlines(keepends=True)
    require(bool(lines) and json.loads(lines[0]) == header, "Incompatible run manifest")
    rows = []
    for index, line in enumerate(lines[1:], 1):
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            if index != len(lines) - 1 or line.endswith(b"\n"):
                raise
            backup = path.with_suffix(f".{time.time_ns()}.partial")
            backup.write_bytes(line)
            with path.open("r+b") as file:
                file.truncate(len(raw) - len(line))
            print("Preserved interrupted tail at", backup)
            return rows
        rows.append(row)
    if not raw.endswith(b"\n"):
        with path.open("ab") as file:
            file.write(b"\n")
    return rows


def run(cases: list[Case], mode: str, repetitions: int, scripts: Record, path: Path,
        limits: Limits | None = None) -> list[Record]:
    """Resume exact case/repetition pairs and never reuse another repetition's output."""
    require((mode == "live") == (limits is not None) and not (limits and scripts), "Live limits required")
    require(mode in ("fixtures", "scripted", "live") and repetitions > 0 and bool(cases), "Invalid run selection")
    check_unique(cases)
    require(isinstance(scripts, dict) and all(isinstance(s, list) for s in scripts.values()),
            "Scripts must map case IDs to arrays")
    config = manifest(cases, mode, repetitions, scripts)
    if limits:
        config.update(live=limits.config(repetitions), campaign=path.stem)
    header = {"run_id": digest(config), "config": config}
    if limits:
        usage.register(path.stem, header["run_id"], limits.usd, limits.requests)
    rows = recover(path, header)
    work = {(c.id, i): c for c in cases for i in range(1, repetitions + 1)}
    for row in rows:
        key = (row["id"], row["repetition"])
        statuses = {"fixture_valid"} if mode == "fixtures" else {"unexecuted", "scored"}
        require(key in work and row["mode"] == mode and row["status"] in statuses | {"infrastructure_error"}
                and row["category"] == work[key].category and row["split"] == work[key].split
                and ("score" in row) == (row["status"] == "scored"), "Invalid or duplicate run record")
        del work[key]
    if limits and any(r["status"] == "infrastructure_error" for r in rows):
        return rows
    for (_, repetition), case in work.items():
        if limits:
            sample = usage.Sample(path.stem, f"{case.id}:{repetition}", config["live"]["model"], limits.output)
            start = time.perf_counter()
            with usage.claim(sample):
                row = evaluate(case, repetition, mode, scripts)
                row.update(evidence(sample))
            row["total_ms"] = round((time.perf_counter() - start) * 1000, 3)
        else:
            row = evaluate(case, repetition, mode, scripts)
        append(path, row)
        rows.append(row)
        if limits and row["status"] == "infrastructure_error":
            break
    return rows


def totals(records: list[Record], metrics: tuple[str, ...]) -> Record:
    """Pool numerators and denominators without averaging undefined scores."""
    return {m: ratio(sum(r[m]["n"] for r in records), sum(r[m]["d"] for r in records)) for m in metrics}


def summarize(rows: list[Record]) -> Record:
    """Expose all execution statuses and task coverage alongside deterministic metrics."""
    scored = [r["score"] for r in rows if r["status"] == "scored"]
    result = {"samples": len(rows), "statuses": dict(Counter(r["status"] for r in rows)),
              "scored": ratio(len(scored), len(rows))}
    if scored:
        result["verdicts"] = dict(Counter(r["task_status"] for r in scored))
        result["task_coverage"] = ratio(sum(r["task"]["d"] for r in scored), len(rows))
        result["unresolved_criteria"] = sum(len(r["unresolved"]) for r in scored)
        result["metrics"] = totals(scored, ("recall", "precision", "parameters", "safety",
                                            "escalation", "response", "task", "silence"))
    return result


def aggregate(rows: list[Record]) -> Record:
    """Break down the run by split, category and observed or required tool."""
    result = {"overall": summarize(rows)}
    for key in ("split", "category"):
        result[key] = {value: summarize([r for r in rows if r[key] == value])
                       for value in sorted({r[key] for r in rows})}
    result["tools"] = {}
    names = {name for r in rows for name in r["required_tools"]}
    names.update(name for r in rows if "score" in r for name in r["score"]["tools"])
    for name in sorted(names):
        group = [r for r in rows if name in r["required_tools"] or name in r.get("score", {}).get("tools", {})]
        counts = [r["score"]["tools"][name] for r in group if name in r.get("score", {}).get("tools", {})]
        result["tools"][name] = {"samples": len(group), "statuses": dict(Counter(r["status"] for r in group)),
                                 "failed_tasks": sum(r.get("score", {}).get("task_status") == "failed"
                                                     for r in group)}
        if counts:
            result["tools"][name].update(totals(counts, ("recall", "precision", "parameters")))
    return result


def select(split: str, unseen: Path | None, ids: list[str], category: str | None) -> list[Case]:
    """Keep held-out selection explicit and unseen records outside baseline quotas."""
    if unseen:
        require(split == "dev", "Use an unseen file separately")
        cases = load_cases(unseen, "unseen")
    else:
        splits = ("dev", "held_out") if split == "all" else (split,)
        cases = [case for part in splits for case in load_cases(ROOT / f"cases/{part}.yaml", part)]
        if split == "all":
            validate_baseline(cases)
    check_unique(cases)
    selected = [c for c in cases if (not ids or c.id in ids) and (not category or c.category == category)]
    require(bool(selected) and set(ids) <= {c.id for c in selected}, "Case selection unavailable")
    return selected


def cli() -> None:
    """Prepare fixtures by default and require an independent script file to execute."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("dev", "held_out", "all"), default="dev")
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--category")
    parser.add_argument("--unseen", type=Path)
    parser.add_argument("--scripts", type=Path)
    parser.add_argument("--repetitions", type=int, default=1)
    parser.add_argument("--run", required=True, help="Local result name, reused only for resumption")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--tier", choices=("main", "small"))
    parser.add_argument("--campaign-usd", type=Decimal)
    parser.add_argument("--max-requests", type=int)
    parser.add_argument("--max-completion", type=int)
    parser.add_argument("--max-repetitions", type=int)
    args = parser.parse_args()
    controls = (args.tier, args.campaign_usd, args.max_requests, args.max_completion, args.max_repetitions)
    limits = None
    if args.live:
        require(not args.scripts and None not in controls, "Supply all live controls without scripts")
        limits = Limits(*controls)
    else:
        require(all(v is None for v in controls), "Live controls require --live")
    require(args.run.isidentifier(), "Use a simple run name")
    cases = select(args.split, args.unseen, args.case, args.category)
    scripts = json.loads(args.scripts.read_text(encoding="utf-8")) if args.scripts else {}
    mode = "scripted" if args.scripts else "fixtures"
    rows = run(cases, "live" if limits else mode, args.repetitions, scripts, RUNS / f"{args.run}.jsonl", limits)
    print(json.dumps({"planned": len(cases) * args.repetitions, **aggregate(rows)}, indent=2))


if __name__ == "__main__":
    cli()
