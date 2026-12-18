"""E10: salient-memory commit path — hash-only payloads (P-SPE-20 Phase 5).

A swarm run produces many outcomes; only a few are worth governed memory:
a verdict-grade result or a discovered hazard. This module is the outcome
sibling of :mod:`swarm.lane_lessons` (the lesson path): it defines the
salience bar those outcomes must clear, and the commit path that carries
them — hash-only — through the governed door (:func:`swarm.memory.memory_write`).

Laws (ADR 0004/0006 terms, per the E10 spec):

* **Hash-only payloads.** The raw salient content never crosses the door.
  What is written is a structured record naming the category, the salience
  score, the provenance join keys, and the sha256 digest of the canonical
  raw content — never the content itself, its title, or any substring.
* **Closed kinds.** The memory kind is chosen from the existing closed
  :data:`swarm.memory.KIND_MAP` vocabulary (``decision`` for verdict-grade
  outcomes, ``retro`` for hazards); no new kind is invented.
* **Provenance-carrying.** Every candidate carries correlation/task/attempt
  plus graph/node/agent/repo join keys, bound into the write's idempotency
  key by the memory layer.
* **Door contract.** A denied write raises ``SwarmError(E-POLICY)`` from
  the memory layer and this module never catches, retries or downgrades
  it: policy refusals are loud. Below-bar outcomes are not offered at all
  (no search, no write).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from . import memory as _memory
from .errors import SwarmError  # noqa: F401  (re-exported for callers' E-POLICY handling)

#: The salience bar. An outcome scoring at or above it may be offered;
#: anything below is not offered at all.
SALIENCE_BAR = 0.70

#: Categories this path recognises. Anything else scores zero.
CATEGORY_VERDICT = "verdict"
CATEGORY_HAZARD = "hazard"
CATEGORIES: tuple[str, ...] = (CATEGORY_VERDICT, CATEGORY_HAZARD)

_CATEGORY_BASE = {CATEGORY_VERDICT: 0.45, CATEGORY_HAZARD: 0.50}
_SEVERITY_POINTS = {"critical": 0.35, "high": 0.25, "medium": 0.10, "low": 0.0}
_VERDICT_POINTS = {
    "fail": 0.30, "failed": 0.30, "blocked": 0.30, "reject": 0.30, "rejected": 0.30,
    "pass": 0.15, "passed": 0.15, "approved": 0.15,
}

#: Commit states.
COMMITTED = "COMMITTED"
BELOW_BAR = "BELOW_BAR"
QUARANTINED = "QUARANTINED"
PROPOSAL = "PROPOSAL"
CONFLICT = "CONFLICT"
UNAVAILABLE = "UNAVAILABLE"
EMPTY = "EMPTY"
STATES: tuple[str, ...] = (COMMITTED, BELOW_BAR, QUARANTINED, PROPOSAL, CONFLICT, UNAVAILABLE, EMPTY)


@dataclass(frozen=True)
class SalienceAssessment:
    score: float
    above_bar: bool
    reasons: tuple[str, ...]


def _norm(value: object) -> str:
    return " ".join(str(value or "").split()).lower()


def assess_salience(outcome: Mapping[str, Any]) -> SalienceAssessment:
    """Score ``outcome`` against the salience bar. Pure; no I/O.

    Category comes from ``category``/``outcome_kind`` (``hazard`` when a
    ``hazard`` field is present, ``verdict`` when a ``verdict`` field is).
    Score = category base + severity points + verdict points, capped at 1.
    An explicit numeric ``salience`` in [0,1] overrides the computed score.
    """
    reasons: list[str] = []
    category = _norm(outcome.get("category") or outcome.get("outcome_kind"))
    if not category and outcome.get("hazard"):
        category = CATEGORY_HAZARD
    if not category and outcome.get("verdict"):
        category = CATEGORY_VERDICT
    explicit = outcome.get("salience")
    if isinstance(explicit, (int, float)) and not isinstance(explicit, bool) and 0.0 <= float(explicit) <= 1.0:
        score = float(explicit)
        reasons.append(f"explicit salience {score:.2f}")
        return SalienceAssessment(score=score, above_bar=score >= SALIENCE_BAR, reasons=tuple(reasons))
    if category not in _CATEGORY_BASE:
        return SalienceAssessment(score=0.0, above_bar=False, reasons=(f"unrecognised category {category!r}: not salient",))
    score = _CATEGORY_BASE[category]
    reasons.append(f"category {category}: base {score:.2f}")
    severity = _norm(outcome.get("severity"))
    if severity in _SEVERITY_POINTS and _SEVERITY_POINTS[severity]:
        score += _SEVERITY_POINTS[severity]
        reasons.append(f"severity {severity}: +{_SEVERITY_POINTS[severity]:.2f}")
    verdict = _norm(outcome.get("verdict"))
    if verdict in _VERDICT_POINTS and _VERDICT_POINTS[verdict]:
        score += _VERDICT_POINTS[verdict]
        reasons.append(f"verdict {verdict}: +{_VERDICT_POINTS[verdict]:.2f}")
    score = min(1.0, round(score, 4))
    return SalienceAssessment(score=score, above_bar=score >= SALIENCE_BAR, reasons=tuple(reasons))


def content_digest(outcome: Mapping[str, Any]) -> str:
    """sha256 hex of the canonical raw salient content. The content itself never leaves this function."""
    raw = outcome.get("content") or outcome.get("detail") or outcome.get("hazard") or outcome.get("text") or ""
    canonical = json.dumps(
        {
            "category": _norm(outcome.get("category") or outcome.get("outcome_kind")),
            "verdict": _norm(outcome.get("verdict")),
            "severity": _norm(outcome.get("severity")),
            "content": str(raw),
        },
        separators=(",", ":"), ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SalientCandidate:
    category: str  # "verdict" | "hazard"
    kind: str  # closed swarm memory kind: "decision" | "retro"
    scope: str  # "graph" | "repo" | "global"
    digest: str  # sha256 of the raw content (the ONLY content-derived value that crosses the door)
    salience: float
    correlation_id: str
    task_id: str
    attempt: int = 1
    graph_id: str | None = None
    repo: str | None = None
    node_id: str | None = None
    agent: str | None = None

    def payload_text(self) -> str:
        """The hash-only text written through the door. Contains no raw content."""
        lines = [
            f"salient outcome ({self.category}): sha256:{self.digest}",
            f"salience: {self.salience:.2f} (bar {SALIENCE_BAR:.2f})",
            f"provenance: correlation={self.correlation_id} task={self.task_id} attempt={self.attempt}",
        ]
        keys = " ".join(
            part for part in (
                f"graph={self.graph_id}" if self.graph_id else "",
                f"node={self.node_id}" if self.node_id else "",
                f"agent={self.agent}" if self.agent else "",
                f"repo={self.repo}" if self.repo else "",
            ) if part
        )
        if keys:
            lines.append(f"keys: {keys}")
        return "\n".join(lines)

    @property
    def subject(self) -> str:
        return f"salient:{self.category}:{self.digest[:16]}"


def build_candidate(outcome: Mapping[str, Any]) -> SalientCandidate | None:
    """Build a hash-only candidate, or None when below the bar / content-free."""
    raw = outcome.get("content") or outcome.get("detail") or outcome.get("hazard") or outcome.get("text") or ""
    if not str(raw).strip():
        return None
    assessment = assess_salience(outcome)
    if not assessment.above_bar:
        return None
    category = _norm(outcome.get("category") or outcome.get("outcome_kind"))
    if not category and outcome.get("hazard"):
        category = CATEGORY_HAZARD
    if not category and outcome.get("verdict"):
        category = CATEGORY_VERDICT
    kind = "retro" if category == CATEGORY_HAZARD else "decision"
    graph_id = outcome.get("graph_id") or None
    repo = outcome.get("repo") or None
    attempt = outcome.get("attempt", 1)
    try:
        attempt = int(attempt)
    except (TypeError, ValueError):
        attempt = 1
    return SalientCandidate(
        category=category,
        kind=kind,
        scope="graph" if graph_id else ("repo" if repo else "global"),
        digest=content_digest(outcome),
        salience=assessment.score,
        correlation_id=str(outcome.get("correlation_id") or ""),
        task_id=str(outcome.get("task_id") or ""),
        attempt=attempt if attempt >= 1 else 1,
        graph_id=str(graph_id) if graph_id else None,
        repo=str(repo) if repo else None,
        node_id=str(outcome.get("node_id") or outcome.get("unit_id") or "") or None,
        agent=str(outcome.get("agent") or outcome.get("surface") or "") or None,
    )


@dataclass(frozen=True)
class CommitResult:
    state: str
    digest: str
    entry_id: str | None = None
    wrote: bool = False
    reason: str = ""
    idempotency_key: str = ""
    salience: float = 0.0


def _map_outcome(outcome: _memory.WriteOutcome) -> str:
    if outcome.ok:
        return COMMITTED
    if outcome.status == _memory.PROPOSAL:
        return PROPOSAL
    if outcome.status == _memory.QUARANTINED:
        return QUARANTINED
    if outcome.status == _memory.CONFLICT:
        return CONFLICT
    return UNAVAILABLE


def commit(
    candidate: SalientCandidate | None,
    *,
    write: Callable[..., _memory.WriteOutcome] | None = None,
) -> CommitResult:
    """Commit one candidate through the governed door.

    A denied write raises ``SwarmError(E-POLICY)`` — propagated unchanged,
    never caught, retried or downgraded here. ``None`` (below-bar / empty)
    commits nothing: ``BELOW_BAR`` with no write attempted.
    """
    if candidate is None:
        return CommitResult(state=BELOW_BAR, digest="", reason="below salience bar or empty: not offered")
    send = write or _memory.memory_write
    kw: dict[str, Any] = {
        "correlation_id": candidate.correlation_id,
        "task_id": candidate.task_id,
        "attempt": candidate.attempt,
        "subject": candidate.subject,
    }
    if candidate.graph_id:
        kw["graph_id"] = candidate.graph_id
    if candidate.repo:
        kw["repo"] = candidate.repo
    outcome = send(candidate.kind, candidate.scope, candidate.payload_text(), **kw)  # E-POLICY propagates
    return CommitResult(
        state=_map_outcome(outcome),
        digest=candidate.digest,
        entry_id=outcome.entry_id,
        wrote=True,
        reason=outcome.reason,
        idempotency_key=outcome.idempotency_key,
        salience=candidate.salience,
    )


def commit_outcome(
    outcome: Mapping[str, Any],
    *,
    write: Callable[..., _memory.WriteOutcome] | None = None,
) -> CommitResult:
    """Assess, build and commit one raw outcome in a single call."""
    candidate = build_candidate(outcome)
    if candidate is None:
        assessment = assess_salience(outcome)
        return CommitResult(
            state=BELOW_BAR if str(outcome.get("content") or outcome.get("detail") or outcome.get("hazard") or outcome.get("text") or "").strip() else EMPTY,
            digest=content_digest(outcome) if str(outcome.get("content") or outcome.get("detail") or outcome.get("hazard") or outcome.get("text") or "").strip() else "",
            reason=f"salience {assessment.score:.2f} below bar {SALIENCE_BAR:.2f}: not offered",
            salience=assessment.score,
        )
    return commit(candidate, write=write)
