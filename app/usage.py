import os
from decimal import Decimal

from app.db import connect


def check_budget() -> None:
    """Check spending across both models before each provider request."""
    with connect() as db:
        spent, = db.execute("SELECT coalesce(sum(est_cost_usd), 0) FROM llm_calls").fetchone()
    if spent >= Decimal(os.environ["LLM_BUDGET_USD"]):
        raise RuntimeError("BUDGET_EXHAUSTED: The configured LLM budget has been reached.")


def record(model: str, tier: str, session_id: str, usage: dict[str, int], ms: int) -> None:
    """Price input and output once, including cached and reasoning tokens."""
    prompt = usage["prompt_tokens"]
    completion = usage["completion_tokens"]
    cost = (
        prompt * Decimal(os.environ[f"PRICE_{tier}_IN"])
        + completion * Decimal(os.environ[f"PRICE_{tier}_OUT"])
    ) / 1_000_000
    with connect() as db:
        db.execute("""
            INSERT INTO llm_calls
            (model, session_id, prompt_tokens, completion_tokens, latency_ms, est_cost_usd)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (model, session_id, prompt, completion, ms, cost))


def report() -> None:
    """Print cumulative model usage and estimated cost in dollars."""
    print("model calls prompt_tokens completion_tokens total_tokens est_cost_usd")
    with connect() as db:
        for row in db.execute("""
            SELECT model, count(*), sum(prompt_tokens), sum(completion_tokens),
                   sum(prompt_tokens + completion_tokens), sum(est_cost_usd)
            FROM llm_calls GROUP BY model ORDER BY model
        """):
            print(*row)


if __name__ == "__main__":
    report()
