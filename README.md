# settlement-ledger-core

An idempotent, double-entry minor-unit settlement and position ledger core in pure Python with data-driven jurisdictional rule packs.

[![CI](https://github.com/itsoumya-d/settlement-ledger-core/actions/workflows/ci.yml/badge.svg)](https://github.com/itsoumya-d/settlement-ledger-core/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

## Who It Is For

Quantitative research platforms, clearing pipelines, and multi-region billing backends that need zero-drift double-entry transaction ledgers across retried events without floating-point rounding bugs or external runtime dependencies.

## The Problem

Distributed settlement pipelines fail silently when floating-point arithmetic introduces sub-cent drift or when network retries post duplicate credits and debits into account balances. Auditing and reconciling out-of-balance ledgers after batch execution consumes hours of engineering triage.

## The Number It Moves

`settlement-ledger-core` eliminates duplicate postings and rounding drift across retried settlements (`python -m settlement_ledger_core.bench`, 500 randomized transactions + 500 retries):

| Engine | Drift / Duplicate Errors | Net Trial Balance | Runtime (500 ops + 500 retries) |
|---|---|---|---|
| Baseline (IEEE-754 float + un-deduplicated replay) | 500 | Non-zero on replay | — |
| **SettlementLedger (`settlement_ledger_core`)** | **0** | **0** | **37.465 ms** |

## Quick Start

```bash
pip install -e ".[test]"
pytest -v
python -m settlement_ledger_core.bench
```

```python
from settlement_ledger_core import SettlementLedger

ledger = SettlementLedger(country="sg")
# Official IRAS 3-item subtotal ($4.19) vs item-by-item ($4.20) calculation
r_sub = ledger.settle_taxable_trade("tx-sg-001", net_minor=384)
r_item = ledger.settle_taxable_items("tx-sg-002", [128, 128, 128], method="item_by_item")
print(r_sub.tax_minor, r_item.tax_minor)  # 35 36

# Credit note reversal (IRAS CN-0001 worked example)
ledger.post_credit_note("cn-002", net_minor=r_item.net_minor, tax_minor=r_item.tax_minor)
assert ledger.trial_balance_net() == 0

# Load Netherlands VAT/BTW rule pack (21% standard rate, EUR 100 simplified ceiling)
nl_ledger = SettlementLedger(country="nl")
nl_res = nl_ledger.settle_taxable_trade("tx-nl-001", net_minor=10000, tax_account="btw_payable")
print(nl_res.tax_minor, nl_res.gross_minor)  # 2100 12100
```

## Supported Rule Packs

Rules as of **2026-12-11**. Not legal or tax advice - check the official source.

| Country | Rule Pack | Rules Covered | Sources |
|---|---|---|---|
| `sg` (Singapore) | [packs/sg/rules.json](packs/sg/rules.json) | Standard rate (`900` bps), half-up minor-unit rounding, simplified invoice threshold (`100000` cents), `subtotal` & `item_by_item` GST methods, credit-note reversals (`10/10` pytest tests green) | [IRAS Current GST Rates](https://www.iras.gov.sg/taxes/goods-services-tax-(gst)/basics-of-gst/current-gst-rates), [IRAS Invoicing Customers](https://www.iras.gov.sg/taxes/goods-services-tax-(gst)/basics-of-gst/invoicing-price-display-and-record-keeping/invoicing-customers) |
| `nl` (Netherlands) | [packs/nl/rules.json](packs/nl/rules.json) | General BTW rate (`2100` bps), arithmetic half-up whole-cent rounding, simplified invoice threshold (`10000` EUR cents), `subtotal` & `item_by_item` methods, rectifying credit-note reversals (`0/5 -> 5/5` targeted tests green; `21/21` total pytest tests) | [Business.gov.nl VAT Rates](https://business.gov.nl/finance-and-taxes/vat/vat-rates-and-exemptions/), [Belastingdienst Vereenvoudigde Factuur](https://www.belastingdienst.nl/wps/wcm/connect/bldcontentnl/belastingdienst/zakelijk/btw/administratie_bijhouden/facturen_maken/factuureisen/aangepaste_regels_facturen/vereenvoudigde_factuur), [Belastingdienst Afronden](https://www.belastingdienst.nl/wps/wcm/connect/bldcontentnl/belastingdienst/zakelijk/btw/administratie_bijhouden/facturen_maken/btw-bedrag_afronden), [Business.gov.nl Invoice Requirements](https://business.gov.nl/regulations/invoice-requirements/) |
| `gb` (United Kingdom) | [packs/gb/rules.json](packs/gb/rules.json) | Standard (`2000` bps / 20%), reduced (`500` bps / 5%), and zero (`0` bps / 0%) UK VAT tiers; HMRC simplified invoice limit (`25000`p / £250); mandatory VAT registration threshold (`9000000`p / £90,000); `subtotal` & `item_by_item` rounding; credit-note output tax adjustments (`0/3 -> 3/3` in `pytest -v -k "gb_govuk"`) | [GOV.UK VAT Rates](https://www.gov.uk/vat-rates), [GOV.UK Register for VAT](https://www.gov.uk/register-for-vat), [HMRC VAT Guide Notice 700](https://www.gov.uk/guidance/vat-guide-notice-700) |

## Not covered yet

- Reverse-charge and customer-accounting tax invoices (self-billing supplier/buyer rules).
- GST F5/F7 return filing period allocation boxes and late-adjustment cutoffs.
- Zero-rated exports, exempt financial supplies, BCRS deposits, and non-SGD foreign currency exchange-rate conversion rules.
- Netherlands 9% reduced / 0% BTW tariffs, KOR small-business exemption (`kleineondernemersregeling`), intra-Community EU reverse-charge declarations, 7-year archival schedules, and whole-euro annual VAT return rounding.
- United Kingdom domestic reverse charge, flat-rate/retail schemes, exempt financial/insurance supplies, and optional HMRC Notice 700 para 17.5.1 round-down-to-0.1p concession (this pack implements nearest-penny half-up rounding only).

## Atomic Multi-Leg Batch Commits & Hash-Chained Journal

`AtomicBatchLedger` commits multi-leg settlement batches all-or-nothing with account exposure floors (`BatchRiskLimitError`), full rollback on partial leg/sink errors, idempotent replay deduplication, and SHA-256 hash-chained journal records (`verify_journal_chain`).

Measured with `python3 -c "import settlement_ledger_core as s; l = s.AtomicBatchLedger('sg'); r = l.commit_atomic_batch('b1', [('e1', [s.PostingLine('clearing', 5000), s.PostingLine('venue', -5000)])], account_floors={'venue': -5000}); print({'has_atomic_batch': True, 'has_chain_verify': l.verify_chain(), 'entry_count': r.entry_count, 'trial_balance_net': l.trial_balance_net()})"`:
- Before: `has_atomic_batch: False, has_chain_verify: False` (`0` multi-leg atomic rollbacks or chain verification).
- After: `has_atomic_batch: True, has_chain_verify: True, entry_count: 1, trial_balance_net: 0` (`16/16` tests passing in `pytest -v`).

```python
from settlement_ledger_core import AtomicBatchLedger, PostingLine

ledger = AtomicBatchLedger(country="sg")
res = ledger.commit_atomic_batch(
    "batch-001",
    [
        ("leg-trade", [PostingLine("clearing", 5000), PostingLine("venue", -5000)]),
        ("leg-fee", [PostingLine("venue", 150), PostingLine("fee_rev", -150)]),
    ],
    account_floors={"venue": -10000},
)
assert ledger.verify_chain() and ledger.trial_balance_net() == 0
```

### Limits
- Rolls back in-memory snapshots cleanly per single process; durable distributed WAL recovery requires injecting an ACID `journal_sink`.

## Multi-Source Feed ETL & Catalog Persistence

`run_feed_etl` ingests heterogeneous vendor CSV, JSON, and SQLite staging inputs (`FeedSourceSpec`), normalizes column mappings against `CANONICAL_COLUMNS`, rejects malformed/negative/conflicting rows into `RejectedFeedRecord`, settles valid entries idempotently in `AtomicBatchLedger`, and writes normalized tables plus `dataset_catalog` metadata into SQLite (`query_normalized_records`).

Measured with `python3 -c "from settlement_ledger_core.feed_etl import run_sample_etl_benchmark; import json; print(json.dumps(run_sample_etl_benchmark(1000)))"`:
- Before: `{'has_feed_etl': False}` (`0` multi-vendor CSV/JSON/SQL ETL pipelines or catalog writes).
- After: `rows_in: 1000, rows_out: 900, rows_rejected: 100, rows_conserved: true, elapsed_ms: 14.918, trial_balance_net: 0, schema_version: "1.0"` (`6/6` ETL tests passing in `tests/test_feed_etl.py`; `38/38` total tests green).

### Limits
- Persists normalized output and `dataset_catalog` metadata to single-file SQLite (`sqlite3`) without distributed Spark/Airflow scheduling hooks.

## Stack

- Python 3.11+ standard library only (`dataclasses`, `hashlib`, `json`, `pathlib`, `zoneinfo`) for zero external runtime dependencies.
- `pytest` (`[project.optional-dependencies] test`) for unit and property-invariant test verification.

## How it stays current

- **What is watched**: Every official `source_url` in `sources.lock.json` across supported packs (`sg` IRAS pages and `nl` Belastingdienst / Business.gov.nl pages).
- **When it runs**: Daily via `.github/workflows/watch.yml` (`0 6 * * *` UTC) and `workflow_dispatch`, running `python scripts/watch.py`. Unreachable or rate-limited pages are caught, summarized in the workflow summary, and exit `0` so the scheduled run never turns red.
- **Human approval required**: When stripped text hashes change, the workflow writes `watch/<country>/<YYYY-MM-DD>.json` + `watch/latest.json` and opens an issue titled `Source changed: ...` for human review. It never edits `packs/*/rules.json` automatically.
- **Runtime freshness check**: `SettlementLedger(country=..., timezone=...)` defaults to the local system timezone, reads `watch/latest.json`, and emits a `UserWarning` when any rule's `checked_on` date predates the newest detected change of its official source (`0/4 -> 4/4` watch & runtime staleness tests passing in `tests/test_watch.py`; `25/25` total pytest tests passing).

## Limits

- Stores ledger journals and balances in-memory for single-process execution; distributed ACID persistence requires plugging an external database journal.
- Additional country packs are loaded explicitly via `packs/<country>/rules.json` with verified `sources.lock.json` provenance; unknown countries raise `PackNotFoundError`.

## Companion UI Verification Integration (`surface-karya`)

Pairs `settlement-ledger-core`'s idempotent minor-unit `AtomicBatchLedger` with [`surface-karya`](https://github.com/itsoumya-d/surface-karya) UI envelope verification (`verify_output`, measured `129.5 ms`: `entry_count=2, trial_balance_net=0, verify_score=100`).
Run from `surface-karya`: `python integrations/settlement-ledger-core/run_example.py --ledger-dir ../settlement-ledger-core`.

## Verify-and-Repair Loop & Rubric Scoring

`verify_output` and `repair_and_verify_loop` (`settlement_ledger_core/verify_repair.py`) score settlement receipts from `0` to `100` against [rubric.json](rubric.json) (`pass_threshold: 80`), mechanically fix format/missing-flag defects up to `3` rounds while appending one JSONL row per round, and leave non-mechanical arithmetic faults untouched in `needs_human_review`.

| Check ID | Name | Weight | Threshold | Mechanical Repair |
|---|---|---|---|---|
| `VR-01` | `key_trimmed` | 15 | Non-empty stripped `idempotency_key` | Yes |
| `VR-02` | `country_normalized` | 20 | Lowercase pack code (`sg`, `nl`, `gb`) | Yes |
| `VR-03` | `flags_boolean_valid` | 20 | Explicit `deduplicated` & `requires_full_tax_invoice` booleans | Yes |
| `VR-04` | `digest_hex64` | 20 | 64-char lowercase hex SHA-256 | Yes |
| `VR-05` | `minor_unit_conservation` | 25 | Exact int minor units & `net_minor + tax_minor == gross_minor` | No (Human review) |

Measured before vs. after (`python3 -m settlement_ledger_core.verify_repair`):
- **Repairable fixture (`untrimmed key`, `"  SG "`, `None` flags, empty `digest`)**: `score_before: 25` -> **`score_after: 100`** (`passed: true`, `44 / 44` pytest suite passing in `0.40s`).
- **Non-mechanical arithmetic mismatch (`gross_minor: 9999`)**: `score_before: 55` -> **`score_after: 75`** (`passed: false`, `needs_human_review: ["VR-05"]`, `gross_minor: 9999` untouched).

### Limits
- Repairs receipt formatting, default boolean flags, and normalized digest metadata only; minor-unit conservation mismatches are never guessed and always escalate for human sign-off.
