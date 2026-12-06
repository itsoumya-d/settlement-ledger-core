import json
import subprocess
import sys
import urllib.error
import warnings
from pathlib import Path

from settlement_ledger_core import SettlementLedger


REPO_ROOT = Path(__file__).resolve().parent.parent
NL_VAT_URL = "https://business.gov.nl/finance-and-taxes/vat/vat-rates-and-exemptions/"


def _write_lock(root: Path, url: str = NL_VAT_URL) -> None:
    (root / "sources.lock.json").write_text(
        json.dumps(
            {
                "sources": [
                    {
                        "country": "nl",
                        "rule_id": "NL-VAT-RATE-001",
                        "source_url": url,
                        "checked_on": "2026-12-06",
                    }
                ]
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def _strip_lines_fixture(html_body: str) -> list[str]:
    sys.path.insert(0, str(REPO_ROOT))
    from scripts.watch import strip_html

    return [line for line in strip_html(html_body).splitlines() if line]


def test_watch_unchanged_fixture_writes_nothing(tmp_path: Path):
    _write_lock(tmp_path)
    html_page = "<html><body><h1>VAT rates</h1><p>General rate is 21%.</p></body></html>"
    page_file = tmp_path / "vat.html"
    page_file.write_text(html_page, encoding="utf-8")

    sys.path.insert(0, str(REPO_ROOT))
    from scripts.watch import hash_text, run_watch, strip_html

    norm = strip_html(html_page)
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir(parents=True)
    latest_path = watch_dir / "latest.json"
    initial_latest = {
        "timezone": "UTC",
        "checked_at": "2026-12-06T00:00:00+00:00",
        "sources": {
            NL_VAT_URL: {
                "country": "nl",
                "rule_ids": ["NL-VAT-RATE-001"],
                "hash": hash_text(norm),
                "changed_at": None,
                "text_lines": norm.splitlines(),
            }
        },
    }
    latest_text = json.dumps(initial_latest, indent=2)
    latest_path.write_text(latest_text, encoding="utf-8")

    res = run_watch(
        base_dir=tmp_path,
        today="2026-12-06",
        tz_name="Europe/Amsterdam",
        fixture_map={NL_VAT_URL: str(page_file)},
    )
    assert res["changed"] is False
    assert res["errors"] == []
    dated_nl = list((watch_dir / "nl").glob("*.json")) if (watch_dir / "nl").exists() else []
    assert dated_nl == []
    assert latest_path.read_text(encoding="utf-8") == latest_text


def test_watch_changed_fixture_writes_dated_diff(tmp_path: Path):
    _write_lock(tmp_path)
    original_html = "<html><body><h1>VAT rates</h1><p>General rate is 21%.</p></body></html>"
    updated_html = "<html><body><h1>VAT rates</h1><p>General rate is 22%.</p></body></html>"
    page_file = tmp_path / "vat.html"
    page_file.write_text(updated_html, encoding="utf-8")

    sys.path.insert(0, str(REPO_ROOT))
    from scripts.watch import hash_text, run_watch, strip_html

    old_norm = strip_html(original_html)
    old_hash = hash_text(old_norm)
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir(parents=True)
    (watch_dir / "latest.json").write_text(
        json.dumps(
            {
                "timezone": "UTC",
                "checked_at": "2026-12-05T00:00:00+00:00",
                "sources": {
                    NL_VAT_URL: {
                        "country": "nl",
                        "rule_ids": ["NL-VAT-RATE-001"],
                        "hash": old_hash,
                        "changed_at": None,
                        "text_lines": old_norm.splitlines(),
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    res = run_watch(
        base_dir=tmp_path,
        today="2026-12-07",
        tz_name="Europe/Amsterdam",
        fixture_map={NL_VAT_URL: str(page_file)},
    )
    assert res["changed"] is True
    dated_files = list((watch_dir / "nl").glob("*.json"))
    assert len(dated_files) == 1
    assert dated_files[0].name == "2026-12-07.json"
    record = json.loads(dated_files[0].read_text(encoding="utf-8"))
    assert len(record["changes"]) == 1
    change = record["changes"][0]
    assert change["url"] == NL_VAT_URL
    assert change["old_hash"] == old_hash
    assert change["new_hash"] == hash_text(strip_html(updated_html))
    assert any("22%" in line for line in change["changed_lines"])

    latest_after = json.loads((watch_dir / "latest.json").read_text(encoding="utf-8"))
    assert latest_after["sources"][NL_VAT_URL]["hash"] == change["new_hash"]
    assert latest_after["sources"][NL_VAT_URL]["changed_at"].startswith("2026-12-07")


def test_watch_unreachable_source_caught_and_exits_zero(tmp_path: Path, monkeypatch):
    _write_lock(tmp_path, url="https://offline.example.invalid/vat")
    sys.path.insert(0, str(REPO_ROOT))
    import scripts.watch as watch_mod

    def fail_fetch(*args, **kwargs):
        raise urllib.error.URLError("timed out")

    monkeypatch.setattr(watch_mod, "fetch_text", fail_fetch)
    summary = tmp_path / "summary.md"
    res = watch_mod.run_watch(base_dir=tmp_path, today="2026-12-07", step_summary=summary)
    assert res["changed"] is False
    assert len(res["errors"]) == 1
    assert "timed out" in res["errors"][0]["error"]
    assert "timed out" in summary.read_text(encoding="utf-8")

    # Verify CLI entrypoint itself exits 0 cleanly on bad local missing file URL/fixture
    bad_cli = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "watch.py"), "--base-dir", str(tmp_path), "--fixture-missing-ok"],
        capture_output=True,
        text=True,
    )
    assert bad_cli.returncode == 0


def test_runtime_warns_on_stale_rule_with_timezone(tmp_path: Path):
    packs_nl = tmp_path / "packs" / "nl"
    packs_nl.mkdir(parents=True)
    (packs_nl / "rules.json").write_text(
        json.dumps(
            {
                "country": "nl",
                "currency": "EUR",
                "minor_unit_scale": 100,
                "checked_on": "2026-12-06",
                "rules": [
                    {
                        "id": "NL-VAT-RATE-001",
                        "what_it_decides": "General BTW rate",
                        "values": {"rate_bps": 2100},
                        "source_url": NL_VAT_URL,
                        "checked_on": "2026-12-06",
                    },
                    {
                        "id": "NL-SIMPLIFIED-INVOICE-002",
                        "what_it_decides": "Simplified invoice cap",
                        "values": {"max_simplified_total_minor": 10000},
                        "source_url": NL_VAT_URL,
                        "checked_on": "2026-12-06",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir(parents=True)
    (watch_dir / "latest.json").write_text(
        json.dumps(
            {
                "timezone": "UTC",
                "sources": {
                    NL_VAT_URL: {
                        "country": "nl",
                        "rule_ids": ["NL-VAT-RATE-001"],
                        "hash": "abc",
                        "changed_at": "2026-12-08T01:00:00+00:00",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        ledger = SettlementLedger(country="nl", packs_dir=tmp_path / "packs", timezone="Europe/Amsterdam")
        assert ledger.timezone_name == "Europe/Amsterdam"
        assert len(ledger.stale_source_warnings) == 2
        assert any("NL-VAT-RATE-001" in msg for msg in ledger.stale_source_warnings)
        assert any("2026-12-08" in msg for msg in ledger.stale_source_warnings)
        assert len(caught) >= 1

    # Also verifies default system timezone works when timezone=None
    with warnings.catch_warnings(record=True) as caught_default:
        warnings.simplefilter("always")
        ledger_default = SettlementLedger(country="nl", packs_dir=tmp_path / "packs")
        assert ledger_default.timezone_name
        assert len(caught_default) >= 1
