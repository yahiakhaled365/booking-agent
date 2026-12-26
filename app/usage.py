"""Durable forward spending, independent of clinic transactions and search paths."""

import os
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal
from pathlib import Path
from typing import Iterator, NamedTuple

from psycopg import Connection, sql

from app.db import connect
from app import telemetry

SCHEMA = "accounting"
CONTEXT = 131072
PRICES = {"qwen-3.8-27b": ("0.99", "1.49"), "gpt-oss-120b": ("0.35", "0.75")}


class Sample(NamedTuple):
    """Scope a live evaluation to one durable campaign and repetition."""

    campaign: str
    key: str
    model: str
    output: int


active: ContextVar[Sample | None] = ContextVar("active", default=None)


def ceiling() -> Decimal:
    """Reject missing, nonfinite or disabled budgets."""
    value = Decimal(os.environ["LLM_BUDGET_USD"])
    if not value.is_finite() or value <= 0:
        raise RuntimeError("Invalid spending ceiling")
    return value


@contextmanager
def ledger(initialize: bool = False) -> Iterator[Connection]:
    """Commit independently and exclude public and temporary clinic tables."""
    schema = sql.Identifier(SCHEMA)
    with connect() as db:
        if initialize:
            db.execute("SELECT pg_advisory_xact_lock(90701)")
            db.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(schema))
        db.execute(sql.SQL("SET LOCAL search_path TO {}").format(schema))
        if initialize:
            db.execute(Path(__file__).with_name("accounting.sql").read_text())
            db.execute("INSERT INTO budget(ceiling) VALUES (%s) ON CONFLICT DO NOTHING", (ceiling(),))
        yield db


def price(model: str, prompt: int, output: int) -> Decimal:
    """Use the approved model rates once for all billable tokens."""
    if model not in PRICES:
        raise RuntimeError("Unknown model pricing")
    incoming, outgoing = map(Decimal, PRICES[model])
    return (prompt * incoming + output * outgoing) / 1_000_000


def maximum(model: str, tier: str, output: int) -> Decimal:
    """Fail closed on configuration drift before reserving the full input bound."""
    amount = price(model, CONTEXT, output)
    rates = tuple(Decimal(os.environ[f"PRICE_{tier}_{side}"]) for side in ("IN", "OUT"))
    if (os.environ[f"MODEL_{tier}"] != model or rates != tuple(map(Decimal, PRICES[model]))
            or not 0 < output <= min(CONTEXT, int(os.environ["LLM_MAX_OUTPUT_TOKENS"]))):
        raise RuntimeError("Unverified model pricing or completion limit")
    return amount


def register(name: str, fingerprint: str, limit: Decimal, requests: int) -> None:
    """Pin campaign limits and identity across files, hosts and restarts."""
    with ledger() as db:
        db.execute("INSERT INTO campaigns VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                   (name, fingerprint, limit, requests))
        row = db.execute("SELECT fingerprint, ceiling, max_requests FROM campaigns WHERE name=%s",
                         (name,)).fetchone()
        if row != (fingerprint, limit, requests):
            raise RuntimeError("Incompatible campaign")


@contextmanager
def claim(sample: Sample) -> Iterator[None]:
    """Refuse to replay interrupted samples even when the JSONL tail was lost."""
    with ledger() as db:
        if not db.execute("INSERT INTO samples VALUES (%s,%s) ON CONFLICT DO NOTHING",
                          (sample.campaign, sample.key)).rowcount:
            raise RuntimeError("Sample already claimed, inspect ledger before continuing")
    token = active.set(sample)
    try:
        yield
    finally:
        active.reset(token)


def check_campaign(db: Connection, name: str, amount: Decimal) -> None:
    """Count rejected attempts and retries against the request limit too."""
    limit, requests = db.execute("SELECT ceiling,max_requests FROM campaigns WHERE name=%s",
                                 (name,)).fetchone()
    count, used = db.execute(
        "SELECT count(*),coalesce(sum(coalesce(cost,reserved)),0) FROM attempts WHERE campaign=%s",
        (name,)).fetchone()
    if count >= requests or used + amount > limit:
        raise RuntimeError("CAMPAIGN_EXHAUSTED")


def reserve(model: str, tier: str, output: int, retry: int) -> int:
    """Serialize admission using one row lock and commit before dispatch."""
    sample = active.get()
    amount = maximum(model, tier, output)
    with ledger() as db:
        stored, = db.execute("SELECT ceiling FROM budget FOR UPDATE").fetchone()
        spent, held = db.execute("SELECT spent,held FROM balance").fetchone()
        # Patients share the budget, so open holds count as spent. Paid evaluations still run alone.
        unknown, = db.execute("SELECT count(*) FROM attempts WHERE status='uncertain'").fetchone()
        if unknown or (sample and held):
            raise RuntimeError("ACCOUNTING_PENDING: inspect outstanding reservation")
        if spent + held + amount > min(stored, ceiling()):
            raise RuntimeError("BUDGET_EXHAUSTED: insufficient remaining budget")
        name = key = None
        if sample:
            if model != sample.model or output != sample.output:
                raise RuntimeError("Campaign configuration mismatch")
            name, key = sample.campaign, sample.key
            check_campaign(db, name, amount)
        return db.execute("""
            INSERT INTO attempts(campaign,sample,model,max_output,retry,reserved)
            VALUES (%s,%s,%s,%s,%s,%s) RETURNING id
        """, (name, key, model, output, retry, amount)).fetchone()[0]


def finish(attempt: int, ms: int, status: str, model: str | None = None,
           prompt: int | None = None, output: int | None = None) -> None:
    """Settle exactly once or retain the entire hold for manual investigation."""
    with ledger() as db:
        expected, cap = db.execute("SELECT model,max_output FROM attempts WHERE id=%s",
                                   (attempt,)).fetchone()
        cost = None
        if status == "rejected":
            cost = Decimal(0)
        elif status == "settled":
            if (expected != model or type(prompt) is not int or type(output) is not int
                    or not 0 < prompt <= CONTEXT or not 0 <= output <= cap):
                status = "uncertain"
            else:
                cost = price(expected, prompt, output)
        changed = db.execute("""
            UPDATE attempts SET status=%s,provider_model=%s,prompt_tokens=%s,completion_tokens=%s,
                latency_ms=%s,cost=%s WHERE id=%s AND status='pending'
        """, (status, model, prompt, output, ms, cost, attempt)).rowcount
        if changed != 1:
            raise RuntimeError("Reservation already reconciled")
    if (fields := telemetry.current.get()) is not None:
        fields["provider_ms"] = ms
    if status == "settled":
        telemetry.settled(expected, prompt, output, float(cost))
    if status == "uncertain":
        raise RuntimeError(f"ACCOUNTING_UNCERTAIN: inspect reservation {attempt} for {expected}")


def report() -> None:
    """Keep earlier clinic charges separate from the forward ledger."""
    with connect() as db:
        print("Historical clinic calls and cost", db.execute(
            "SELECT count(*),coalesce(sum(est_cost_usd),0) FROM llm_calls").fetchone())
    with ledger() as db:
        print("Forward ceiling, spent, held, remaining", db.execute(
            "SELECT ceiling,spent,held,remaining FROM balance").fetchone())
        for row in db.execute("""
            SELECT model,count(*),sum(prompt_tokens),sum(completion_tokens),sum(cost)
            FROM attempts GROUP BY model ORDER BY model
        """):
            print(*row)


if __name__ == "__main__":
    if sys.argv[1:] == ["--init"]:
        with ledger(initialize=True):
            print("Forward ledger initialized")
    else:
        report()
