"""Atomic multi-leg settlement batch commits, risk floors, and hash-chained journal integrity."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Callable, Dict, List, Mapping, Optional, Sequence

from .ledger import ConflictError, LedgerError, PostingLine, SettlementLedger


class BatchRiskLimitError(LedgerError):
    """Raised when an atomic settlement batch breaches a guarded account floor."""


class BatchSinkError(LedgerError):
    """Raised when an external journal sink rejects persistence."""


@dataclass(frozen=True)
class ChainedBatchRecord:
    """Immutable hash-chained entry summarizing an atomic settlement batch."""

    seq: int
    batch_key: str
    entry_keys: tuple[str, ...]
    prev_hash: str
    chain_hash: str


@dataclass(frozen=True)
class BatchCommitResult:
    """Deterministic result of an atomic batch commit or deduplicated replay."""

    batch_key: str
    entry_count: int
    deduplicated: bool
    chain_hash: str


def _compute_chain_hash(prev_hash: str, seq: int, batch_key: str, digests: Sequence[str]) -> str:
    payload = json.dumps(
        {"prev": prev_hash, "seq": seq, "batch_key": batch_key, "digests": list(digests)},
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def verify_journal_chain(records: Sequence[ChainedBatchRecord], digests_by_seq: Mapping[int, Sequence[str]]) -> bool:
    """Verifies contiguous sequence numbering and SHA-256 chain links across batch records."""
    prev = "0" * 64
    for expected_seq, rec in enumerate(records, start=1):
        if rec.seq != expected_seq or rec.prev_hash != prev:
            return False
        digests = digests_by_seq.get(rec.seq)
        if digests is None:
            return False
        if rec.chain_hash != _compute_chain_hash(prev, rec.seq, rec.batch_key, digests):
            return False
        prev = rec.chain_hash
    return True


class AtomicBatchLedger(SettlementLedger):
    """SettlementLedger extension supporting all-or-nothing batch commits, risk floors, and hash chaining."""

    def __init__(
        self,
        country: str = "sg",
        journal_sink: Optional[Callable[[ChainedBatchRecord], None]] = None,
        timezone: Optional[str] = None,
    ) -> None:
        super().__init__(country=country, timezone=timezone)
        self._journal_sink = journal_sink
        self._batch_records: Dict[str, tuple[str, BatchCommitResult]] = {}
        self._chain: List[ChainedBatchRecord] = []
        self._digests_by_seq: Dict[int, tuple[str, ...]] = {}

    @property
    def chain_records(self) -> tuple[ChainedBatchRecord, ...]:
        return tuple(self._chain)

    def verify_chain(self) -> bool:
        return verify_journal_chain(self._chain, self._digests_by_seq)

    def commit_atomic_batch(
        self,
        batch_key: str,
        entries: Sequence[tuple[str, Sequence[PostingLine]]],
        account_floors: Optional[Mapping[str, int]] = None,
    ) -> BatchCommitResult:
        """Validates, risk-checks, and commits all entries atomically or rolls back with zero side effects."""
        if not isinstance(batch_key, str) or not batch_key.strip():
            raise LedgerError("batch_key must be a non-empty string.")
        if not entries:
            raise LedgerError("entries must be a non-empty sequence.")

        seen_keys: set[str] = set()
        serialized_entries = []
        for entry_key, lines in entries:
            if not isinstance(entry_key, str) or not entry_key.strip():
                raise LedgerError("Every batch entry_key must be a non-empty string.")
            if entry_key in seen_keys:
                raise LedgerError(f"Duplicate entry_key '{entry_key}' inside batch '{batch_key}'.")
            if not lines or sum(l.delta_minor for l in lines) != 0:
                raise LedgerError(f"Entry '{entry_key}' must be non-empty and sum to zero minor units.")
            seen_keys.add(entry_key)
            serialized_entries.append(
                (entry_key, [{"account": l.account, "delta_minor": l.delta_minor} for l in lines])
            )

        batch_digest = hashlib.sha256(
            json.dumps({"country": self.country, "entries": serialized_entries}, sort_keys=True).encode("utf-8")
        ).hexdigest()
        existing = self._batch_records.get(batch_key)
        if existing is not None:
            if existing[0] != batch_digest:
                raise ConflictError(f"Batch idempotency key '{batch_key}' reused with different payload.")
            prev_res = existing[1]
            return BatchCommitResult(
                batch_key=prev_res.batch_key,
                entry_count=prev_res.entry_count,
                deduplicated=True,
                chain_hash=prev_res.chain_hash,
            )

        # Snapshot mutable parent state before applying batch so failures leave zero partial mutations.
        snap_balances = dict(self._balances)
        snap_journal = list(self._journal)
        snap_idemp = dict(self._idempotency)
        try:
            entry_digests: List[str] = []
            for entry_key, lines in entries:
                entry_digests.append(self.post(entry_key, lines))

            if account_floors:
                for acct, floor in account_floors.items():
                    if isinstance(floor, bool) or not isinstance(floor, int):
                        raise LedgerError(f"Account floor for '{acct}' must be an integer minor unit.")
                    if self.account_balance(acct) < floor:
                        raise BatchRiskLimitError(
                            f"Account '{acct}' balance {self.account_balance(acct)} drops below floor {floor}."
                        )

            seq = len(self._chain) + 1
            prev_hash = self._chain[-1].chain_hash if self._chain else ("0" * 64)
            c_hash = _compute_chain_hash(prev_hash, seq, batch_key, entry_digests)
            rec = ChainedBatchRecord(
                seq=seq,
                batch_key=batch_key,
                entry_keys=tuple(k for k, _ in entries),
                prev_hash=prev_hash,
                chain_hash=c_hash,
            )
            if self._journal_sink is not None:
                try:
                    self._journal_sink(rec)
                except Exception as exc:
                    raise BatchSinkError(f"Journal sink failed: {exc}") from exc

            result = BatchCommitResult(
                batch_key=batch_key,
                entry_count=len(entries),
                deduplicated=False,
                chain_hash=c_hash,
            )
            self._chain.append(rec)
            self._digests_by_seq[seq] = tuple(entry_digests)
            self._batch_records[batch_key] = (batch_digest, result)
            return result
        except Exception:
            self._balances = snap_balances
            self._journal = snap_journal
            self._idempotency = snap_idemp
            raise
