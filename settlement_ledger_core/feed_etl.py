"""Multi-source CSV, JSON, and SQL ETL ingestion with schema contracts and catalog metadata."""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import tempfile
import time
from typing import Any, Dict, List, Literal, Mapping, Optional, Sequence, Tuple, Union

from .batch_journal import AtomicBatchLedger
from .ledger import LedgerError

CANONICAL_COLUMNS: tuple[str, ...] = (
    "tx_id", "trade_date", "venue", "instrument", "asset_account", "revenue_account", "net_minor", "currency", "tax_tier",
)
SCHEMA_VERSION = "1.0"


class FeedETLError(LedgerError):
    """Raised when a feed source configuration or storage dependency fails."""


@dataclass(frozen=True)
class FeedSourceSpec:
    """Declarative source descriptor for multi-vendor CSV, JSON, or SQL inputs."""
    source_name: str
    kind: Literal["csv", "json", "sql"]
    location: str
    query_or_table: Optional[str] = None
    field_map: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RejectedFeedRecord:
    """Audit record for a raw row rejected by schema, type, or conflict checks."""
    source_name: str
    row_index: int
    raw_tx_id: Optional[str]
    reason: str


@dataclass(frozen=True)
class DatasetCatalogEntry:
    """Discoverable catalog metadata emitted for each normalized ETL output."""
    dataset_name: str
    schema_version: str
    columns: tuple[str, ...]
    source_names: tuple[str, ...]
    rows_in: int
    rows_out: int
    rows_rejected: int


@dataclass(frozen=True)
class FeedETLReport:
    """Summary metrics, catalog metadata, and rejected-row audit for an ETL run."""
    rows_in: int
    rows_out: int
    rows_rejected: int
    elapsed_ms: float
    trial_balance_net: int
    catalog: DatasetCatalogEntry
    rejected: tuple[RejectedFeedRecord, ...]
    ledger_entries: int


def _load_raw_rows(spec: FeedSourceSpec) -> List[Dict[str, Any]]:
    loc = Path(spec.location)
    if spec.kind in ("csv", "json", "sql") and not loc.is_file():
        raise FeedETLError(f"Source '{spec.source_name}' path '{spec.location}' does not exist.")
    if spec.kind == "csv":
        with loc.open("r", encoding="utf-8", newline="") as fh:
            return [dict(row) for row in csv.DictReader(fh)]
    if spec.kind == "json":
        try:
            payload = json.loads(loc.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise FeedETLError(f"JSON source '{spec.source_name}' failed to parse: {exc}") from exc
        if not isinstance(payload, list):
            raise FeedETLError(f"JSON source '{spec.source_name}' must contain a list of records.")
        return [dict(item) if isinstance(item, Mapping) else {"_bad": item} for item in payload]
    if spec.kind == "sql":
        q = (spec.query_or_table or "").strip()
        if not q or ";" in q.rstrip(";"):
            raise FeedETLError(f"SQL source '{spec.source_name}' requires a single SELECT statement or table name.")
        sql = q if q.upper().startswith("SELECT") else f'SELECT * FROM "{q}"'
        try:
            with sqlite3.connect(f"file:{loc}?mode=ro", uri=True) as conn:
                conn.row_factory = sqlite3.Row
                return [dict(row) for row in conn.execute(sql).fetchall()]
        except sqlite3.Error as exc:
            raise FeedETLError(f"SQL query failed for '{spec.source_name}': {exc}") from exc
    raise FeedETLError(f"Unsupported source kind '{spec.kind}' for '{spec.source_name}'.")


def _normalize_row(raw: Mapping[str, Any], spec: FeedSourceSpec, valid_tiers: Mapping[str, int]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    mapped: Dict[str, Any] = {}
    for col in CANONICAL_COLUMNS:
        src_key = spec.field_map.get(col, col)
        if src_key not in raw:
            return None, f"missing column '{src_key}' for canonical '{col}'"
        mapped[col] = raw[src_key]
    for req_str in ("tx_id", "venue", "instrument", "asset_account", "revenue_account"):
        val = mapped[req_str]
        if not isinstance(val, str) or not val.strip():
            return None, f"field '{req_str}' must be a non-empty string"
        mapped[req_str] = val.strip()
    raw_date = str(mapped["trade_date"]).strip()
    try:
        datetime.strptime(raw_date, "%Y-%m-%d")
    except ValueError:
        return None, f"invalid ISO trade_date '{raw_date}'"
    mapped["trade_date"] = raw_date
    ccy = str(mapped["currency"]).strip().upper()
    if len(ccy) != 3 or not ccy.isalpha():
        return None, f"invalid ISO currency '{mapped['currency']}'"
    mapped["currency"] = ccy
    tier = str(mapped["tax_tier"]).strip().lower()
    if tier not in valid_tiers:
        return None, f"unsupported tax_tier '{tier}'"
    mapped["tax_tier"] = tier
    raw_amt = mapped["net_minor"]
    if isinstance(raw_amt, bool):
        return None, "net_minor cannot be boolean"
    if isinstance(raw_amt, int):
        amt = raw_amt
    elif isinstance(raw_amt, str) and raw_amt.strip().lstrip("+-").isdigit():
        amt = int(raw_amt.strip())
    else:
        return None, f"net_minor must be integer minor units, got {raw_amt!r}"
    if amt <= 0:
        return None, f"net_minor must be > 0, got {amt}"
    mapped["net_minor"] = amt
    mapped["source_name"] = spec.source_name
    return mapped, None


def _persist_sqlite(db_path: Path, records: Sequence[Dict[str, Any]], catalog: DatasetCatalogEntry) -> None:
    try:
        with sqlite3.connect(db_path) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS normalized_records (tx_id TEXT PRIMARY KEY, source_name TEXT NOT NULL, trade_date TEXT NOT NULL, venue TEXT NOT NULL, instrument TEXT NOT NULL, asset_account TEXT NOT NULL, revenue_account TEXT NOT NULL, net_minor INTEGER NOT NULL, currency TEXT NOT NULL, tax_tier TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS dataset_catalog (dataset_name TEXT PRIMARY KEY, schema_version TEXT NOT NULL, columns_json TEXT NOT NULL, sources_json TEXT NOT NULL, rows_in INTEGER NOT NULL, rows_out INTEGER NOT NULL, rows_rejected INTEGER NOT NULL)")
            conn.executemany(
                "INSERT INTO normalized_records (tx_id, source_name, trade_date, venue, instrument, asset_account, revenue_account, net_minor, currency, tax_tier) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(tx_id) DO UPDATE SET source_name=excluded.source_name, trade_date=excluded.trade_date, venue=excluded.venue, instrument=excluded.instrument, asset_account=excluded.asset_account, revenue_account=excluded.revenue_account, net_minor=excluded.net_minor, currency=excluded.currency, tax_tier=excluded.tax_tier",
                [(r["tx_id"], r["source_name"], r["trade_date"], r["venue"], r["instrument"], r["asset_account"], r["revenue_account"], r["net_minor"], r["currency"], r["tax_tier"]) for r in records],
            )
            conn.execute(
                "INSERT INTO dataset_catalog (dataset_name, schema_version, columns_json, sources_json, rows_in, rows_out, rows_rejected) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(dataset_name) DO UPDATE SET schema_version=excluded.schema_version, columns_json=excluded.columns_json, sources_json=excluded.sources_json, rows_in=excluded.rows_in, rows_out=excluded.rows_out, rows_rejected=excluded.rows_rejected",
                (catalog.dataset_name, catalog.schema_version, json.dumps(list(catalog.columns)), json.dumps(list(catalog.source_names)), catalog.rows_in, catalog.rows_out, catalog.rows_rejected),
            )
            conn.commit()
    except sqlite3.Error as exc:
        raise FeedETLError(f"Failed to persist normalized SQLite dataset: {exc}") from exc


def query_normalized_records(db_path: Union[str, Path], source_name: Optional[str] = None) -> List[Dict[str, Any]]:
    """Queries materialized normalized records from SQLite using parameterized SQL."""
    loc = Path(db_path)
    if not loc.is_file():
        raise FeedETLError(f"Normalized SQLite database '{db_path}' does not exist.")
    with sqlite3.connect(loc) as conn:
        conn.row_factory = sqlite3.Row
        q = "SELECT * FROM normalized_records ORDER BY tx_id" if source_name is None else "SELECT * FROM normalized_records WHERE source_name = ? ORDER BY tx_id"
        rows = conn.execute(q, () if source_name is None else (source_name,)).fetchall()
        return [dict(r) for r in rows]


def run_feed_etl(sources: Sequence[FeedSourceSpec], ledger: Optional[AtomicBatchLedger] = None, output_db_path: Optional[Union[str, Path]] = None, dataset_name: str = "normalized_settlement_feeds", country: str = "gb") -> FeedETLReport:
    """Executes multi-source ETL ingestion, schema validation, idempotent ledger posting, and catalog write."""
    if not sources:
        raise FeedETLError("sources must be a non-empty sequence.")
    for spec in sources:
        if not spec.source_name or not spec.source_name.strip():
            raise FeedETLError("Every FeedSourceSpec must have a non-empty source_name.")
    active = ledger if ledger is not None else AtomicBatchLedger(country=country)
    t0 = time.perf_counter()
    rows_in, normalized, rejected = 0, [], []
    for spec in sources:
        for idx, raw in enumerate(_load_raw_rows(spec)):
            rows_in += 1
            raw_tx = str(raw.get(spec.field_map.get("tx_id", "tx_id"), "") or "") or None
            norm, err = _normalize_row(raw, spec, active.rate_tiers)
            if err is not None or norm is None:
                rejected.append(RejectedFeedRecord(spec.source_name, idx, raw_tx, err or "invalid row"))
                continue
            try:
                active.settle_taxable_trade(norm["tx_id"], net_minor=norm["net_minor"], clearing_account=norm["asset_account"], revenue_account=norm["revenue_account"], rate_tier=norm["tax_tier"])
            except LedgerError as exc:
                rejected.append(RejectedFeedRecord(spec.source_name, idx, norm["tx_id"], str(exc)))
                continue
            normalized.append(norm)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    catalog = DatasetCatalogEntry(dataset_name, SCHEMA_VERSION, ("source_name",) + CANONICAL_COLUMNS, tuple(s.source_name for s in sources), rows_in, len(normalized), len(rejected))
    if output_db_path is not None:
        _persist_sqlite(Path(output_db_path), normalized, catalog)
    return FeedETLReport(rows_in, len(normalized), len(rejected), elapsed_ms, active.trial_balance_net(), catalog, tuple(rejected), active.transaction_count())


def run_sample_etl_benchmark(n_rows: int = 1000) -> Dict[str, Any]:
    """Runs a reproducible CSV + JSON + SQLite ETL pipeline over N rows and prints conservation metrics."""
    with tempfile.TemporaryDirectory() as tmp:
        root, csv_rows, json_rows, sql_db = Path(tmp), ["external_id,dt,desk,symbol,debit_acct,credit_acct,amount_cents,ccy,vat"], [], Path(tmp) / "internal.db"
        conn = sqlite3.connect(sql_db)
        conn.execute("CREATE TABLE staging (tx_id TEXT, trade_date TEXT, venue TEXT, instrument TEXT, asset_account TEXT, revenue_account TEXT, net_minor INTEGER, currency TEXT, tax_tier TEXT)")
        for i in range(n_rows):
            amt = -50 if i % 10 == 0 else (1000 + i * 7)
            if i % 3 == 0:
                csv_rows.append(f"tx-{i},2026-12-12,ICE,BRENT,clearing,rev,{amt},GBP,standard")
            elif i % 3 == 1:
                json_rows.append({"tx_id": f"tx-{i}", "trade_date": "2026-12-12", "venue": "CME", "instrument": "WTI", "asset_account": "clearing", "revenue_account": "rev", "net_minor": amt, "currency": "GBP", "tax_tier": "standard"})
            else:
                conn.execute("INSERT INTO staging VALUES (?, '2026-12-12', 'LME', 'CU', 'clearing', 'rev', ?, 'GBP', 'standard')", (f"tx-{i}", amt))
        conn.commit()
        conn.close()
        (root / "v.csv").write_text("\n".join(csv_rows) + "\n", encoding="utf-8")
        (root / "v.json").write_text(json.dumps(json_rows), encoding="utf-8")
        rep = run_feed_etl([
            FeedSourceSpec("vendor_csv", "csv", str(root / "v.csv"), field_map={"tx_id": "external_id", "trade_date": "dt", "venue": "desk", "instrument": "symbol", "asset_account": "debit_acct", "revenue_account": "credit_acct", "net_minor": "amount_cents", "currency": "ccy", "tax_tier": "vat"}),
            FeedSourceSpec("vendor_json", "json", str(root / "v.json")),
            FeedSourceSpec("internal_sql", "sql", str(sql_db), query_or_table="staging"),
        ], output_db_path=root / "warehouse.db", country="gb")
        return {"has_feed_etl": True, "rows_in": rep.rows_in, "rows_out": rep.rows_out, "rows_rejected": rep.rows_rejected, "rows_conserved": rep.rows_in == rep.rows_out + rep.rows_rejected, "elapsed_ms": rep.elapsed_ms, "trial_balance_net": rep.trial_balance_net, "schema_version": rep.catalog.schema_version}
