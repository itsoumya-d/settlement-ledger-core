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


NL_VAT_RATES_URL = "https://business.gov.nl/finance-and-taxes/vat/vat-rates-and-exemptions/"
NL_ROUNDING_URL = "https://www.belastingdienst.nl/wps/wcm/connect/bldcontentnl/belastingdienst/zakelijk/btw/administratie_bijhouden/facturen_maken/btw-bedrag_afronden"
NL_SIMPLIFIED_URL = "https://www.belastingdienst.nl/wps/wcm/connect/bldcontentnl/belastingdienst/zakelijk/btw/administratie_bijhouden/facturen_maken/factuureisen/aangepaste_regels_facturen/vereenvoudigde_factuur"
NL_INVOICE_REQ_URL = "https://business.gov.nl/regulations/invoice-requirements/"


def test_nl_vat_21_percent_and_half_up_cent_rounding():
    """Official NL 21% general tariff + Belastingdienst arithmetic half-up whole-cent rounding.

    source_url: https://business.gov.nl/finance-and-taxes/vat/vat-rates-and-exemptions/
    source_url: https://www.belastingdienst.nl/wps/wcm/connect/bldcontentnl/belastingdienst/zakelijk/btw/administratie_bijhouden/facturen_maken/btw-bedrag_afronden
    """
    ledger = SettlementLedger(country="nl")
    assert ledger.rate_bps == 2100
    assert any(r["source_url"] == NL_VAT_RATES_URL for r in ledger.pack["rules"])

    # Exact half-cent boundary: 250 * 21% = 52.5 cents -> rounds up to 53 cents
    half_up = ledger.settle_taxable_trade("nl-halfup-250", net_minor=250, tax_account="btw_payable")
    assert half_up.tax_minor == 53
    assert half_up.gross_minor == 303

    # Exact whole-cent: EUR 100.00 net -> EUR 21.00 BTW -> EUR 121.00 gross (requires full invoice > EUR 100)
    full = ledger.settle_taxable_trade("nl-10000", net_minor=10000, tax_account="btw_payable")
    assert full.tax_minor == 2100
    assert full.gross_minor == 12100
    assert full.requires_full_tax_invoice is True
    assert ledger.trial_balance_net() == 0


def test_nl_simplified_invoice_100_eur_ceiling():
    """Official Belastingdienst simplified invoice ceiling (max EUR 100.00 incl. VAT = 10000 minor units).

    source_url: https://www.belastingdienst.nl/wps/wcm/connect/bldcontentnl/belastingdienst/zakelijk/btw/administratie_bijhouden/facturen_maken/factuureisen/aangepaste_regels_facturen/vereenvoudigde_factuur
    """
    ledger = SettlementLedger(country="nl")
    assert any(r["source_url"] == NL_SIMPLIFIED_URL for r in ledger.pack["rules"])

    # 8264 * 1.21 = 8264 + 1735 = 9999 <= 10000 -> simplified invoice allowed
    below = ledger.settle_taxable_trade("nl-simp-9999", net_minor=8264, tax_account="btw_payable")
    assert below.gross_minor == 9999
    assert below.requires_full_tax_invoice is False

    # 8265 * 21% = 1735.65 -> 1736 -> gross 10001 > 10000 -> full VAT invoice required
    above = ledger.settle_taxable_trade("nl-full-10001", net_minor=8265, tax_account="btw_payable")
    assert above.gross_minor == 10001
    assert above.requires_full_tax_invoice is True
    assert ledger.trial_balance_net() == 0


def test_nl_item_by_item_vs_subtotal_rounding_methods():
    """Official Belastingdienst two permitted rounding methods: per line item vs invoice subtotal.

    source_url: https://www.belastingdienst.nl/wps/wcm/connect/bldcontentnl/belastingdienst/zakelijk/btw/administratie_bijhouden/facturen_maken/btw-bedrag_afronden
    """
    l_item = SettlementLedger(country="nl")
    assert any(r["source_url"] == NL_ROUNDING_URL for r in l_item.pack["rules"])
    # Two items of 50 cents: 50 * 0.21 = 10.5 -> rounds half-up to 11 cents each = 22 cents total
    r_item = l_item.settle_taxable_items("nl-items", [50, 50], method="item_by_item", tax_account="btw_payable")
    assert r_item.net_minor == 100
    assert r_item.tax_minor == 22
    assert r_item.gross_minor == 122
    assert l_item.trial_balance_net() == 0

    # Same two items on subtotal: 100 * 0.21 = 21 cents exact
    l_sub = SettlementLedger(country="nl")
    r_sub = l_sub.settle_taxable_items("nl-sub", [50, 50], method="subtotal", tax_account="btw_payable")
    assert r_sub.net_minor == 100
    assert r_sub.tax_minor == 21
    assert r_sub.gross_minor == 121
    assert l_sub.trial_balance_net() == 0


def test_nl_rectifying_credit_note_and_idempotency():
    """Official Netherlands rectifying credit invoice reversal and replay protection.

    source_url: https://business.gov.nl/regulations/invoice-requirements/
    """
    ledger = SettlementLedger(country="nl")
    assert any(r["source_url"] == NL_INVOICE_REQ_URL for r in ledger.pack["rules"])
    ledger.settle_taxable_items("nl-inv-1", [10000], tax_account="btw_payable")
    cn = ledger.post_credit_note("nl-cn-1", net_minor=10000, tax_minor=2100, tax_account="btw_payable")
    assert cn.gross_minor == -12100
    assert ledger.account_balance("cash_clearing") == 0
    assert ledger.account_balance("fee_revenue") == 0
    assert ledger.account_balance("btw_payable") == 0
    assert ledger.trial_balance_net() == 0

    replay = ledger.post_credit_note("nl-cn-1", net_minor=10000, tax_minor=2100, tax_account="btw_payable")
    assert replay.deduplicated is True
    with pytest.raises(ConflictError, match="different payload"):
        ledger.post_credit_note("nl-cn-1", net_minor=5000, tax_minor=1050, tax_account="btw_payable")


def test_sources_lock_matches_all_country_packs():
    root = Path(__file__).resolve().parent.parent
    lock = json.loads((root / "sources.lock.json").read_text(encoding="utf-8"))["sources"]
    by_pair = {(row["country"], row["rule_id"]): row for row in lock}
    for code in ("sg", "nl", "gb"):
        pack = json.loads((root / "packs" / code / "rules.json").read_text(encoding="utf-8"))
        for rule in pack["rules"]:
            entry = by_pair.get((code, rule["id"]))
            assert entry is not None, f"Missing lock entry for {code}/{rule['id']}"
            assert entry["source_url"] == rule["source_url"]
            assert entry["checked_on"] == rule["checked_on"]


GB_VAT_RATES_URL = "https://www.gov.uk/vat-rates"
GB_NOTICE_700_URL = "https://www.gov.uk/guidance/vat-guide-notice-700"


def test_gb_standard_vat_20_percent_and_penny_rounding():
    """Official GOV.UK 20% standard VAT rate + HMRC Notice 700 para 17.5.1 penny rounding.

    source_url: https://www.gov.uk/vat-rates
    source_url: https://www.gov.uk/guidance/vat-guide-notice-700
    """
    ledger = SettlementLedger(country="gb")
    assert ledger.rate_bps == 2000
    assert any(r["source_url"] == GB_VAT_RATES_URL for r in ledger.pack["rules"])

    # GBP 100.00 net -> GBP 20.00 VAT -> GBP 120.00 gross (under £250 simplified ceiling)
    inv = ledger.settle_taxable_trade("gb-10000", net_minor=10000, tax_account="vat_payable")
    assert inv.tax_minor == 2000
    assert inv.gross_minor == 12000
    assert inv.requires_full_tax_invoice is False

    # HMRC para 17.5.1 rounding to nearest 1 penny: 434p * 20% = 86.8p -> 87p VAT
    rounded = ledger.settle_taxable_trade("gb-round-434", net_minor=434, tax_account="vat_payable")
    assert rounded.tax_minor == 87
    assert rounded.gross_minor == 521
    assert ledger.trial_balance_net() == 0


def test_gb_simplified_invoice_250_gbp_ceiling():
    """HMRC Notice 700 para 16.6.1 simplified VAT invoice threshold (£250.00 = 25000 pence).

    source_url: https://www.gov.uk/guidance/vat-guide-notice-700
    """
    ledger = SettlementLedger(country="gb")
    assert any(r["source_url"] == GB_NOTICE_700_URL for r in ledger.pack["rules"])

    # 20833p net + round(20833 * 0.20 = 4166.6 -> 4167p) = 25000p exact ceiling
    at_limit = ledger.settle_taxable_trade("gb-simp-25000", net_minor=20833, tax_account="vat_payable")
    assert at_limit.gross_minor == 25000
    assert at_limit.requires_full_tax_invoice is False

    # 20834p net + 4167p = 25001p > 25000p -> full VAT invoice required
    above = ledger.settle_taxable_trade("gb-full-25001", net_minor=20834, tax_account="vat_payable")
    assert above.gross_minor == 25001
    assert above.requires_full_tax_invoice is True
    assert ledger.trial_balance_net() == 0


def test_gb_item_by_item_vs_subtotal_rounding():
    """HMRC Notice 700 para 17.5.1 per-line vs invoice-total rounding methods.

    source_url: https://www.gov.uk/guidance/vat-guide-notice-700
    """
    l_item = SettlementLedger(country="gb")
    r_item = l_item.settle_taxable_items("gb-items", [103, 103], method="item_by_item", tax_account="vat_payable")
    # 103 * 20% = 20.6 -> 21p each -> 42p VAT total
    assert r_item.net_minor == 206
    assert r_item.tax_minor == 42
    assert r_item.gross_minor == 248
    assert l_item.trial_balance_net() == 0

    l_sub = SettlementLedger(country="gb")
    r_sub = l_sub.settle_taxable_items("gb-sub", [103, 103], method="subtotal", tax_account="vat_payable")
    # 206 * 20% = 41.2 -> 41p VAT total
    assert r_sub.net_minor == 206
    assert r_sub.tax_minor == 41
    assert r_sub.gross_minor == 247
    assert l_sub.trial_balance_net() == 0


def test_gb_credit_note_adjustment_and_idempotency():
    """HMRC Notice 700 para 18.2 credit note output tax adjustment & replay safety.

    source_url: https://www.gov.uk/guidance/vat-guide-notice-700
    """
    ledger = SettlementLedger(country="gb")
    ledger.settle_taxable_items("gb-inv-1", [10000], tax_account="vat_payable")
    cn = ledger.post_credit_note("gb-cn-1", net_minor=10000, tax_minor=2000, tax_account="vat_payable")
    assert cn.gross_minor == -12000
    assert ledger.account_balance("cash_clearing") == 0
    assert ledger.account_balance("fee_revenue") == 0
    assert ledger.account_balance("vat_payable") == 0
    assert ledger.trial_balance_net() == 0

    replay = ledger.post_credit_note("gb-cn-1", net_minor=10000, tax_minor=2000, tax_account="vat_payable")
    assert replay.deduplicated is True
    with pytest.raises(ConflictError, match="different payload"):
        ledger.post_credit_note("gb-cn-1", net_minor=5000, tax_minor=1000, tax_account="vat_payable")


def test_gb_govuk_reduced_rate_5_percent_worked_example():
    """Official GOV.UK 5% reduced VAT rate (home energy / children's car seats).

    source_url: https://www.gov.uk/vat-rates
    """
    ledger = SettlementLedger(country="gb")
    res = ledger.settle_taxable_trade("gb-red-10000", net_minor=10000, tax_account="vat_payable", rate_tier="reduced")
    assert res.tax_minor == 500
    assert res.gross_minor == 10500
    assert ledger.trial_balance_net() == 0


def test_gb_govuk_zero_rate_0_percent_and_invalid_tier_rejected():
    """Official GOV.UK 0% zero-rated supply (children's clothes / food) and unknown rate_tier refusal.

    source_url: https://www.gov.uk/vat-rates
    """
    ledger = SettlementLedger(country="gb")
    res = ledger.settle_taxable_items("gb-zero-2500", [1500, 1000], tax_account="vat_payable", rate_tier="zero")
    assert res.net_minor == 2500
    assert res.tax_minor == 0
    assert res.gross_minor == 2500
    assert ledger.trial_balance_net() == 0
    with pytest.raises(LedgerError, match="Unsupported VAT/GST rate_tier"):
        ledger.settle_taxable_trade("gb-bad-tier", net_minor=1000, rate_tier="exempt_custom")


def test_gb_govuk_vat_registration_90000_threshold_boundary():
    """Official GOV.UK GBP 90,000 rolling 12-month VAT registration threshold & sources lock parity.

    source_url: https://www.gov.uk/register-for-vat
    """
    ledger = SettlementLedger(country="gb")
    assert ledger.requires_vat_registration(9_000_000) is False
    assert ledger.requires_vat_registration(9_000_001) is True
    with pytest.raises(LedgerError, match="non-negative integer"):
        ledger.requires_vat_registration(-1)
    lock_data = json.loads((Path(__file__).resolve().parent.parent / "sources.lock.json").read_text(encoding="utf-8"))
    lock_ids = {s["rule_id"] for s in lock_data["sources"] if s["country"] == "gb"}
    assert {"GB-VAT-REDUCED-RATE-005", "GB-VAT-ZERO-RATE-006", "GB-VAT-REGISTRATION-007"}.issubset(lock_ids)
