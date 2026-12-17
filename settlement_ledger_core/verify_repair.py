"""Rubric-driven verify-and-repair loop for settlement outputs with JSONL round logging."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from .ledger import LedgerError, list_supported_countries

DEFAULT_RUBRIC_PATH = Path(__file__).resolve().parent.parent / "rubric.json"
_HEX_CHARS = set("0123456789abcdef")


@dataclass(frozen=True)
class VerifyResult:
    score: int
    passed: bool
    pass_threshold: int
    failed_checks: List[str]
    mechanical_failures: List[str]
    needs_human_review: List[str]


@dataclass(frozen=True)
class LoopResult:
    score_before: int
    score_after: int
    passed: bool
    rounds_executed: int
    repaired_fields: List[str]
    needs_human_review: List[str]
    output: Dict[str, Any]


def load_rubric(rubric_path: Optional[Path] = None) -> Dict[str, Any]:
    """Load and validate weighted checks from rubric.json."""
    target = Path(rubric_path) if rubric_path is not None else DEFAULT_RUBRIC_PATH
    if not target.is_file():
        raise LedgerError(f"Missing rubric file: {target}")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LedgerError(f"Malformed rubric file {target}: {exc}") from exc
    checks = data.get("checks") if isinstance(data, dict) else None
    if not isinstance(checks, list) or not checks:
        raise LedgerError(f"Invalid rubric schema in {target}")
    if sum(int(c.get("weight", 0)) for c in checks) != 100:
        raise LedgerError(f"Rubric check weights in {target} must sum to 100")
    return data


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _eval_check(cid: str, payload: Dict[str, Any], supported: List[str]) -> bool:
    if cid == "VR-01":
        k = payload.get("idempotency_key")
        return isinstance(k, str) and bool(k.strip()) and k == k.strip()
    if cid == "VR-02":
        c = payload.get("country")
        return isinstance(c, str) and c in supported
    if cid == "VR-03":
        return isinstance(payload.get("deduplicated"), bool) and isinstance(payload.get("requires_full_tax_invoice"), bool)
    if cid == "VR-04":
        d = payload.get("digest")
        return isinstance(d, str) and len(d) == 64 and all(ch in _HEX_CHARS for ch in d)
    if cid == "VR-05":
        net, tax, gross = payload.get("net_minor"), payload.get("tax_minor"), payload.get("gross_minor")
        if not (_is_int(net) and _is_int(tax) and _is_int(gross)):
            return False
        return (net + tax == gross) and ((net >= 0 and tax >= 0 and gross >= 0) or (net <= 0 and tax <= 0 and gross <= 0))
    raise LedgerError(f"Unsupported rubric check id: {cid}")


def verify_output(payload: Dict[str, Any], rubric_path: Optional[Path] = None) -> VerifyResult:
    """Score a settlement receipt 0..100 against rubric.json without mutating payload."""
    if not isinstance(payload, dict) or len(payload) == 0:
        raise LedgerError("Payload to verify must be a non-empty dict.")
    rubric = load_rubric(rubric_path)
    supported = list_supported_countries() or ["sg", "nl", "gb"]
    score = 0
    failed: List[str] = []
    mech: List[str] = []
    human: List[str] = []
    for chk in rubric["checks"]:
        cid = str(chk["id"])
        if _eval_check(cid, payload, supported):
            score += int(chk["weight"])
        else:
            failed.append(cid)
            (mech if chk.get("mechanical") else human).append(cid)
    thresh = int(rubric.get("pass_threshold", 80))
    return VerifyResult(score=score, passed=score >= thresh, pass_threshold=thresh, failed_checks=failed, mechanical_failures=mech, needs_human_review=human)


def _repair_mechanical(work: Dict[str, Any], mech_failures: List[str], supported: List[str]) -> List[str]:
    repaired: List[str] = []
    if "VR-01" in mech_failures and isinstance(work.get("idempotency_key"), str) and work["idempotency_key"].strip():
        work["idempotency_key"] = work["idempotency_key"].strip()
        repaired.append("idempotency_key")
    if "VR-02" in mech_failures and isinstance(work.get("country"), str):
        norm = work["country"].strip().lower()
        if norm in supported:
            work["country"] = norm
            repaired.append("country")
    if "VR-03" in mech_failures:
        if work.get("deduplicated") is None:
            work["deduplicated"] = False
            repaired.append("deduplicated")
        if work.get("requires_full_tax_invoice") is None:
            work["requires_full_tax_invoice"] = False
            repaired.append("requires_full_tax_invoice")
    if "VR-04" in mech_failures:
        raw_d = work.get("digest")
        if isinstance(raw_d, str) and len(raw_d.strip().lower()) == 64 and all(ch in _HEX_CHARS for ch in raw_d.strip().lower()):
            work["digest"] = raw_d.strip().lower()
            repaired.append("digest")
        elif isinstance(raw_d, str) and not raw_d.strip():
            canonical = f"{work.get('idempotency_key','')}|{work.get('country','')}|{work.get('net_minor')}|{work.get('tax_minor')}|{work.get('gross_minor')}"
            work["digest"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            repaired.append("digest")
    return repaired


def repair_and_verify_loop(
    payload: Dict[str, Any],
    *,
    rubric_path: Optional[Path] = None,
    ledger_path: Optional[Path] = None,
    max_rounds: int = 3,
) -> LoopResult:
    """Repair mechanical issues up to max_rounds (1..3), log each round to JSONL, and report human-review items."""
    if not isinstance(payload, dict) or len(payload) == 0:
        raise LedgerError("Payload to repair must be a non-empty dict.")
    if isinstance(max_rounds, bool) or not isinstance(max_rounds, int) or max_rounds < 1 or max_rounds > 3:
        raise LedgerError("max_rounds must be between 1 and 3.")

    work = dict(payload)
    supported = list_supported_countries() or ["sg", "nl", "gb"]
    initial = verify_output(work, rubric_path=rubric_path)
    current = initial
    all_repaired: List[str] = []
    rounds_run = 0
    ledger_lines: List[str] = []

    for r in range(1, max_rounds + 1):
        rounds_run = r
        step_before = current.score
        fixes = _repair_mechanical(work, current.mechanical_failures, supported)
        all_repaired.extend(fixes)
        current = verify_output(work, rubric_path=rubric_path)
        ledger_lines.append(json.dumps({
            "round": r,
            "score_before": step_before,
            "score_after": current.score,
            "repaired_fields": fixes,
            "needs_human_review": current.needs_human_review,
            "passed": current.passed,
        }))
        if current.passed or not fixes:
            break

    if ledger_path is not None:
        lp = Path(ledger_path)
        if not lp.parent.is_dir():
            raise LedgerError(f"ledger parent directory does not exist: {lp.parent}")
        try:
            with lp.open("a", encoding="utf-8") as fh:
                for line in ledger_lines:
                    fh.write(line + "\n")
        except OSError as exc:
            raise LedgerError(f"Failed writing ledger {lp}: {exc}") from exc

    return LoopResult(
        score_before=initial.score,
        score_after=current.score,
        passed=current.passed,
        rounds_executed=rounds_run,
        repaired_fields=sorted(set(all_repaired)),
        needs_human_review=current.needs_human_review,
        output=work,
    )


if __name__ == "__main__":
    sample_broken = {
        "idempotency_key": "  tx-sg-cli-001  ",
        "country": "  SG ",
        "net_minor": 1000,
        "tax_minor": 90,
        "gross_minor": 1090,
        "deduplicated": None,
        "requires_full_tax_invoice": None,
        "digest": "",
    }
    sample_human = {**sample_broken, "idempotency_key": "tx-sg-cli-002", "country": "sg", "deduplicated": False, "requires_full_tax_invoice": False, "gross_minor": 9999}
    r_fix = repair_and_verify_loop(sample_broken)
    r_hum = repair_and_verify_loop(sample_human)
    print(json.dumps({
        "repairable_fixture": {"score_before": r_fix.score_before, "score_after": r_fix.score_after, "passed": r_fix.passed, "repaired_fields": r_fix.repaired_fields},
        "non_mechanical_fixture": {"score_before": r_hum.score_before, "score_after": r_hum.score_after, "passed": r_hum.passed, "needs_human_review": r_hum.needs_human_review, "gross_minor": r_hum.output["gross_minor"]},
    }, indent=2))
