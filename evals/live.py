"""Explicit paid-run controls and ledger evidence. No model calls originate here."""

import os
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app import usage


@dataclass(frozen=True)
class Limits:
    """Require all campaign controls together."""

    tier: str
    usd: Decimal
    requests: int
    output: int
    repetitions: int

    def config(self, repetitions: int) -> dict[str, Any]:
        """Bind pricing and model identity to the resume fingerprint."""
        if (self.tier not in ("main", "small") or not self.usd.is_finite()
                or not 0 < self.usd <= usage.ceiling() or self.requests < 1
                or not 0 < repetitions <= self.repetitions):
            raise ValueError("Invalid live limits")
        tier = self.tier.upper()
        model = os.environ[f"MODEL_{tier}"]
        hold = usage.maximum(model, tier, self.output)
        if self.usd < hold:
            raise ValueError(f"Campaign must cover at least {hold} USD")
        return dict(tier=self.tier, model=model, usd=str(self.usd), requests=self.requests,
                    output=self.output, max_repetitions=self.repetitions, reservation=str(hold),
                    rates=list(usage.PRICES[model]), ceiling=str(usage.ceiling()),
                    rpm=os.environ[f"LLM_MAX_RPM_{tier}"], effort=os.environ["LLM_REASONING_EFFORT"])


def evidence(sample: usage.Sample) -> dict[str, Any]:
    """Report missing costs and incomplete timings without inventing zero usage."""
    with usage.ledger() as db:
        rows = db.execute("""
            SELECT provider_model, prompt_tokens, completion_tokens, cost, latency_ms, retry, status
            FROM attempts WHERE campaign=%s AND sample=%s ORDER BY id
        """, (sample.campaign, sample.key)).fetchall()
    models = list(dict.fromkeys(r[0] for r in rows if r[0]))
    complete = all(r[3] is not None for r in rows)
    settled = [r for r in rows if r[6] == "settled"]
    tokens = None
    if complete and settled:
        tokens = {"input": sum(r[1] for r in settled), "output": sum(r[2] for r in settled)}
    return dict(model=models[0] if len(models) == 1 else None, provider_models=models,
                requests=len(rows), retries=sum(r[5] > 0 for r in rows),
                attempt_statuses=[r[6] for r in rows], tokens=tokens,
                cost_usd=str(sum(r[3] for r in rows)) if complete and rows else None,
                provider_ms=sum(r[4] for r in rows) if rows and all(r[4] is not None for r in rows) else None)
