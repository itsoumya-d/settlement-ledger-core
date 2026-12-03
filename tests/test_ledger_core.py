from pathlib import Path
import json
import random
import pytest

from settlement_ledger_core import (
    ConflictError,
    LedgerError,
    PackNotFoundError,
    PostingLine,
    SettlementLedger,
)
from settlement_ledger_core.bench import run_invariant_benchmark


def test_normal_double_entry_settlement_and_iras_sg_example():
    """Verifies official IRAS S$3.84 -> S$0.35 tax -> S$4.19 settlement balance."""
    ledger = SettlementLedger(country="sg")
    res = ledger.settle_taxable_trade(
        idempotency_key="tx-sg-iras-384",
        net_minor=384,
        clearing_account="cash_clearing",
        revenue_account="fee_revenue",
        tax_account="gst_payable",
    )
    assert res.deduplicated is False
    assert res.net_minor == 384
    assert res.tax_minor == 35
    assert res.gross_minor == 419
    assert res.requires_full_tax_invoice is False
    assert ledger.trial_balance_net() == 0
    assert ledger.account_balance("cash_clearing") == 419
    assert ledger.account_balance("fee_revenue") == -384
    assert ledger.account_balance("gst_payable") == -35


def test_empty_postings_or_zero_amount_rejected():
    ledger = SettlementLedger(country="sg")
    with pytest.raises(LedgerError, match="non-empty"):
        ledger.post("tx-empty", [])
    with pytest.raises(LedgerError, match="positive integer"):
        ledger.settle_taxable_trade("tx-zero", net_minor=0)


def test_malformed_inputs_unbalanced_lines_and_float_rejected():
    ledger = SettlementLedger(country="sg")
    with pytest.raises(LedgerError, match="minor units"):
        PostingLine(account="cash", delta_minor=12.5)  # type: ignore[arg-type]
    with pytest.raises(LedgerError, match="zero"):
        ledger.post(
            "tx-unbalanced",
            [PostingLine("cash", 100), PostingLine("revenue", -90)],
        )
    with pytest.raises(LedgerError, match="idempotency_key"):
        ledger.post("   ", [PostingLine("cash", 10), PostingLine("revenue", -10)])


def test_boundary_simplified_invoice_ceiling_and_idempotency_replay():
    ledger = SettlementLedger(country="sg")
    at_ceiling = ledger.settle_taxable_trade("tx-bound-100000", net_minor=91743)
    # 91743 + round_half_up(91743 * 900 / 10000) = 91743 + 8257 = 100000
    assert at_ceiling.gross_minor == 100000
    assert at_ceiling.requires_full_tax_invoice is False

    above_ceiling = ledger.settle_taxable_trade("tx-bound-100001", net_minor=91744)
    assert above_ceiling.gross_minor > 100000
    assert above_ceiling.requires_full_tax_invoice is True

    replay = ledger.settle_taxable_trade("tx-bound-100001", net_minor=91744)
    assert replay.deduplicated is True
    assert ledger.transaction_count() == 2
    assert ledger.trial_balance_net() == 0

    with pytest.raises(ConflictError, match="different payload"):
        ledger.settle_taxable_trade("tx-bound-100001", net_minor=50000)


def test_dependency_missing_pack_or_corrupt_rules_file_fails_cleanly(tmp_path: Path):
    with pytest.raises(PackNotFoundError, match="Unknown country"):
        SettlementLedger(country="zz")

    bad_dir = tmp_path / "packs" / "sg"
    bad_dir.mkdir(parents=True)
    (bad_dir / "rules.json").write_text("{corrupt-json", encoding="utf-8")
    with pytest.raises(PackNotFoundError, match="Invalid"):
        SettlementLedger(country="sg", packs_dir=tmp_path / "packs")


def test_property_invariant_zero_sum_across_500_random_ops():
    ledger = SettlementLedger(country="sg")
    rng = random.Random(20261203)
    for idx in range(250):
        amt = rng.randint(10, 500_000)
        ledger.settle_taxable_trade(f"op-{idx}", net_minor=amt)
        # Replay random earlier key to assert idempotency never alters balance
        prev = f"op-{rng.randint(0, idx)}"
        ledger.settle_taxable_trade(prev, net_minor=ledger._recorded_net[prev])
        assert ledger.trial_balance_net() == 0

    bench = run_invariant_benchmark(n_ops=500, seed=42)
    assert bench["baseline_naive_drift_errors"] > 0
    assert bench["ledger_drift_errors"] == 0
    assert bench["ledger_duplicate_writes"] == 0
    assert bench["trial_balance_net"] == 0
