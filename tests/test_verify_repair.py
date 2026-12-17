"""Tests for rubric-based verify-and-repair loop with human escalation."""

from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path

import pytest

from settlement_ledger_core import LedgerError, SettlementLedger
from settlement_ledger_core.verify_repair import (
    load_rubric,
    repair_and_verify_loop,
    verify_output,
)


def _valid_receipt() -> dict:
    ledger = SettlementLedger(country="sg")
    return asdict(ledger.settle_taxable_trade("tx-sg-vr-001", net_minor=384))


def test_normal_receipt_passes_without_repair(tmp_path: Path) -> None:
    receipt = _valid_receipt()
    v = verify_output(receipt)
    assert v.score == 100
    assert v.passed is True
    assert v.failed_checks == []

    ledger_path = tmp_path / "vr_ledger.jsonl"
    loop = repair_and_verify_loop(receipt, ledger_path=ledger_path)
    assert loop.passed is True
    assert loop.score_after == 100
    assert loop.rounds_executed == 1
    assert loop.needs_human_review == []
    assert len(ledger_path.read_text(encoding="utf-8").strip().splitlines()) == 1


def test_empty_and_non_dict_input_rejected() -> None:
    with pytest.raises(LedgerError, match="non-empty dict"):
        verify_output({})
    with pytest.raises(LedgerError, match="non-empty dict"):
        repair_and_verify_loop(["not", "a", "dict"])  # type: ignore[arg-type]


def test_malformed_rubric_or_bad_rounds_rejected(tmp_path: Path) -> None:
    bad_rubric = tmp_path / "bad_rubric.json"
    bad_rubric.write_text("{not-json", encoding="utf-8")
    with pytest.raises(LedgerError, match="rubric"):
        load_rubric(bad_rubric)

    with pytest.raises(LedgerError, match="max_rounds"):
        repair_and_verify_loop(_valid_receipt(), max_rounds=0)
    with pytest.raises(LedgerError, match="max_rounds"):
        repair_and_verify_loop(_valid_receipt(), max_rounds=4)


def test_repairable_fixture_heals_25_to_100_and_logs_jsonl(tmp_path: Path) -> None:
    broken = {
        "idempotency_key": "  tx-repair-01  ",
        "country": "  SG ",
        "net_minor": 1000,
        "tax_minor": 90,
        "gross_minor": 1090,
        "deduplicated": None,
        "requires_full_tax_invoice": None,
        "digest": "",
    }
    before = verify_output(broken)
    assert before.score == 25
    assert before.passed is False

    ledger_path = tmp_path / "repair_rounds.jsonl"
    loop = repair_and_verify_loop(broken, ledger_path=ledger_path)
    assert loop.score_before == 25
    assert loop.score_after == 100
    assert loop.passed is True
    assert loop.needs_human_review == []
    assert loop.output["country"] == "sg"
    assert loop.output["idempotency_key"] == "tx-repair-01"
    rows = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) >= 1 and rows[-1]["score_after"] == 100


def test_non_mechanical_imbalance_reported_and_left_untouched(tmp_path: Path) -> None:
    unbalanced = _valid_receipt()
    unbalanced["net_minor"] = 1000
    unbalanced["tax_minor"] = 90
    unbalanced["gross_minor"] = 9999  # non-mechanical arithmetic fault!

    ledger_path = tmp_path / "human_review.jsonl"
    loop = repair_and_verify_loop(unbalanced, ledger_path=ledger_path, max_rounds=3)
    assert loop.passed is False
    assert loop.score_after == 75
    assert "VR-05" in loop.needs_human_review
    assert loop.output["gross_minor"] == 9999  # never guessed or rewritten
    assert loop.rounds_executed <= 3


def test_missing_rubric_dependency_and_conservation_invariant(tmp_path: Path) -> None:
    with pytest.raises(LedgerError, match="rubric"):
        load_rubric(tmp_path / "missing_rubric.json")

    bad_ledger = tmp_path / "no_dir" / "ledger.jsonl"
    with pytest.raises(LedgerError, match="ledger"):
        repair_and_verify_loop(_valid_receipt(), ledger_path=bad_ledger)
