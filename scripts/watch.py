#!/usr/bin/env python3
"""Daily official regulatory source watcher for settlement-ledger-core.

Fetches each URL in sources.lock.json, strips HTML markup, hashes normalized text,
writes watch/<country>/<YYYY-MM-DD>.json when an existing hash changes, and updates
watch/latest.json. Never modifies rule packs automatically and always exits 0 so
transient upstream errors never fail scheduled CI workflows.
"""

from __future__ import annotations

import argparse
from datetime import datetime, tzinfo
import difflib
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Mapping, Optional
import urllib.request
from zoneinfo import ZoneInfo


DEFAULT_REPO_ROOT = Path(__file__).resolve().parent.parent


class _TextExtractor(HTMLParser):
    """Strips script/style blocks and extracts readable text lines."""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag.lower() in ("script", "style", "noscript"):
            self._skip_depth += 1
        elif tag.lower() in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "br", "td", "th"):
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style", "noscript") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag.lower() in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4"):
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [re.sub(r"\s+", " ", line).strip() for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def strip_html(raw_html: str) -> str:
    """Strips HTML markup into normalized non-empty lines."""
    parser = _TextExtractor()
    parser.feed(raw_html)
    parser.close()
    return parser.get_text()


def hash_text(text: str) -> str:
    """Returns deterministic SHA-256 hex digest of normalized text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fetch_text(
    url: str,
    timeout: int = 15,
    fixture_map: Optional[Mapping[str, str]] = None,
) -> str:
    """Reads a mapped local HTML fixture or fetches the URL over HTTPS."""
    if fixture_map and url in fixture_map:
        candidate = fixture_map[url]
        p = Path(candidate)
        if p.is_file():
            return p.read_text(encoding="utf-8")
        return candidate
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "settlement-ledger-core-source-watch/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        encoding = resp.headers.get_content_charset() or "utf-8"
        return raw.decode(encoding, errors="replace")


def _resolve_tz(tz_name: Optional[str]) -> tuple[tzinfo, str]:
    if tz_name:
        return ZoneInfo(tz_name), tz_name
    local_now = datetime.now().astimezone()
    tz = local_now.tzinfo or ZoneInfo("UTC")
    return tz, local_now.tzname() or "local"


def _write_github_outputs(
    github_output: Optional[Path],
    step_summary: Optional[Path],
    checked_count: int,
    changes_by_country: Dict[str, List[Dict[str, Any]]],
    errors: List[Dict[str, str]],
) -> None:
    total_changes = sum(len(items) for items in changes_by_country.values())
    changed_flag = "true" if total_changes > 0 else "false"
    summary_label = (
        ", ".join(f"{country} ({len(items)})" for country, items in sorted(changes_by_country.items()))
        if total_changes > 0
        else "none"
    )
    if github_output is not None:
        lines = [
            f"changed={changed_flag}",
            f"changed_count={total_changes}",
            f"changed_summary={summary_label}",
            f"error_count={len(errors)}",
        ]
        github_output.parent.mkdir(parents=True, exist_ok=True)
        with github_output.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")

    if step_summary is not None:
        md = [
            "## Official Source Watch Summary",
            f"- Sources checked: {checked_count}",
            f"- Sources changed: {total_changes} ({summary_label})",
            f"- Unreachable / fetch errors caught: {len(errors)}",
        ]
        if total_changes > 0:
            md.append("\n### Changed Sources (Human Review Required)")
            for country, items in sorted(changes_by_country.items()):
                for item in items:
                    md.append(f"- `{country}` `{item['url']}` (`{item['old_hash'][:10]}` -> `{item['new_hash'][:10]}`)")
        if errors:
            md.append("\n### Errors Caught (Deferred to Next Run)")
            for err in errors:
                md.append(f"- `{err['country']}` `{err['url']}`: {err['error']}")
        step_summary.parent.mkdir(parents=True, exist_ok=True)
        with step_summary.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(md) + "\n")


def run_watch(
    base_dir: Path = DEFAULT_REPO_ROOT,
    today: Optional[str] = None,
    tz_name: Optional[str] = None,
    timeout: int = 15,
    fixture_map: Optional[Mapping[str, str]] = None,
    github_output: Optional[Path] = None,
    step_summary: Optional[Path] = None,
) -> Dict[str, Any]:
    """Checks all URLs in sources.lock.json and records dated diffs when text changes."""
    tz, resolved_tz_name = _resolve_tz(tz_name)
    now = datetime.now(tz)
    run_date = today or now.strftime("%Y-%m-%d")
    now_iso = f"{today}T{now.strftime('%H:%M:%S%z')}" if today else now.isoformat(timespec="seconds")

    lock_path = base_dir / "sources.lock.json"
    if not lock_path.is_file():
        summary = {"changed": False, "changes": [], "errors": [{"country": "-", "url": str(lock_path), "error": "sources.lock.json missing"}], "checked": 0}
        _write_github_outputs(github_output, step_summary, 0, {}, summary["errors"])
        return summary

    lock_entries = json.loads(lock_path.read_text(encoding="utf-8")).get("sources", [])
    grouped: Dict[tuple[str, str], List[str]] = {}
    for entry in lock_entries:
        country = str(entry.get("country", "unknown")).strip().lower()
        url = str(entry.get("source_url", "")).strip()
        rule_id = str(entry.get("rule_id", "")).strip()
        if not url:
            continue
        grouped.setdefault((country, url), []).append(rule_id)

    watch_dir = base_dir / "watch"
    latest_path = watch_dir / "latest.json"
    latest_data: Dict[str, Any] = {"timezone": resolved_tz_name, "checked_at": now_iso, "sources": {}}
    if latest_path.is_file():
        try:
            loaded = json.loads(latest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                latest_data = loaded
                latest_data.setdefault("sources", {})
        except json.JSONDecodeError:
            pass

    changes_by_country: Dict[str, List[Dict[str, Any]]] = {}
    errors: List[Dict[str, str]] = []
    baseline_added = False

    for (country, url), rule_ids in grouped.items():
        try:
            raw_html = fetch_text(url, timeout=timeout, fixture_map=fixture_map)
        except Exception as exc:
            errors.append({"country": country, "url": url, "error": str(exc)})
            continue

        norm_text = strip_html(raw_html)
        new_lines = norm_text.splitlines()
        new_hash = hash_text(norm_text)
        prev = latest_data["sources"].get(url)

        if prev is None:
            latest_data["sources"][url] = {
                "country": country,
                "rule_ids": sorted(set(rule_ids)),
                "hash": new_hash,
                "changed_at": None,
                "text_lines": new_lines,
            }
            baseline_added = True
            continue

        old_hash = prev.get("hash")
        if old_hash != new_hash:
            old_lines = list(prev.get("text_lines") or [])
            diff_lines = [
                line
                for line in difflib.unified_diff(old_lines, new_lines, lineterm="", n=1)
                if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
            ]
            change_obj = {
                "url": url,
                "country": country,
                "rule_ids": sorted(set(rule_ids)),
                "old_hash": old_hash,
                "new_hash": new_hash,
                "changed_lines": diff_lines,
            }
            changes_by_country.setdefault(country, []).append(change_obj)
            latest_data["sources"][url] = {
                "country": country,
                "rule_ids": sorted(set(rule_ids)),
                "hash": new_hash,
                "changed_at": now_iso,
                "text_lines": new_lines,
            }

    wrote_files: List[str] = []
    for country, country_changes in sorted(changes_by_country.items()):
        country_dir = watch_dir / country
        country_dir.mkdir(parents=True, exist_ok=True)
        dated_path = country_dir / f"{run_date}.json"
        dated_payload = {"country": country, "date": run_date, "timezone": resolved_tz_name, "changes": country_changes}
        dated_path.write_text(json.dumps(dated_payload, indent=2) + "\n", encoding="utf-8")
        wrote_files.append(str(dated_path))

    if changes_by_country or baseline_added:
        latest_data["timezone"] = resolved_tz_name
        latest_data["checked_at"] = now_iso
        watch_dir.mkdir(parents=True, exist_ok=True)
        latest_path.write_text(json.dumps(latest_data, indent=2) + "\n", encoding="utf-8")
        wrote_files.append(str(latest_path))

    flat_changes = [item for items in changes_by_country.values() for item in items]
    _write_github_outputs(github_output, step_summary, len(grouped), changes_by_country, errors)
    return {
        "changed": bool(flat_changes),
        "changes": flat_changes,
        "errors": errors,
        "checked": len(grouped),
        "wrote_files": wrote_files,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Watch official sources listed in sources.lock.json.")
    parser.add_argument("--base-dir", type=Path, default=DEFAULT_REPO_ROOT)
    parser.add_argument("--timezone", type=str, default=None)
    parser.add_argument("--timeout", type=int, default=15)
    parser.add_argument("--fixture-missing-ok", action="store_true", help="Exit 0 even when offline/unreachable")
    args = parser.parse_args(argv)

    gh_out = Path(os.environ["GITHUB_OUTPUT"]) if os.environ.get("GITHUB_OUTPUT") else None
    gh_sum = Path(os.environ["GITHUB_STEP_SUMMARY"]) if os.environ.get("GITHUB_STEP_SUMMARY") else None
    result = run_watch(
        base_dir=args.base_dir,
        tz_name=args.timezone,
        timeout=args.timeout,
        github_output=gh_out,
        step_summary=gh_sum,
    )
    print(json.dumps({"checked": result["checked"], "changed": result["changed"], "errors": len(result["errors"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
