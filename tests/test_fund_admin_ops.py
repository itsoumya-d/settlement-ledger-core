"""Comprehensive tests for private-market Admin Intake routing, capital call reconciliation, and LPA waterfalls."""

from __future__ import annotations

import random

import pytest

from settlement_ledger_core import (
    AdminIntakeRouter,
    BankDeposit,
    CapitalCallReconciler,
    ConflictError,
    FundAdminError,
    IntakeConflictError,
    IntakeMessage,
    InvestorCommitment,
    LPAWaterfallTerms,
    allocate_prorata_minor,
    run_european_waterfall,
)


def test_prorata_allocation_largest_remainder_exact_penny_conservation() -> None:
    alloc = allocate_prorata_minor(
        10_000,
        [("lp_a", 1), ("lp_b", 1), ("lp_c", 1)],
    )
    assert sum(alloc.values()) == 10_000
    assert alloc == {"lp_a": 3334, "lp_b": 3333, "lp_c": 3333}
    assert allocate_prorata_minor(0, [("lp_a", 50)]) == {"lp_a": 0}


def test_prorata_validation_rejects_empty_duplicate_float_and_zero_weights() -> None:
    with pytest.raises(FundAdminError):
        allocate_prorata_minor(100, [])
    with pytest.raises(FundAdminError):
        allocate_prorata_minor(100, [("lp_a", 1), ("lp_a", 2)])
    with pytest.raises(FundAdminError):
        allocate_prorata_minor(100, [("lp_a", 0)])
    with pytest.raises(FundAdminError):
        allocate_prorata_minor(10.5, [("lp_a", 1)])  # type: ignore[arg-type]


def test_admin_intake_routing_security_high_risk_and_background_agent() -> None:
    router = AdminIntakeRouter(
        approved_emails=["ops@northbridge-gp.example"],
        approved_domains=["alpine-lp.example"],
    )

    # Unverified sender fails closed to security quarantine.
    spoof = router.route(
        IntakeMessage(
            message_id="msg-1",
            sender_email="attacker@evil.example",
            recipient_mailbox="ir@fund.local",
            subject="Statement copy",
            body_text="Please send my quarterly statement",
            investor_id="lp_1",
        )
    )
    assert spoof.route == "security_quarantine"
    assert not spoof.approved_sender
    assert spoof.requires_human_approval

    # High-risk wire instruction change always requires human review even from an approved domain.
    wire = router.route(
        IntakeMessage(
            message_id="msg-2",
            sender_email="cfo@alpine-lp.example",
            recipient_mailbox="ir@fund.local",
            subject="Updated bank account",
            body_text="Please update our wire instruction and IBAN for next distribution.",
            investor_id="lp_1",
        )
    )
    assert wire.route == "human_review"
    assert wire.requires_human_approval
    assert wire.approved_sender

    # Routine statement copy from approved sender with investor_id dispatches to background agent.
    stmt = router.route(
        IntakeMessage(
            message_id="msg-3",
            sender_email="cfo@alpine-lp.example",
            recipient_mailbox="ir@fund.local",
            subject="Q3 Statement Copy",
            body_text="Could you forward a capital account statement for Fund II?",
            investor_id="lp_1",
        )
    )
    assert stmt.route == "background_agent"
    assert stmt.target_mailbox == "statements-agent@intake.local"
    assert not stmt.requires_human_approval
    assert not stmt.deduplicated

    # Replaying identical message_id is idempotent.
    replay = router.route(
        IntakeMessage(
            message_id="msg-3",
            sender_email="CFO@ALPINE-LP.EXAMPLE",
            recipient_mailbox="ir@fund.local",
            subject="Q3 Statement Copy",
            body_text="Could you forward a capital account statement for Fund II?",
            investor_id="lp_1",
        )
    )
    assert replay.deduplicated
    assert replay.digest == stmt.digest

    # Replaying same message_id with mutated body raises IntakeConflictError.
    with pytest.raises(IntakeConflictError):
        router.route(
            IntakeMessage(
                message_id="msg-3",
                sender_email="cfo@alpine-lp.example",
                recipient_mailbox="ir@fund.local",
                subject="Q3 Statement Copy",
                body_text="Change bank account instead",
                investor_id="lp_1",
            )
        )


def test_admin_intake_kyc_missing_attachment_or_investor_escalates() -> None:
    router = AdminIntakeRouter(approved_domains=["lp.example"])
    no_attach = router.route(
        IntakeMessage(
            message_id="msg-kyc-1",
            sender_email="admin@lp.example",
            recipient_mailbox="kyc@fund.local",
            subject="KYC document",
            body_text="Attached updated passport for KYC review.",
            investor_id="lp_9",
            attachments=(),
        )
    )
    assert no_attach.route == "human_review"
    assert "missing_investor_id_or_kyc_attachment" in no_attach.reasons

    with_attach = router.route(
        IntakeMessage(
            message_id="msg-kyc-2",
            sender_email="admin@lp.example",
            recipient_mailbox="kyc@fund.local",
            subject="KYC document",
            body_text="Attached updated passport for KYC review.",
            investor_id="lp_9",
            attachments=("passport.pdf",),
        )
    )
    assert with_attach.route == "background_agent"
    assert with_attach.target_mailbox == "onboarding-agent@intake.local"


def test_capital_call_and_bank_deposit_reconciliation_paths() -> None:
    investors = [
        InvestorCommitment("lp_a", commitment_minor=10_000_000),
        InvestorCommitment("lp_b", commitment_minor=30_000_000),
    ]
    rec = CapitalCallReconciler(investors)
    plan = rec.issue_capital_call("CC-2026-01", 4_000_000)
    assert plan.investor_due_minor == {"lp_a": 1_000_000, "lp_b": 3_000_000}

    # Exact match for lp_a
    r1 = rec.reconcile_deposit(BankDeposit("dep-1", "CC-2026-01:lp_a", 1_000_000, "lp_a"))
    assert r1.status == "matched_exact"
    assert r1.remaining_due_minor == 0
    assert sum(p.delta_minor for p in r1.postings) == 0

    # Partial then overpayment for lp_b
    r2 = rec.reconcile_deposit(BankDeposit("dep-2", "CC-2026-01:lp_b", 2_000_000, "lp_b"))
    assert r2.status == "partial_payment"
    assert r2.remaining_due_minor == 1_000_000

    r3 = rec.reconcile_deposit(BankDeposit("dep-3", "CC-2026-01:lp_b", 1_250_000, "lp_b"))
    assert r3.status == "overpayment_suspense"
    assert r3.applied_minor == 1_000_000
    assert r3.suspense_minor == 250_000
    assert sum(p.delta_minor for p in r3.postings) == 0

    # Unmatched wire reference lands cleanly in suspense
    r4 = rec.reconcile_deposit(BankDeposit("dep-4", "UNKNOWN-REF", 500_000))
    assert r4.status == "unmatched_suspense"
    assert rec.suspense_total_minor == 750_000
    assert rec.investor_snapshot("lp_b").paid_in_minor == 3_000_000

    # Idempotent replay vs conflict
    replay = rec.reconcile_deposit(BankDeposit("dep-1", "CC-2026-01:lp_a", 1_000_000, "lp_a"))
    assert replay.deduplicated
    with pytest.raises(ConflictError):
        rec.reconcile_deposit(BankDeposit("dep-1", "CC-2026-01:lp_a", 999_999, "lp_a"))


def test_european_4tier_waterfall_worked_example_and_withholding() -> None:
    investors = [
        InvestorCommitment(
            "lp_nz_exempt",
            commitment_minor=10_000_000,
            paid_in_minor=10_000_000,
            unreturned_capital_minor=10_000_000,
            accrued_pref_minor=800_000,
            withholding_bps=0,
        ),
        InvestorCommitment(
            "lp_offshore_wht",
            commitment_minor=10_000_000,
            paid_in_minor=10_000_000,
            unreturned_capital_minor=10_000_000,
            accrued_pref_minor=800_000,
            withholding_bps=1500,  # 15% WHT on gains only (not ROC)
        ),
    ]
    # Total ROC = 20_000_000; Pref = 1_600_000; 100% catchup target for 20% carry = 400_000; residual = 8_000_000
    res = run_european_waterfall(
        30_000_000,
        investors,
        LPAWaterfallTerms(carry_bps=2000, gp_catchup_share_bps=10_000),
    )
    assert res.tier1_roc_minor == 20_000_000
    assert res.tier2_pref_minor == 1_600_000
    assert res.tier3_gp_catchup_minor == 400_000
    assert res.tier4_gp_carry_minor == 1_600_000
    assert res.gp_total_carry_minor == 2_000_000  # Exact 20% of 10M profit!
    assert sum(line.gross_distribution_minor for line in res.lp_lines) + res.gp_total_carry_minor == 30_000_000
    # Zero-sum double-entry invariant across distribution pool, LP net payables, WHT, and GP carry:
    assert sum(p.delta_minor for p in res.postings) == 0

    by_id = {line.investor_id: line for line in res.lp_lines}
    assert by_id["lp_nz_exempt"].tax_withheld_minor == 0
    # Offshore LP: gain = 800_000 pref + 3_200_000 split = 4_000_000 -> 15% WHT = 600_000
    assert by_id["lp_offshore_wht"].tax_withheld_minor == 600_000
    assert by_id["lp_offshore_wht"].net_payout_minor == 14_000_000 - 600_000


def test_property_waterfall_conservation_over_200_random_scenarios() -> None:
    rng = random.Random(20261219)
    for _ in range(200):
        count = rng.randint(1, 7)
        investors = [
            InvestorCommitment(
                investor_id=f"lp_{i}",
                commitment_minor=rng.randint(100_000, 50_000_000),
                paid_in_minor=rng.randint(50_000, 50_000_000),
                unreturned_capital_minor=rng.randint(0, 25_000_000),
                accrued_pref_minor=rng.randint(0, 5_000_000),
                withholding_bps=rng.choice([0, 1000, 1500, 3000]),
            )
            for i in range(count)
        ]
        distributable = rng.randint(0, 100_000_000)
        carry_bps = rng.choice([0, 1500, 2000, 2500])
        catchup_bps = rng.choice([0, 5000, 8000, 10_000])
        res = run_european_waterfall(
            distributable,
            investors,
            LPAWaterfallTerms(carry_bps=carry_bps, gp_catchup_share_bps=catchup_bps),
        )
        lp_gross = sum(line.gross_distribution_minor for line in res.lp_lines)
        lp_net = sum(line.net_payout_minor for line in res.lp_lines)
        lp_wht = sum(line.tax_withheld_minor for line in res.lp_lines)
        assert lp_gross + res.gp_total_carry_minor == distributable
        assert lp_net + lp_wht == lp_gross
        assert sum(p.delta_minor for p in res.postings) == 0


def test_fund_admin_edge_validations_and_fallbacks() -> None:
    with pytest.raises(FundAdminError):
        LPAWaterfallTerms(carry_bps=10_000)
    with pytest.raises(FundAdminError):
        LPAWaterfallTerms(carry_bps=10_001)
    with pytest.raises(FundAdminError):
        CapitalCallReconciler([])
    with pytest.raises(FundAdminError):
        CapitalCallReconciler(
            [InvestorCommitment("lp_a", 100), InvestorCommitment("lp_a", 200)]
        )
    with pytest.raises(FundAdminError):
        run_european_waterfall(100, [])
    with pytest.raises(FundAdminError):
        run_european_waterfall(
            100,
            [InvestorCommitment("lp_a", 100), InvestorCommitment("lp_a", 100)],
        )

    router = AdminIntakeRouter(approved_emails=["partner@gp.example"])
    assert not router.is_approved_sender("not-an-email")
    assert not router.is_approved_sender("@gp.example")
    # Missing investor_id on approved routine rule routes cleanly to human_review.
    no_inv = router.route(
        IntakeMessage(
            message_id="msg-edge-1",
            sender_email="partner@gp.example",
            recipient_mailbox="ir@fund.local",
            subject="Mailing address update",
            body_text="Please update our mailing address on file.",
        )
    )
    assert no_inv.route == "human_review"
    assert "missing_investor_id_for_automated_dispatch" in no_inv.reasons

    # Ambiguous multi-intent escalates to human_review.
    ambig = router.route(
        IntakeMessage(
            message_id="msg-edge-2",
            sender_email="partner@gp.example",
            recipient_mailbox="ir@fund.local",
            subject="Statement copy and K-1",
            body_text="Need quarterly statement copy and tax package K-1.",
            investor_id="lp_a",
        )
    )
    assert ambig.route == "human_review"
    assert "ambiguous_multi_intent" in ambig.reasons

    # Exact-already-paid deposit lands in overpayment suspense without mutating paid_in.
    rec = CapitalCallReconciler([InvestorCommitment("lp_a", 1_000)])
    with pytest.raises(FundAdminError):
        rec.issue_capital_call("CC-TOO-BIG", 5_000)
    rec.issue_capital_call("CC-1", 500)
    with pytest.raises(FundAdminError):
        rec.issue_capital_call("CC-1", 100)
    assert rec.reconcile_deposit(BankDeposit("d1", "CC-1:lp_a", 500)).status == "matched_exact"
    extra = rec.reconcile_deposit(BankDeposit("d2", "CC-1:lp_a", 100))
    assert extra.status == "overpayment_suspense"
    assert len(rec.ledger_entries) == 2
    with pytest.raises(FundAdminError):
        rec.investor_snapshot("missing_lp")
