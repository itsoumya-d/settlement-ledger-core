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
```

## Supported Rule Packs

Rules as of **2026-12-03**. Not legal or tax advice - check the official source.

| Country | Rule Pack | Rules Covered | Sources |
|---|---|---|---|
| `sg` (Singapore) | [packs/sg/rules.json](packs/sg/rules.json) | Standard rate (`900` bps), half-up minor-unit rounding, simplified invoice threshold (`100000` cents), `subtotal` & `item_by_item` GST methods, credit-note reversals (`10/10` pytest tests green) | [IRAS Current GST Rates](https://www.iras.gov.sg/taxes/goods-services-tax-(gst)/basics-of-gst/current-gst-rates), [IRAS Invoicing Customers](https://www.iras.gov.sg/taxes/goods-services-tax-(gst)/basics-of-gst/invoicing-price-display-and-record-keeping/invoicing-customers) |

## Not covered yet

- Reverse-charge and customer-accounting tax invoices (self-billing supplier/buyer rules).
- GST F5/F7 return filing period allocation boxes and late-adjustment cutoffs.
- Zero-rated exports, exempt financial supplies, BCRS deposits, and non-SGD foreign currency exchange-rate conversion rules.

## Stack

- Python 3.11+ standard library only (`dataclasses`, `hashlib`, `json`, `pathlib`) for zero external runtime dependencies.
- `pytest` (`[project.optional-dependencies] test`) for unit and property-invariant test verification.

## Limits

- Stores ledger journals and balances in-memory for single-process execution; distributed ACID persistence requires plugging an external database journal.
- Additional country packs are loaded explicitly via `packs/<country>/rules.json` with verified `sources.lock.json` provenance; unknown countries raise `PackNotFoundError`.
