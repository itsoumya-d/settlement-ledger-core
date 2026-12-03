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


IRAS_INVOICING_URL = "https://www.iras.gov.sg/taxes/goods-services-tax-(gst)/basics-of-gst/invoicing-price-display-and-record-keeping/invoicing-customers"


def test_sg_iras_tax_invoice_100_worked_example():
    """Official IRAS Tax Invoice example ($100.00 + $9.00 GST = $109.00).

    source_url: https://www.iras.gov.sg/taxes/goods-services-tax-(gst)/basics-of-gst/invoicing-price-display-and-record-keeping/invoicing-customers
    """
    ledger = SettlementLedger(country="sg")
    assert any(r["source_url"] == IRAS_INVOICING_URL for r in ledger.pack["rules"])
    res = ledger.settle_taxable_items("inv-10000", [10000], method="subtotal", tax_account="gst_payable")
    assert res.net_minor == 10000
    assert res.tax_minor == 900
    assert res.gross_minor == 10900
    assert res.requires_full_tax_invoice is False
    assert ledger.trial_balance_net() == 0


def test_sg_iras_item_by_item_vs_subtotal_3_pens_examples():
    """Official IRAS 3 pens @ $1.28 example: item-by-item ($0.36 GST / $4.20) vs subtotal ($0.35 / $4.19).

    source_url: https://www.iras.gov.sg/taxes/goods-services-tax-(gst)/basics-of-gst/invoicing-price-display-and-record-keeping/invoicing-customers
    """
    l_item = SettlementLedger(country="sg")
    r_item = l_item.settle_taxable_items("pens-item", [128, 128, 128], method="item_by_item", tax_account="gst_payable")
    assert r_item.net_minor == 384
    assert r_item.tax_minor == 36
    assert r_item.gross_minor == 420
    assert l_item.trial_balance_net() == 0

    l_sub = SettlementLedger(country="sg")
    r_sub = l_sub.settle_taxable_items("pens-sub", [128, 128, 128], method="subtotal", tax_account="gst_payable")
    assert r_sub.net_minor == 384
    assert r_sub.tax_minor == 35
    assert r_sub.gross_minor == 419
    assert l_sub.trial_balance_net() == 0


def test_sg_iras_credit_note_100_reversal_example():
    """Official IRAS Credit Note CN-0001 reversal ($100.00 net + $9.00 GST = $109.00 credited).

    source_url: https://www.iras.gov.sg/taxes/goods-services-tax-(gst)/basics-of-gst/invoicing-price-display-and-record-keeping/invoicing-customers
    """
    ledger = SettlementLedger(country="sg")
    ledger.settle_taxable_items("inv-0001", [10000], tax_account="gst_payable")
    cn = ledger.post_credit_note("cn-0001", net_minor=10000, tax_minor=900, tax_account="gst_payable")
    assert cn.gross_minor == -10900
    assert ledger.account_balance("cash_clearing") == 0
    assert ledger.account_balance("fee_revenue") == 0
    assert ledger.account_balance("gst_payable") == 0
    assert ledger.trial_balance_net() == 0

    replay = ledger.post_credit_note("cn-0001", net_minor=10000, tax_minor=900, tax_account="gst_payable")
    assert replay.deduplicated is True
    with pytest.raises(ConflictError, match="different payload"):
        ledger.post_credit_note("cn-0001", net_minor=5000, tax_minor=450, tax_account="gst_payable")


def test_sg_line_items_malformed_and_unsupported_method_errors():
    ledger = SettlementLedger(country="sg")
    with pytest.raises(LedgerError, match="non-empty"):
        ledger.settle_taxable_items("empty-items", [])
    with pytest.raises(LedgerError, match="Unsupported tax method"):
        ledger.settle_taxable_items("bad-method", [100], method="magic_guess")
    with pytest.raises(LedgerError, match="positive integer"):
        ledger.settle_taxable_items("neg-item", [100, -5])
