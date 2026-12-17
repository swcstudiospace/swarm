"""Fail-closed merge-gate evaluator for Muse 5/5 and required CI checks.

Every refusal path produces a reason string and ``allowed=False``; only an open, mergeable PR
with every required check completed green, a parsed Muse score at or above the target, and no
unresolved blocking findings or OPEN blocking HITL items is allowed. One flake re-run is allowed
only when the sole blockers are failed conclusions on checks that actually ran.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from .errors import ErrorCode, SwarmError

__all__ = [
    "ALLOWED_CONCLUSIONS",
    "CheckResult",
    "MergeDecision",
    "MuseVerdict",
    "can_rerun_flake",
    "evaluate_merge_gate",
    "parse_checks",
    "parse_muse_verdict",
]

ALLOWED_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})


@dataclass
class CheckResult:
    """One CI check run."""

    name: str
    status: str
    conclusion: str | None = None


@dataclass
class MuseVerdict:
    """Parsed Muse review verdict; ``score is None`` means unavailable or unparseable."""

    score: int | None
    findings: list[dict[str, Any]] = field(default_factory=list)
    available: bool = True
    parse_error: str | None = None


@dataclass
class MergeDecision:
    """Result of evaluating the merge gate."""

    allowed: bool
    reasons: list[str]
    flake_rerun_allowed: bool
    checks_ok: bool
    muse_ok: bool


def parse_checks(payload: Any) -> list[CheckResult]:
    """Parse a CI checks payload (list or ``{"checks": [...]}``); malformed entries raise E-CONTRACT."""
    raw = payload.get("checks") if isinstance(payload, dict) else payload
    if not isinstance(raw, list):
        raise SwarmError(ErrorCode.E_CONTRACT, "checks payload must be a list or {\"checks\": [...]}")
    out: list[CheckResult] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise SwarmError(ErrorCode.E_CONTRACT, f"check[{idx}] is not an object")
        name = entry.get("name")
        status = entry.get("status")
        conclusion = entry.get("conclusion")
        if not isinstance(name, str) or not name.strip():
            raise SwarmError(ErrorCode.E_CONTRACT, f"check[{idx}] has an invalid name")
        if not isinstance(status, str) or not status.strip():
            raise SwarmError(ErrorCode.E_CONTRACT, f"check[{idx}] has an invalid status")
        if conclusion is not None and not isinstance(conclusion, str):
            raise SwarmError(ErrorCode.E_CONTRACT, f"check[{idx}] has an invalid conclusion")
        out.append(
            CheckResult(
                name=name.strip(),
                status=status.strip().lower(),
                conclusion=None if conclusion is None else conclusion.strip().lower(),
            )
        )
    return out


def parse_muse_verdict(payload: Any, *, status: int = 200, available: bool = True) -> MuseVerdict:
    """Parse a Muse verdict payload fail-closed: anything malformed yields ``score=None``."""
    if not available:
        return MuseVerdict(score=None, findings=[], available=False, parse_error="verdict unavailable")
    if status != 200:
        return MuseVerdict(score=None, findings=[], available=True, parse_error=f"HTTP {status}")
    if not isinstance(payload, dict):
        return MuseVerdict(score=None, findings=[], available=True, parse_error="payload is not an object")
    score = payload.get("score")
    if isinstance(score, bool) or not isinstance(score, int):
        return MuseVerdict(score=None, findings=[], available=True, parse_error="score missing or not an integer")
    if score < 0 or score > 5:
        return MuseVerdict(score=None, findings=[], available=True, parse_error=f"score {score} out of range")
    findings = payload.get("findings", [])
    if not isinstance(findings, list) or any(not isinstance(entry, dict) for entry in findings):
        return MuseVerdict(score=None, findings=[], available=True, parse_error="findings is not a list of objects")
    return MuseVerdict(score=score, findings=list(findings), available=True, parse_error=None)


def evaluate_merge_gate(
    *,
    required_checks: Sequence[str],
    checks: Sequence[CheckResult],
    muse: MuseVerdict,
    target_score: int = 5,
    unresolved_blocking: int = 0,
    hitl_open_blocking: int = 0,
    pr_state: str = "open",
    mergeable: bool = True,
    flake_reruns_used: int = 0,
) -> MergeDecision:
    """Evaluate the merge gate fail-closed; every failing condition contributes a reason."""
    reasons: list[str] = []
    if pr_state != "open":
        reasons.append(f"pr state is {pr_state!r}, not open")
    if not mergeable:
        reasons.append("pr is not mergeable")

    by_name: dict[str, CheckResult] = {}
    for check in checks:
        by_name[check.name] = check

    checks_ok = True
    only_failed_conclusions = True
    for name in required_checks:
        result = by_name.get(name)
        if result is None:
            checks_ok = False
            only_failed_conclusions = False
            reasons.append(f"required check missing: {name}")
            continue
        if result.status != "completed":
            checks_ok = False
            only_failed_conclusions = False
            reasons.append(f"required check pending: {name} ({result.status})")
            continue
        conclusion = (result.conclusion or "").strip().lower()
        if conclusion not in ALLOWED_CONCLUSIONS:
            checks_ok = False
            if not conclusion:
                only_failed_conclusions = False
            reasons.append(f"required check failed: {name} ({result.conclusion})")

    muse_ok = True
    if not muse.available:
        muse_ok = False
        reasons.append("muse verdict unavailable")
    elif muse.parse_error is not None:
        muse_ok = False
        reasons.append(f"muse verdict unparseable: {muse.parse_error}")
    elif muse.score is None:
        muse_ok = False
        reasons.append("muse score missing")
    elif muse.score < target_score:
        muse_ok = False
        reasons.append(f"muse score {muse.score} below target {target_score}")

    if unresolved_blocking > 0:
        reasons.append(f"unresolved blocking findings: {unresolved_blocking}")
    if hitl_open_blocking > 0:
        reasons.append(f"hitl blocking items open: {hitl_open_blocking}")

    allowed = len(reasons) == 0
    base_clean = (
        pr_state == "open"
        and mergeable
        and unresolved_blocking == 0
        and hitl_open_blocking == 0
    )
    flake_rerun_allowed = (
        not allowed
        and flake_reruns_used == 0
        and not checks_ok
        and only_failed_conclusions
        and muse_ok
        and base_clean
    )
    return MergeDecision(
        allowed=allowed,
        reasons=reasons,
        flake_rerun_allowed=flake_rerun_allowed,
        checks_ok=checks_ok,
        muse_ok=muse_ok,
    )


def can_rerun_flake(decision: MergeDecision, flake_reruns_used: int) -> bool:
    """Whether the single recorded flake re-run is still available for this decision."""
    return decision.flake_rerun_allowed and flake_reruns_used == 0
