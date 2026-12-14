import json
import random
import sqlite3
from pathlib import Path
import pytest

from settlement_ledger_core import (
    AtomicBatchLedger,
    FeedETLError,
    FeedSourceSpec,
    query_normalized_records,
    run_feed_etl,
)


def _write_sources(tmp_path: Path) -> list[FeedSourceSpec]:
    csv_path = tmp_path / "vendor_a.csv"
    csv_path.write_text(
        "external_id,dt,desk,symbol,debit_acct,credit_acct,amount_cents,ccy,vat\n"
        "tx-101,2026-12-10,ICE,BRENT-DEC,clearing,trading_rev,125000,GBP,standard\n"
        "tx-102,2026-12-10,LME,COPPER-3M,clearing,trading_rev,80000,GBP,zero\n",
        encoding="utf-8",
    )
    json_path = tmp_path / "vendor_b.json"
    json_path.write_text(
        json.dumps([{"id": "tx-201", "trade_date": "2026-12-11", "venue": "CME", "contract": "TTF-GAS", "asset": "clearing", "rev": "trading_rev", "minor": 45000, "currency": "GBP", "tier": "standard"}]),
        encoding="utf-8",
    )
    sql_path = tmp_path / "internal_staging.db"
    with sqlite3.connect(sql_path) as conn:
        conn.execute("CREATE TABLE raw_internal (ref TEXT, tdate TEXT, book TEXT, ticker TEXT, net_minor INTEGER, ccy TEXT)")
        conn.execute("INSERT INTO raw_internal VALUES ('tx-301', '2026-12-12', 'OTC', 'PWR-UK', 60000, 'GBP')")
        conn.commit()
    return [
        FeedSourceSpec("vendor_csv", "csv", str(csv_path), field_map={"tx_id": "external_id", "trade_date": "dt", "venue": "desk", "instrument": "symbol", "asset_account": "debit_acct", "revenue_account": "credit_acct", "net_minor": "amount_cents", "currency": "ccy", "tax_tier": "vat"}),
        FeedSourceSpec("vendor_json", "json", str(json_path), field_map={"tx_id": "id", "trade_date": "trade_date", "venue": "venue", "instrument": "contract", "asset_account": "asset", "revenue_account": "rev", "net_minor": "minor", "currency": "currency", "tax_tier": "tier"}),
        FeedSourceSpec("internal_sql", "sql", str(sql_path), query_or_table="SELECT ref, tdate, 'INTERNAL' AS venue, ticker, book, 'trading_rev' AS rev, net_minor, ccy, 'standard' AS tier FROM raw_internal", field_map={"tx_id": "ref", "trade_date": "tdate", "venue": "venue", "instrument": "ticker", "asset_account": "book", "revenue_account": "rev", "net_minor": "net_minor", "currency": "ccy", "tax_tier": "tier"}),
    ]


def test_normal_multi_source_csv_json_sql_etl_and_catalog(tmp_path: Path):
    out_db = tmp_path / "warehouse.db"
    report = run_feed_etl(_write_sources(tmp_path), output_db_path=out_db, country="gb")
    assert (report.rows_in, report.rows_out, report.rows_rejected, report.trial_balance_net, report.ledger_entries) == (4, 4, 0, 0, 4)
    assert report.catalog.schema_version == "1.0"
    assert set(report.catalog.source_names) == {"vendor_csv", "vendor_json", "internal_sql"}
    assert len(query_normalized_records(out_db)) == 4
    assert query_normalized_records(out_db, source_name="internal_sql")[0]["tx_id"] == "tx-301"


def test_empty_sources_and_empty_source_file_handling(tmp_path: Path):
    with pytest.raises(FeedETLError, match="sources"):
        run_feed_etl([])
    empty_csv = tmp_path / "empty.csv"
    empty_csv.write_text("tx_id,trade_date,venue,instrument,asset_account,revenue_account,net_minor,currency,tax_tier\n", encoding="utf-8")
    report = run_feed_etl([FeedSourceSpec("empty_csv", "csv", str(empty_csv))])
    assert (report.rows_in, report.rows_out, report.rows_rejected, report.trial_balance_net) == (0, 0, 0, 0)


def test_malformed_rows_and_schema_drift_rejected_without_halting_valid_rows(tmp_path: Path):
    csv_path = tmp_path / "mixed.csv"
    csv_path.write_text(
        "tx_id,trade_date,venue,instrument,asset_account,revenue_account,net_minor,currency,tax_tier\n"
        "tx-good,2026-12-10,ICE,WTI,clearing,rev,5000,GBP,standard\n"
        "tx-bad-amt,2026-12-10,ICE,WTI,clearing,rev,not_an_int,GBP,standard\n"
        "tx-bad-date,12/10/2026,ICE,WTI,clearing,rev,5000,GBP,standard\n"
        ",2026-12-10,ICE,WTI,clearing,rev,5000,GBP,standard\n",
        encoding="utf-8",
    )
    report = run_feed_etl([FeedSourceSpec("mixed", "csv", str(csv_path))], country="gb")
    assert (report.rows_in, report.rows_out, report.rows_rejected, report.trial_balance_net) == (4, 1, 3, 0)
    assert len(report.rejected) == 3


def test_boundary_minor_amount_and_conflicting_duplicate_tx_rejected(tmp_path: Path):
    csv_path = tmp_path / "bounds.csv"
    csv_path.write_text(
        "tx_id,trade_date,venue,instrument,asset_account,revenue_account,net_minor,currency,tax_tier\n"
        "tx-one,2026-12-10,ICE,GAS,clearing,rev,1,GBP,standard\n"
        "tx-zero,2026-12-10,ICE,GAS,clearing,rev,0,GBP,standard\n"
        "tx-neg,2026-12-10,ICE,GAS,clearing,rev,-100,GBP,standard\n"
        "tx-one,2026-12-10,ICE,GAS,clearing,rev,999,GBP,standard\n",
        encoding="utf-8",
    )
    report = run_feed_etl([FeedSourceSpec("bounds", "csv", str(csv_path))], country="gb")
    assert (report.rows_in, report.rows_out, report.rows_rejected, report.trial_balance_net) == (4, 1, 3, 0)


def test_dependency_missing_file_or_bad_sql_raises_feed_etl_error(tmp_path: Path):
    with pytest.raises(FeedETLError, match="does not exist"):
        run_feed_etl([FeedSourceSpec("missing", "csv", str(tmp_path / "nope.csv"))])
    bad_db = tmp_path / "bad.db"
    sqlite3.connect(bad_db).close()
    with pytest.raises(FeedETLError, match="SQL query failed"):
        run_feed_etl([FeedSourceSpec("bad_sql", "sql", str(bad_db), query_or_table="SELECT * FROM missing_tbl")])


def test_property_row_conservation_and_idempotent_rerun(tmp_path: Path):
    rng = random.Random(202612)
    rows = [{"tx_id": f"tx-{i}", "trade_date": "2026-12-12", "venue": "ICE", "instrument": f"CMDTY-{i % 5}", "asset_account": "clearing", "revenue_account": "rev", "net_minor": rng.choice([500, 1200, 0, -50, "bad"]), "currency": "GBP", "tax_tier": "standard"} for i in range(120)]
    jpath, out_db, ledger = tmp_path / "prop.json", tmp_path / "prop_out.db", AtomicBatchLedger(country="gb")
    jpath.write_text(json.dumps(rows), encoding="utf-8")
    spec = [FeedSourceSpec("prop", "json", str(jpath))]
    r1 = run_feed_etl(spec, ledger=ledger, output_db_path=out_db, country="gb")
    r2 = run_feed_etl(spec, ledger=ledger, output_db_path=out_db, country="gb")
    assert r1.rows_in == r1.rows_out + r1.rows_rejected == 120
    assert r2.rows_in == r2.rows_out + r2.rows_rejected == 120
    assert r1.rows_out == r2.rows_out
    assert ledger.trial_balance_net() == 0
    assert len(query_normalized_records(out_db)) == r1.rows_out
