"""Core double-entry settlement ledger engine using integer minor units."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
import warnings
from zoneinfo import ZoneInfo


DEFAULT_PACKS_DIR = Path(__file__).resolve().parent.parent / "packs"


class LedgerError(ValueError):
    """Raised when ledger posting invariants or input validations fail."""


class ConflictError(LedgerError):
    """Raised when an idempotency key is replayed with a different payload."""


class PackNotFoundError(LedgerError):
    """Raised when a regulatory/market rule pack is missing or corrupt."""


@dataclass(frozen=True)
class PostingLine:
    """Single immutable double-entry ledger leg expressed in integer minor units."""

    account: str
    delta_minor: int

    def __post_init__(self) -> None:
        if not isinstance(self.account, str) or not self.account.strip():
            raise LedgerError("PostingLine account must be a non-empty string.")
        if isinstance(self.delta_minor, bool) or not isinstance(self.delta_minor, int):
            raise LedgerError("PostingLine delta_minor must be integer minor units.")


@dataclass(frozen=True)
class SettlementReceipt:
    """Deterministic result returned by SettlementLedger writes."""

    idempotency_key: str
    country: str
    net_minor: int
    tax_minor: int
    gross_minor: int
    requires_full_tax_invoice: bool
    deduplicated: bool
    digest: str


def list_supported_countries(packs_dir: Optional[Path] = None) -> List[str]:
    """Lists country rule packs present under `packs/`."""
    base = packs_dir or DEFAULT_PACKS_DIR
    if not base.is_dir():
        return []
    return sorted(p.name for p in base.iterdir() if p.is_dir() and (p / "rules.json").is_file())


def load_country_pack(country: str, packs_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Loads a rule pack JSON by explicit country code without silent fallback."""
    if not isinstance(country, str) or not country.strip():
        raise PackNotFoundError("Country code must be a non-empty string.")
    code = country.strip().lower()
    base = packs_dir or DEFAULT_PACKS_DIR
    target = base / code / "rules.json"
    if not target.is_file():
        supported = list_supported_countries(base)
        raise PackNotFoundError(
            f"Unknown country pack '{country}'. Supported packs: {supported}."
        )
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PackNotFoundError(f"Invalid JSON in rule pack '{target}': {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
        raise PackNotFoundError(f"Invalid rule pack schema in '{target}'.")
    return data


def _extract_rule_values(pack: Dict[str, Any]) -> tuple[int, int, tuple[str, ...]]:
    rate_bps: Optional[int] = None
    max_simplified: Optional[int] = None
    methods: tuple[str, ...] = ("subtotal",)
    for rule in pack.get("rules", []):
        vals = rule.get("values") or {}
        if "rate_bps" in vals and not vals.get("rate_tier"):
            rate_bps = int(vals["rate_bps"])
        if "max_simplified_total_minor" in vals:
            max_simplified = int(vals["max_simplified_total_minor"])
        if "supported_methods" in vals and isinstance(vals["supported_methods"], list):
            methods = tuple(str(m) for m in vals["supported_methods"])
    if rate_bps is None or max_simplified is None:
        raise PackNotFoundError("Country rule pack is missing required rate or invoice threshold fields.")
    return rate_bps, max_simplified, methods


def _extract_extended_rules(pack: Dict[str, Any], standard_bps: int) -> tuple[Dict[str, int], Optional[int]]:
    tiers: Dict[str, int] = {"standard": standard_bps}
    reg_threshold: Optional[int] = None
    for rule in pack.get("rules", []):
        vals = rule.get("values") or {}
        if "rate_tier" in vals and "rate_bps" in vals:
            tiers[str(vals["rate_tier"]).strip().lower()] = int(vals["rate_bps"])
        if "registration_threshold_minor" in vals:
            reg_threshold = int(vals["registration_threshold_minor"])
    return tiers, reg_threshold


def _resolve_timezone(timezone: Optional[str]) -> tuple[Any, str]:
    if timezone:
        return ZoneInfo(timezone), timezone
    local_now = datetime.now().astimezone()
    tz = local_now.tzinfo or ZoneInfo("UTC")
    return tz, local_now.tzname() or "local"


def _check_source_freshness(
    country: str,
    pack: Dict[str, Any],
    repo_root: Path,
    timezone: Optional[str],
) -> tuple[str, List[str]]:
    tz, tz_name = _resolve_timezone(timezone)
    latest_path = repo_root / "watch" / "latest.json"
    if not latest_path.is_file():
        return tz_name, []
    try:
        latest = json.loads(latest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return tz_name, []
    sources = latest.get("sources") or {}
    stale_msgs: List[str] = []
    for rule in pack.get("rules", []):
        url = str(rule.get("source_url") or "")
        checked_on = str(rule.get("checked_on") or "")
        entry = sources.get(url)
        if not entry or not entry.get("changed_at") or not checked_on:
            continue
        raw_changed = str(entry["changed_at"])
        try:
            dt = datetime.fromisoformat(raw_changed)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo("UTC"))
            changed_date = dt.astimezone(tz).date().isoformat()
        except ValueError:
            changed_date = raw_changed[:10]
        if checked_on < changed_date:
            msg = (
                f"Rule '{rule.get('id', '?')}' for '{country}' checked_on {checked_on} is older "
                f"than latest watched change on {changed_date} ({tz_name}) for {url}"
            )
            stale_msgs.append(msg)
            warnings.warn(msg, UserWarning, stacklevel=3)
    return tz_name, stale_msgs


class SettlementLedger:
    """Double-entry, idempotent minor-unit ledger backed by country rule packs."""

    def __init__(
        self,
        country: str = "sg",
        packs_dir: Optional[Path] = None,
        timezone: Optional[str] = None,
    ) -> None:
        self.country = country.strip().lower() if isinstance(country, str) else ""
        base_packs = packs_dir or DEFAULT_PACKS_DIR
        self.pack = load_country_pack(self.country, packs_dir=base_packs)
        self.rate_bps, self.max_simplified_total_minor, self.supported_methods = _extract_rule_values(self.pack)
        self.rate_tiers, self.registration_threshold_minor = _extract_extended_rules(self.pack, self.rate_bps)
        self.timezone_name, self.stale_source_warnings = _check_source_freshness(
            self.country,
            self.pack,
            base_packs.parent,
            timezone,
        )
        self._balances: Dict[str, int] = {}
        self._journal: List[List[PostingLine]] = []
        self._idempotency: Dict[str, tuple[str, Any]] = {}
        self._recorded_net: Dict[str, int] = {}

    def post(self, idempotency_key: str, lines: Sequence[PostingLine]) -> str:
        """Commits a zero-sum batch of PostingLine deltas idempotently."""
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise LedgerError("idempotency_key must be a non-empty string.")
        if not lines:
            raise LedgerError("Postings list must be non-empty.")

        total = sum(line.delta_minor for line in lines)
        if total != 0:
            raise LedgerError(f"Double-entry batch must sum to zero minor units, got {total}.")

        serialized = json.dumps(
            [{"account": l.account, "delta_minor": l.delta_minor} for l in lines],
            sort_keys=True,
        )
        digest = hashlib.sha256(f"{self.country}:{serialized}".encode("utf-8")).hexdigest()

        existing = self._idempotency.get(idempotency_key)
        if existing is not None:
            if existing[0] != digest:
                raise ConflictError(
                    f"Idempotency key '{idempotency_key}' reused with different payload."
                )
            return existing[0]

        for line in lines:
            self._balances[line.account] = self._balances.get(line.account, 0) + line.delta_minor
        self._journal.append(list(lines))
        self._idempotency[idempotency_key] = (digest, list(lines))
        return digest

    def _resolve_tier_bps(self, rate_tier: str) -> int:
        key = rate_tier.strip().lower() if isinstance(rate_tier, str) else ""
        if key not in self.rate_tiers:
            raise LedgerError(
                f"Unsupported VAT/GST rate_tier '{rate_tier}' for '{self.country}'. Supported: {sorted(self.rate_tiers)}."
            )
        return self.rate_tiers[key]

    def requires_vat_registration(self, annual_taxable_turnover_minor: int) -> bool:
        """Return True when rolling 12-month taxable turnover strictly exceeds the country VAT threshold."""
        if self.registration_threshold_minor is None:
            raise LedgerError(f"Registration threshold rule is not configured for '{self.country}'.")
        if isinstance(annual_taxable_turnover_minor, bool) or not isinstance(annual_taxable_turnover_minor, int) or annual_taxable_turnover_minor < 0:
            raise LedgerError("annual_taxable_turnover_minor must be a non-negative integer in minor units.")
        return annual_taxable_turnover_minor > self.registration_threshold_minor

    def settle_taxable_trade(
        self,
        idempotency_key: str,
        net_minor: int,
        clearing_account: str = "cash_clearing",
        revenue_account: str = "fee_revenue",
        tax_account: str = "tax_payable",
        rate_tier: str = "standard",
    ) -> SettlementReceipt:
        """Calculates tax in integer minor units via active country pack and commits zero-sum legs."""
        if isinstance(net_minor, bool) or not isinstance(net_minor, int) or net_minor <= 0:
            raise LedgerError("net_minor must be a positive integer in minor units.")
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise LedgerError("idempotency_key must be a non-empty string.")

        tier_bps = self._resolve_tier_bps(rate_tier)
        # Half-up integer minor-unit tax calculation (avoids IEEE-754 rounding drift).
        tax_minor = (net_minor * tier_bps + 5000) // 10000
        gross_minor = net_minor + tax_minor
        requires_full = gross_minor > self.max_simplified_total_minor

        lines = [
            PostingLine(clearing_account, gross_minor),
            PostingLine(revenue_account, -net_minor),
            PostingLine(tax_account, -tax_minor),
        ]

        already_present = idempotency_key in self._idempotency
        digest = self.post(idempotency_key, lines)
        if not already_present:
            self._recorded_net[idempotency_key] = net_minor

        return SettlementReceipt(
            idempotency_key=idempotency_key,
            country=self.country,
            net_minor=net_minor,
            tax_minor=tax_minor,
            gross_minor=gross_minor,
            requires_full_tax_invoice=requires_full,
            deduplicated=already_present,
            digest=digest,
        )

    def settle_taxable_items(
        self,
        idempotency_key: str,
        item_nets_minor: Sequence[int],
        method: str = "subtotal",
        clearing_account: str = "cash_clearing",
        revenue_account: str = "fee_revenue",
        tax_account: str = "tax_payable",
        rate_tier: str = "standard",
    ) -> SettlementReceipt:
        """Calculates GST across line items using the chosen pack method and posts balanced legs."""
        if not item_nets_minor:
            raise LedgerError("item_nets_minor must be non-empty.")
        if method not in self.supported_methods:
            raise LedgerError(f"Unsupported tax method '{method}' for '{self.country}'. Supported: {self.supported_methods}.")
        tier_bps = self._resolve_tier_bps(rate_tier)
        validated: List[int] = []
        for item in item_nets_minor:
            if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
                raise LedgerError("Every item net amount must be a positive integer in minor units.")
            validated.append(item)

        net_minor = sum(validated)
        if method == "item_by_item":
            tax_minor = sum((item * tier_bps + 5000) // 10000 for item in validated)
        else:
            tax_minor = (net_minor * tier_bps + 5000) // 10000
        gross_minor = net_minor + tax_minor
        requires_full = gross_minor > self.max_simplified_total_minor

        lines = [
            PostingLine(clearing_account, gross_minor),
            PostingLine(revenue_account, -net_minor),
            PostingLine(tax_account, -tax_minor),
        ]
        already_present = idempotency_key in self._idempotency
        digest = self.post(idempotency_key, lines)
        return SettlementReceipt(
            idempotency_key=idempotency_key,
            country=self.country,
            net_minor=net_minor,
            tax_minor=tax_minor,
            gross_minor=gross_minor,
            requires_full_tax_invoice=requires_full,
            deduplicated=already_present,
            digest=digest,
        )

    def post_credit_note(
        self,
        idempotency_key: str,
        net_minor: int,
        tax_minor: int,
        clearing_account: str = "cash_clearing",
        revenue_account: str = "fee_revenue",
        tax_account: str = "tax_payable",
    ) -> SettlementReceipt:
        """Posts an idempotent zero-sum credit note reversing net revenue and output tax."""
        if isinstance(net_minor, bool) or not isinstance(net_minor, int) or net_minor <= 0:
            raise LedgerError("net_minor must be a positive integer in minor units.")
        if isinstance(tax_minor, bool) or not isinstance(tax_minor, int) or tax_minor < 0:
            raise LedgerError("tax_minor must be a non-negative integer in minor units.")
        gross_minor = net_minor + tax_minor
        lines = [
            PostingLine(clearing_account, -gross_minor),
            PostingLine(revenue_account, net_minor),
            PostingLine(tax_account, tax_minor),
        ]
        already_present = idempotency_key in self._idempotency
        digest = self.post(idempotency_key, lines)
        return SettlementReceipt(
            idempotency_key=idempotency_key,
            country=self.country,
            net_minor=-net_minor,
            tax_minor=-tax_minor,
            gross_minor=-gross_minor,
            requires_full_tax_invoice=gross_minor > self.max_simplified_total_minor,
            deduplicated=already_present,
            digest=digest,
        )

    def account_balance(self, account: str) -> int:
        return self._balances.get(account, 0)

    def trial_balance_net(self) -> int:
        return sum(self._balances.values())

    def transaction_count(self) -> int:
        return len(self._journal)
