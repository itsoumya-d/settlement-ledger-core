"""Private-market fund administration engine: Admin Intake routing, capital call bank reconciliation, and 4-tier European LPA waterfall distributions."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .ledger import ConflictError, LedgerError, PostingLine


class FundAdminError(LedgerError):
    """Raised when fund accounting, intake, or waterfall invariants fail."""


class IntakeConflictError(ConflictError):
    """Raised when a duplicate message_id arrives with altered payload contents."""


def _require_non_empty(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FundAdminError(f"{label} must be a non-empty string.")
    return value.strip()


def _require_int(value: Any, label: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise FundAdminError(f"{label} must be an integer (got {type(value).__name__}).")
    if value < minimum:
        raise FundAdminError(f"{label} must be >= {minimum} (got {value}).")
    return value


def _require_bps(value: Any, label: str) -> int:
    bps = _require_int(value, label, minimum=0)
    if bps > 10_000:
        raise FundAdminError(f"{label} must be <= 10000 basis points (got {bps}).")
    return bps


def _stable_digest(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def allocate_prorata_minor(
    total_minor: int,
    weights: Sequence[Tuple[str, int]],
) -> Dict[str, int]:
    """Allocates an exact minor-unit integer amount across weighted entities using largest remainder."""
    total = _require_int(total_minor, "total_minor", minimum=0)
    if not weights:
        raise FundAdminError("weights must contain at least one entity.")

    validated: List[Tuple[str, int]] = []
    seen: set[str] = set()
    for entity_id, raw_weight in weights:
        key = _require_non_empty(entity_id, "entity_id")
        if key in seen:
            raise FundAdminError(f"Duplicate entity_id '{key}' in pro-rata weights.")
        seen.add(key)
        w = _require_int(raw_weight, f"weight[{key}]", minimum=0)
        validated.append((key, w))

    if total == 0:
        return {key: 0 for key, _ in validated}

    weight_sum = sum(w for _, w in validated)
    if weight_sum <= 0:
        raise FundAdminError("Sum of pro-rata weights must be positive when total_minor > 0.")

    allocations: Dict[str, int] = {}
    remainders: List[Tuple[int, str]] = []
    allocated_sum = 0
    for key, w in validated:
        numerator = total * w
        base, rem = divmod(numerator, weight_sum)
        allocations[key] = base
        allocated_sum += base
        # Negate remainder so descending remainder / ascending key tie-break stays deterministic.
        remainders.append((-rem, key))

    leftover = total - allocated_sum
    remainders.sort()
    for idx in range(leftover):
        _, key = remainders[idx]
        allocations[key] += 1
    return allocations


# ---------------------------------------------------------------------------
# 1. Admin Intake Triage & Deterministic Agent/Human Routing
# ---------------------------------------------------------------------------


_HIGH_RISK_KEYWORDS = (
    "bank account",
    "wire instruction",
    "iban",
    "swift",
    "bsb",
    "routing number",
    "redemption",
    "side letter",
    "transfer ownership",
    "dispute",
)

_ROUTINE_INTENT_RULES: Tuple[Tuple[str, str, Tuple[str, ...]], ...] = (
    (
        "statement_copy",
        "statements-agent@intake.local",
        ("capital account statement", "quarterly statement", "statement copy", "investor statement"),
    ),
    (
        "tax_k1_request",
        "tax-k1-agent@intake.local",
        ("k-1", "k1", "tax package", "withholding certificate", "w-8ben"),
    ),
    (
        "address_change",
        "registry-agent@intake.local",
        ("mailing address", "update address", "postal address"),
    ),
    (
        "kyc_aml_submission",
        "onboarding-agent@intake.local",
        ("kyc", "aml", "passport", "proof of address", "subscription document"),
    ),
)


@dataclass(frozen=True)
class IntakeMessage:
    """Inbound investor/manager email or document event entering Admin Intake."""

    message_id: str
    sender_email: str
    recipient_mailbox: str
    subject: str
    body_text: str
    investor_id: Optional[str] = None
    fund_id: Optional[str] = None
    attachments: Tuple[str, ...] = ()

    def canonical_payload(self) -> Dict[str, Any]:
        return {
            "message_id": _require_non_empty(self.message_id, "message_id"),
            "sender_email": _require_non_empty(self.sender_email, "sender_email").lower(),
            "recipient_mailbox": _require_non_empty(self.recipient_mailbox, "recipient_mailbox").lower(),
            "subject": (self.subject or "").strip(),
            "body_text": (self.body_text or "").strip(),
            "investor_id": self.investor_id.strip() if self.investor_id else None,
            "fund_id": self.fund_id.strip() if self.fund_id else None,
            "attachments": sorted(a.strip() for a in self.attachments if a and a.strip()),
        }


@dataclass(frozen=True)
class IntakeDecision:
    """Deterministic routing decision produced by AdminIntakeRouter."""

    message_id: str
    intent: str
    route: str  # "background_agent" | "human_review" | "security_quarantine"
    target_mailbox: str
    approved_sender: bool
    requires_human_approval: bool
    reasons: Tuple[str, ...]
    deduplicated: bool
    digest: str


class AdminIntakeRouter:
    """Fail-closed intake triage engine routing verified requests to background agents or human operators."""

    def __init__(
        self,
        *,
        approved_emails: Iterable[str] = (),
        approved_domains: Iterable[str] = (),
        human_queue_mailbox: str = "fund-ops-review@intake.local",
        quarantine_mailbox: str = "security-quarantine@intake.local",
    ) -> None:
        self._approved_emails = {
            _require_non_empty(e, "approved_email").lower() for e in approved_emails
        }
        self._approved_domains = {
            _require_non_empty(d, "approved_domain").lower().lstrip("@") for d in approved_domains
        }
        self._human_mailbox = _require_non_empty(human_queue_mailbox, "human_queue_mailbox").lower()
        self._quarantine_mailbox = _require_non_empty(quarantine_mailbox, "quarantine_mailbox").lower()
        self._seen: Dict[str, Tuple[str, IntakeDecision]] = {}

    def is_approved_sender(self, sender_email: str) -> bool:
        normalized = _require_non_empty(sender_email, "sender_email").lower()
        if "@" not in normalized or normalized.count("@") != 1:
            return False
        local, domain = normalized.split("@", 1)
        if not local or not domain:
            return False
        return normalized in self._approved_emails or domain in self._approved_domains

    def route(self, message: IntakeMessage) -> IntakeDecision:
        if not isinstance(message, IntakeMessage):
            raise FundAdminError("message must be an IntakeMessage.")
        payload = message.canonical_payload()
        msg_id = payload["message_id"]
        digest = _stable_digest(payload)

        if msg_id in self._seen:
            prev_digest, prev_decision = self._seen[msg_id]
            if prev_digest != digest:
                raise IntakeConflictError(
                    f"Conflicting payload for already-triaged message_id '{msg_id}'."
                )
            return IntakeDecision(
                message_id=prev_decision.message_id,
                intent=prev_decision.intent,
                route=prev_decision.route,
                target_mailbox=prev_decision.target_mailbox,
                approved_sender=prev_decision.approved_sender,
                requires_human_approval=prev_decision.requires_human_approval,
                reasons=prev_decision.reasons,
                deduplicated=True,
                digest=prev_decision.digest,
            )

        approved = self.is_approved_sender(payload["sender_email"])
        if not approved:
            decision = IntakeDecision(
                message_id=msg_id,
                intent="unverified_sender",
                route="security_quarantine",
                target_mailbox=self._quarantine_mailbox,
                approved_sender=False,
                requires_human_approval=True,
                reasons=("sender_not_on_approved_allowlist",),
                deduplicated=False,
                digest=digest,
            )
            self._seen[msg_id] = (digest, decision)
            return decision

        combined_text = f"{payload['subject']} {payload['body_text']}".lower()
        high_risk_hits = [kw for kw in _HIGH_RISK_KEYWORDS if kw in combined_text]
        if high_risk_hits:
            decision = IntakeDecision(
                message_id=msg_id,
                intent="high_risk_financial_or_legal_change",
                route="human_review",
                target_mailbox=self._human_mailbox,
                approved_sender=True,
                requires_human_approval=True,
                reasons=tuple(f"matched_high_risk:{kw}" for kw in high_risk_hits),
                deduplicated=False,
                digest=digest,
            )
            self._seen[msg_id] = (digest, decision)
            return decision

        matched_intents: List[Tuple[str, str]] = []
        for intent_name, mailbox, keywords in _ROUTINE_INTENT_RULES:
            if any(kw in combined_text for kw in keywords):
                matched_intents.append((intent_name, mailbox))

        if len(matched_intents) == 1:
            intent_name, mailbox = matched_intents[0]
            reasons: List[str] = [f"matched_routine_rule:{intent_name}"]
            # Regulatory KYC/AML submissions require both investor identity and an attachment.
            if intent_name == "kyc_aml_submission" and (
                not payload["investor_id"] or not payload["attachments"]
            ):
                decision = IntakeDecision(
                    message_id=msg_id,
                    intent=intent_name,
                    route="human_review",
                    target_mailbox=self._human_mailbox,
                    approved_sender=True,
                    requires_human_approval=True,
                    reasons=(*reasons, "missing_investor_id_or_kyc_attachment"),
                    deduplicated=False,
                    digest=digest,
                )
            elif not payload["investor_id"]:
                decision = IntakeDecision(
                    message_id=msg_id,
                    intent=intent_name,
                    route="human_review",
                    target_mailbox=self._human_mailbox,
                    approved_sender=True,
                    requires_human_approval=True,
                    reasons=(*reasons, "missing_investor_id_for_automated_dispatch"),
                    deduplicated=False,
                    digest=digest,
                )
            else:
                decision = IntakeDecision(
                    message_id=msg_id,
                    intent=intent_name,
                    route="background_agent",
                    target_mailbox=mailbox,
                    approved_sender=True,
                    requires_human_approval=False,
                    reasons=tuple(reasons),
                    deduplicated=False,
                    digest=digest,
                )
        else:
            reason = (
                "ambiguous_multi_intent"
                if len(matched_intents) > 1
                else "unclassified_request_default_human"
            )
            decision = IntakeDecision(
                message_id=msg_id,
                intent="general_investor_inquiry",
                route="human_review",
                target_mailbox=self._human_mailbox,
                approved_sender=True,
                requires_human_approval=True,
                reasons=(reason,),
                deduplicated=False,
                digest=digest,
            )

        self._seen[msg_id] = (digest, decision)
        return decision


# ---------------------------------------------------------------------------
# 2. Capital Call Allocation & Bank Deposit Reconciliation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InvestorCommitment:
    """Single Limited Partner (LP) capital commitment and tax profile."""

    investor_id: str
    commitment_minor: int
    paid_in_minor: int = 0
    unreturned_capital_minor: int = 0
    accrued_pref_minor: int = 0
    withholding_bps: int = 0

    def __post_init__(self) -> None:
        _require_non_empty(self.investor_id, "investor_id")
        _require_int(self.commitment_minor, "commitment_minor", minimum=1)
        _require_int(self.paid_in_minor, "paid_in_minor", minimum=0)
        _require_int(self.unreturned_capital_minor, "unreturned_capital_minor", minimum=0)
        _require_int(self.accrued_pref_minor, "accrued_pref_minor", minimum=0)
        _require_bps(self.withholding_bps, "withholding_bps")


@dataclass(frozen=True)
class BankDeposit:
    """Inbound bank transaction matched against capital call obligations."""

    deposit_id: str
    reference_code: str
    amount_minor: int
    investor_id: Optional[str] = None

    def canonical_payload(self) -> Dict[str, Any]:
        return {
            "deposit_id": _require_non_empty(self.deposit_id, "deposit_id"),
            "reference_code": _require_non_empty(self.reference_code, "reference_code"),
            "amount_minor": _require_int(self.amount_minor, "amount_minor", minimum=1),
            "investor_id": self.investor_id.strip() if self.investor_id else None,
        }


@dataclass(frozen=True)
class ReconciliationResult:
    """Outcome of matching a single bank deposit to a capital call obligation."""

    deposit_id: str
    status: str  # "matched_exact" | "partial_payment" | "overpayment_suspense" | "unmatched_suspense"
    investor_id: Optional[str]
    applied_minor: int
    suspense_minor: int
    remaining_due_minor: int
    postings: Tuple[PostingLine, ...]
    deduplicated: bool


@dataclass(frozen=True)
class CapitalCallPlan:
    """Issued capital call notices keyed by notice reference code and investor_id."""

    call_id: str
    total_call_minor: int
    investor_due_minor: Dict[str, int]
    reference_by_investor: Dict[str, str]


class CapitalCallReconciler:
    """Generates exact minor-unit capital calls and idempotently reconciles bank deposits."""

    def __init__(self, investors: Sequence[InvestorCommitment]) -> None:
        if not investors:
            raise FundAdminError("At least one InvestorCommitment is required.")
        self._investors: Dict[str, InvestorCommitment] = {}
        for inv in investors:
            if inv.investor_id in self._investors:
                raise FundAdminError(f"Duplicate investor_id '{inv.investor_id}'.")
            self._investors[inv.investor_id] = inv
        self._outstanding_by_ref: Dict[str, Tuple[str, int]] = {}  # ref -> (investor_id, due_minor)
        self._deposits_seen: Dict[str, Tuple[str, ReconciliationResult]] = {}
        self._ledger_entries: List[Tuple[PostingLine, ...]] = []
        self._suspense_total_minor: int = 0

    def issue_capital_call(self, call_id: str, total_call_minor: int) -> CapitalCallPlan:
        cid = _require_non_empty(call_id, "call_id")
        amount = _require_int(total_call_minor, "total_call_minor", minimum=1)
        total_unfunded = sum(
            max(0, inv.commitment_minor - inv.paid_in_minor) for inv in self._investors.values()
        )
        if amount > total_unfunded:
            raise FundAdminError(
                f"Capital call {amount} exceeds unfunded fund commitments {total_unfunded}."
            )
        weights = [
            (inv.investor_id, max(0, inv.commitment_minor - inv.paid_in_minor))
            for inv in self._investors.values()
        ]
        allocations = allocate_prorata_minor(amount, weights)
        refs: Dict[str, str] = {}
        for inv_id, due in allocations.items():
            ref = f"{cid}:{inv_id}"
            if ref in self._outstanding_by_ref:
                raise FundAdminError(f"Capital call '{cid}' already exists.")
            refs[inv_id] = ref
            if due > 0:
                self._outstanding_by_ref[ref] = (inv_id, due)
        return CapitalCallPlan(
            call_id=cid,
            total_call_minor=amount,
            investor_due_minor=allocations,
            reference_by_investor=refs,
        )

    def reconcile_deposit(self, deposit: BankDeposit) -> ReconciliationResult:
        if not isinstance(deposit, BankDeposit):
            raise FundAdminError("deposit must be a BankDeposit.")
        payload = deposit.canonical_payload()
        dep_id = payload["deposit_id"]
        digest = _stable_digest(payload)

        if dep_id in self._deposits_seen:
            prev_digest, prev_res = self._deposits_seen[dep_id]
            if prev_digest != digest:
                raise ConflictError(
                    f"Conflicting deposit payload for idempotent deposit_id '{dep_id}'."
                )
            return ReconciliationResult(
                deposit_id=prev_res.deposit_id,
                status=prev_res.status,
                investor_id=prev_res.investor_id,
                applied_minor=prev_res.applied_minor,
                suspense_minor=prev_res.suspense_minor,
                remaining_due_minor=prev_res.remaining_due_minor,
                postings=prev_res.postings,
                deduplicated=True,
            )

        ref = payload["reference_code"]
        amt = payload["amount_minor"]
        match = self._outstanding_by_ref.get(ref)

        if match is None or (payload["investor_id"] and payload["investor_id"] != match[0]):
            self._suspense_total_minor += amt
            postings = (
                PostingLine("cash:fund_clearing", amt),
                PostingLine("suspense:unmatched_deposits", -amt),
            )
            self._ledger_entries.append(postings)
            res = ReconciliationResult(
                deposit_id=dep_id,
                status="unmatched_suspense",
                investor_id=match[0] if match else payload["investor_id"],
                applied_minor=0,
                suspense_minor=amt,
                remaining_due_minor=match[1] if match else 0,
                postings=postings,
                deduplicated=False,
            )
            self._deposits_seen[dep_id] = (digest, res)
            return res

        inv_id, due = match
        inv = self._investors[inv_id]
        if due == 0:
            self._suspense_total_minor += amt
            postings = (
                PostingLine("cash:fund_clearing", amt),
                PostingLine(f"suspense:overpayment:{inv_id}", -amt),
            )
            self._ledger_entries.append(postings)
            res = ReconciliationResult(
                deposit_id=dep_id,
                status="overpayment_suspense",
                investor_id=inv_id,
                applied_minor=0,
                suspense_minor=amt,
                remaining_due_minor=0,
                postings=postings,
                deduplicated=False,
            )
            self._deposits_seen[dep_id] = (digest, res)
            return res

        applied = min(amt, due)
        suspense = amt - applied
        remaining = due - applied
        self._outstanding_by_ref[ref] = (inv_id, remaining)
        self._investors[inv_id] = InvestorCommitment(
            investor_id=inv.investor_id,
            commitment_minor=inv.commitment_minor,
            paid_in_minor=inv.paid_in_minor + applied,
            unreturned_capital_minor=inv.unreturned_capital_minor + applied,
            accrued_pref_minor=inv.accrued_pref_minor,
            withholding_bps=inv.withholding_bps,
        )

        lines: List[PostingLine] = [
            PostingLine("cash:fund_clearing", amt),
            PostingLine(f"investor:{inv_id}:called_capital", -applied),
        ]
        if suspense > 0:
            self._suspense_total_minor += suspense
            lines.append(PostingLine(f"suspense:overpayment:{inv_id}", -suspense))
        postings = tuple(lines)
        self._ledger_entries.append(postings)

        if suspense > 0:
            status = "overpayment_suspense"
        elif remaining > 0:
            status = "partial_payment"
        else:
            status = "matched_exact"

        res = ReconciliationResult(
            deposit_id=dep_id,
            status=status,
            investor_id=inv_id,
            applied_minor=applied,
            suspense_minor=suspense,
            remaining_due_minor=remaining,
            postings=postings,
            deduplicated=False,
        )
        self._deposits_seen[dep_id] = (digest, res)
        return res

    @property
    def suspense_total_minor(self) -> int:
        return self._suspense_total_minor

    @property
    def ledger_entries(self) -> Tuple[Tuple[PostingLine, ...], ...]:
        return tuple(self._ledger_entries)

    def investor_snapshot(self, investor_id: str) -> InvestorCommitment:
        key = _require_non_empty(investor_id, "investor_id")
        if key not in self._investors:
            raise FundAdminError(f"Unknown investor_id '{key}'.")
        return self._investors[key]


# ---------------------------------------------------------------------------
# 3. 4-Tier European LPA Waterfall Distribution & Withholding Engine
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LPAWaterfallTerms:
    """European whole-fund waterfall parameters expressed in basis points."""

    carry_bps: int = 2000  # 20.00% carried interest
    gp_catchup_share_bps: int = 10000  # 100% catch-up to GP until carry ratio reached

    def __post_init__(self) -> None:
        carry = _require_bps(self.carry_bps, "carry_bps")
        if carry >= 10_000:
            raise FundAdminError("carry_bps must be < 10000 so LPs participate in residual profits.")
        _require_bps(self.gp_catchup_share_bps, "gp_catchup_share_bps")


@dataclass(frozen=True)
class InvestorDistributionLine:
    """Exact minor-unit breakdown per LP across tiers and withholding tax."""

    investor_id: str
    return_of_capital_minor: int
    preferred_return_minor: int
    profit_split_minor: int
    gross_distribution_minor: int
    tax_withheld_minor: int
    net_payout_minor: int


@dataclass(frozen=True)
class WaterfallResult:
    """Auditable 4-tier European waterfall result with balanced double-entry journal postings."""

    total_distributable_minor: int
    tier1_roc_minor: int
    tier2_pref_minor: int
    tier3_gp_catchup_minor: int
    tier4_lp_split_minor: int
    tier4_gp_carry_minor: int
    gp_total_carry_minor: int
    lp_lines: Tuple[InvestorDistributionLine, ...]
    postings: Tuple[PostingLine, ...]


def run_european_waterfall(
    total_distributable_minor: int,
    investors: Sequence[InvestorCommitment],
    terms: Optional[LPAWaterfallTerms] = None,
) -> WaterfallResult:
    """Executes an exact minor-unit 4-tier European LPA distribution waterfall with WHT."""
    distributable = _require_int(total_distributable_minor, "total_distributable_minor", minimum=0)
    if not investors:
        raise FundAdminError("At least one InvestorCommitment is required.")
    seen: set[str] = set()
    for inv in investors:
        if inv.investor_id in seen:
            raise FundAdminError(f"Duplicate investor_id '{inv.investor_id}'.")
        seen.add(inv.investor_id)
    waterfall = terms or LPAWaterfallTerms()

    remaining = distributable

    # Tier 1: Return of Capital (pro-rata to unreturned_capital_minor)
    total_roc_owed = sum(inv.unreturned_capital_minor for inv in investors)
    tier1 = min(remaining, total_roc_owed)
    remaining -= tier1
    roc_alloc = (
        allocate_prorata_minor(
            tier1, [(inv.investor_id, inv.unreturned_capital_minor) for inv in investors]
        )
        if tier1 > 0
        else {inv.investor_id: 0 for inv in investors}
    )

    # Tier 2: Preferred Return Hurdle (pro-rata to accrued_pref_minor)
    total_pref_owed = sum(inv.accrued_pref_minor for inv in investors)
    tier2 = min(remaining, total_pref_owed)
    remaining -= tier2
    pref_alloc = (
        allocate_prorata_minor(
            tier2, [(inv.investor_id, inv.accrued_pref_minor) for inv in investors]
        )
        if tier2 > 0
        else {inv.investor_id: 0 for inv in investors}
    )

    # Tier 3: GP Catch-Up until cumulative GP carry reaches carry/(1-carry) of Tier 2 pref (when gp_catchup_share_bps > 0)
    tier3_gp = 0
    tier3_lp = 0
    if remaining > 0 and waterfall.carry_bps > 0 and waterfall.gp_catchup_share_bps > 0 and tier2 > 0:
        # Catch-up target so GP holds carry_bps of (tier2 + catchup_total):
        # If catchup_share is alpha = gp_catchup_share_bps / 10000 and c = carry_bps / 10000,
        # GP receives alpha * X >= c * (tier2 + X) when alpha > c:
        # X_needed = ceil(c * tier2 / (alpha - c)) ... wait: integer-safe formula when alpha == 1.0:
        # GP needs GP_target = floor(tier2 * c / (1 - c)) when alpha == 10000;
        # more generally if gp_catchup_share_bps > carry_bps, catchup phase ends when GP share catches up to carry_bps.
        if waterfall.gp_catchup_share_bps > waterfall.carry_bps:
            numerator = tier2 * waterfall.carry_bps
            denom = waterfall.gp_catchup_share_bps - waterfall.carry_bps
            max_catchup_pool = numerator // denom
            catchup_pool = min(remaining, max_catchup_pool)
            tier3_gp = (catchup_pool * waterfall.gp_catchup_share_bps) // 10_000
            tier3_lp = catchup_pool - tier3_gp
            remaining -= catchup_pool

    # Tier 4: Residual Carried Interest Split (LP: 10000 - carry_bps, GP: carry_bps)
    tier4_gp = (remaining * waterfall.carry_bps) // 10_000
    tier4_lp = remaining - tier4_gp

    total_lp_profit_split = tier3_lp + tier4_lp
    commit_weights = [(inv.investor_id, inv.commitment_minor) for inv in investors]
    split_alloc = (
        allocate_prorata_minor(total_lp_profit_split, commit_weights)
        if total_lp_profit_split > 0
        else {inv.investor_id: 0 for inv in investors}
    )

    lp_lines: List[InvestorDistributionLine] = []
    postings: List[PostingLine] = []
    if distributable > 0:
        postings.append(PostingLine("cash:distribution_pool", distributable))

    for inv in investors:
        iid = inv.investor_id
        roc = roc_alloc[iid]
        pref = pref_alloc[iid]
        split = split_alloc[iid]
        gross = roc + pref + split
        # Withholding applies to income/gain distributions (preferred return + profit split), not return of cost basis.
        taxable_gain = pref + split
        wht = (taxable_gain * inv.withholding_bps) // 10_000
        net = gross - wht
        lp_lines.append(
            InvestorDistributionLine(
                investor_id=iid,
                return_of_capital_minor=roc,
                preferred_return_minor=pref,
                profit_split_minor=split,
                gross_distribution_minor=gross,
                tax_withheld_minor=wht,
                net_payout_minor=net,
            )
        )
        if net > 0:
            postings.append(PostingLine(f"payable:lp:{iid}", -net))
        if wht > 0:
            postings.append(PostingLine(f"tax:withholding:{iid}", -wht))

    gp_total = tier3_gp + tier4_gp
    if gp_total > 0:
        postings.append(PostingLine("payable:gp:carried_interest", -gp_total))

    return WaterfallResult(
        total_distributable_minor=distributable,
        tier1_roc_minor=tier1,
        tier2_pref_minor=tier2,
        tier3_gp_catchup_minor=tier3_gp,
        tier4_lp_split_minor=tier4_lp,
        tier4_gp_carry_minor=tier4_gp,
        gp_total_carry_minor=gp_total,
        lp_lines=tuple(lp_lines),
        postings=tuple(postings),
    )
