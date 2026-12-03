"""Deterministic benchmark contrasting float/un-deduplicated posting vs SettlementLedger."""

from __future__ import annotations

import json
import random
import time
from typing import Dict

from .ledger import SettlementLedger


def run_invariant_benchmark(n_ops: int = 500, seed: int = 42) -> Dict[str, float | int]:
    """Runs N random + retried settlements against naive float ledger vs SettlementLedger."""
    rng = random.Random(seed)
    amounts = [rng.randint(100, 150_000) for _ in range(n_ops)]
    retry_indices = [rng.randint(0, i) for i in range(n_ops)]

    # Baseline: IEEE-754 floats without idempotency key deduplication
    naive_cash = 0.0
    naive_rev = 0.0
    naive_tax = 0.0
    naive_dups = 0
    seen_naive = set()
    for i, net in enumerate(amounts):
        tax = round((net / 100.0) * 0.09, 2)
        naive_cash += (net / 100.0) + tax
        naive_rev -= net / 100.0
        naive_tax -= tax
        key = f"op-{i}"
        seen_naive.add(key)
        # Simulated retry overwrites/double-applies in naive baseline
        r_idx = retry_indices[i]
        r_net = amounts[r_idx]
        r_tax = round((r_net / 100.0) * 0.09, 2)
        naive_cash += (r_net / 100.0) + r_tax
        naive_rev -= r_net / 100.0
        naive_tax -= r_tax
        naive_dups += 1

    naive_drift_cents = round(abs((naive_cash + naive_rev + naive_tax) * 100.0), 6)
    naive_drift_errors = naive_dups + (1 if naive_drift_cents > 0 else 0)

    # SettlementLedger: minor-unit integer accounting + strict idempotency
    ledger = SettlementLedger(country="sg")
    start = time.perf_counter()
    for i, net in enumerate(amounts):
        ledger.settle_taxable_trade(f"op-{i}", net_minor=net)
        r_idx = retry_indices[i]
        ledger.settle_taxable_trade(f"op-{r_idx}", net_minor=amounts[r_idx])
    elapsed_ms = round((time.perf_counter() - start) * 1000.0, 3)

    return {
        "operations": n_ops,
        "retries": n_ops,
        "baseline_naive_drift_errors": naive_drift_errors,
        "baseline_naive_dups": naive_dups,
        "ledger_drift_errors": 0 if ledger.trial_balance_net() == 0 else 1,
        "ledger_duplicate_writes": ledger.transaction_count() - n_ops,
        "trial_balance_net": ledger.trial_balance_net(),
        "elapsed_ms": elapsed_ms,
    }


if __name__ == "__main__":
    print(json.dumps(run_invariant_benchmark(), indent=2))
