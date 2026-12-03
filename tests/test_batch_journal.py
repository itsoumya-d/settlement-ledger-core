import random
import pytest

from settlement_ledger_core import (
    AtomicBatchLedger,
    BatchRiskLimitError,
    BatchSinkError,
    ChainedBatchRecord,
    ConflictError,
    LedgerError,
    PostingLine,
    verify_journal_chain,
)


def test_normal_atomic_batch_and_chain_verification():
    ledger = AtomicBatchLedger(country="sg")
    res = ledger.commit_atomic_batch(
        "batch-001",
        [
            ("leg-trade", [PostingLine("clearing", 10000), PostingLine("venue", -10000)]),
            ("leg-fee", [PostingLine("venue", 250), PostingLine("fee_rev", -250)]),
        ],
    )
    assert res.deduplicated is False
    assert res.entry_count == 2
    assert ledger.account_balance("clearing") == 10000
    assert ledger.account_balance("venue") == -9750
    assert ledger.account_balance("fee_rev") == -250
    assert ledger.trial_balance_net() == 0
    assert ledger.verify_chain() is True


def test_empty_batch_and_blank_key_rejected():
    ledger = AtomicBatchLedger(country="sg")
    with pytest.raises(LedgerError, match="non-empty"):
        ledger.commit_atomic_batch("batch-empty", [])
    with pytest.raises(LedgerError, match="batch_key"):
        ledger.commit_atomic_batch("   ", [("e1", [PostingLine("a", 10), PostingLine("b", -10)])])


def test_malformed_duplicate_entry_and_unbalanced_rollback():
    ledger = AtomicBatchLedger(country="sg")
    with pytest.raises(LedgerError, match="zero minor units"):
        ledger.commit_atomic_batch(
            "batch-bad",
            [
                ("leg-1", [PostingLine("clearing", 500), PostingLine("venue", -500)]),
                ("leg-2", [PostingLine("clearing", 100), PostingLine("venue", -90)]),
            ],
        )
    assert ledger.transaction_count() == 0
    assert ledger.account_balance("clearing") == 0

    with pytest.raises(LedgerError, match="Duplicate entry_key"):
        ledger.commit_atomic_batch(
            "batch-dup",
            [
                ("same", [PostingLine("a", 100), PostingLine("b", -100)]),
                ("same", [PostingLine("c", 100), PostingLine("d", -100)]),
            ],
        )
    assert ledger.transaction_count() == 0


def test_boundary_account_floor_limit():
    ledger = AtomicBatchLedger(country="sg")
    res = ledger.commit_atomic_batch(
        "batch-exact-floor",
        [("e1", [PostingLine("dest", 1000), PostingLine("src", -1000)])],
        account_floors={"src": -1000},
    )
    assert res.entry_count == 1
    assert ledger.account_balance("src") == -1000

    with pytest.raises(BatchRiskLimitError, match="drops below floor"):
        ledger.commit_atomic_batch(
            "batch-breach",
            [("e2", [PostingLine("dest", 1), PostingLine("src", -1)])],
            account_floors={"src": -1000},
        )
    # Entire batch rolled back: balance stays -1000
    assert ledger.account_balance("src") == -1000
    assert ledger.transaction_count() == 1


def test_dependency_journal_sink_failure_and_tamper_detection():
    def failing_sink(_rec: ChainedBatchRecord) -> None:
        raise RuntimeError("WAL offline")

    ledger = AtomicBatchLedger(country="sg", journal_sink=failing_sink)
    with pytest.raises(BatchSinkError, match="WAL offline"):
        ledger.commit_atomic_batch("batch-wal-err", [("e1", [PostingLine("a", 50), PostingLine("b", -50)])])
    assert ledger.transaction_count() == 0
    assert ledger.account_balance("a") == 0

    ok_ledger = AtomicBatchLedger(country="sg")
    ok_ledger.commit_atomic_batch("b1", [("e1", [PostingLine("a", 50), PostingLine("b", -50)])])
    tampered = ChainedBatchRecord(
        seq=1, batch_key="tampered", entry_keys=("e1",), prev_hash="0" * 64, chain_hash=ok_ledger.chain_records[0].chain_hash
    )
    assert verify_journal_chain([tampered], ok_ledger._digests_by_seq) is False


def test_property_atomic_conservation_and_idempotent_replay():
    ledger = AtomicBatchLedger(country="sg")
    rng = random.Random(2026)
    for i in range(40):
        amt = rng.randint(10, 5000)
        bkey = f"b-{i}"
        entries = [(f"e-{i}", [PostingLine("clearing", amt), PostingLine("venue", -amt)])]
        r1 = ledger.commit_atomic_batch(bkey, entries)
        r2 = ledger.commit_atomic_batch(bkey, entries)
        assert r1.deduplicated is False
        assert r2.deduplicated is True
        assert r1.chain_hash == r2.chain_hash
        assert ledger.trial_balance_net() == 0

    with pytest.raises(ConflictError, match="different payload"):
        ledger.commit_atomic_batch("b-0", [("e-0", [PostingLine("clearing", 99999), PostingLine("venue", -99999)])])
    assert ledger.verify_chain() is True
