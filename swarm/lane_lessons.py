"""X2 hindsight write-back: offer structured lane lessons to governed memory.

A lane (or unit) close produces raw outcome fields (verdict, failure mode,
root cause or a first-pass pattern, plus graph/node/agent join keys).
:func:`build_candidate` turns those into a structured, redaction-friendly
candidate — never raw lane prose — and :func:`offer` hands it to the
governed substrate write (:mod:`swarm.memory`). Lanes propose, governance
disposes: the substrate may admit, quarantine, hold for review, or report a
conflict, and that verdict is what the offer reports.

Fail-open: the memory path being down (or answering badly) yields
``UNAVAILABLE`` and never raises, so unit close is unaffected. Every write
goes through :func:`swarm.memory.memory_write`, whose idempotency key is
stable for one logical write: retrying the same candidate replays instead
of double-writing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from . import memory as _memory

#: Hard cap on candidate text. Oversized lane material is summarized down
#: to this (head + omission marker + tail), never silently truncated.
TEXT_CAP = 2000
_HEAD_CHARS = 1200
_TAIL_CHARS = 600

#: Offer states. ``EMPTY`` means there was nothing to offer (no lesson in
#: the outcome); every other value names what the governance path decided.
ADMITTED = "ADMITTED"
CITED = "CITED"
SUPERSESSION_CANDIDATE = "SUPERSESSION_CANDIDATE"
QUARANTINED = "QUARANTINED"
PROPOSAL = "PROPOSAL"
CONFLICT = "CONFLICT"
UNAVAILABLE = "UNAVAILABLE"
EMPTY = "EMPTY"

STATES: tuple[str, ...] = (
    ADMITTED,
    CITED,
    SUPERSESSION_CANDIDATE,
    QUARANTINED,
    PROPOSAL,
    CONFLICT,
    UNAVAILABLE,
    EMPTY,
)


def _norm_subject(value: object) -> str:
    """Normalise a subject for dedup: whitespace-collapsed, case-folded."""
    return " ".join(str(value or "").split()).lower()


def _summarize(text: str) -> tuple[str, bool]:
    """Fit ``text`` under :data:`TEXT_CAP`; returns ``(text, summarized)``."""
    if len(text) <= TEXT_CAP:
        return text, False
    marker = "[...summarized: %d chars omitted...]"
    # Reserve room for the longest plausible marker, then fill exactly.
    tail = _TAIL_CHARS
    head = TEXT_CAP - tail - len(marker % 0) - 8
    omitted = len(text) - head - tail
    marked = marker % omitted
    return text[:head] + "\n" + marked + "\n" + text[-tail:], True


@dataclass(frozen=True)
class LessonCandidate:
    """A structured lesson ready to offer: kind, scope, subject and capped text."""

    kind: str  # "retro" | "pattern"
    scope: str  # "graph" | "repo" | "global"
    subject: str  # normalized failure mode (or pattern title)
    text: str  # structured, <= TEXT_CAP
    summarized: bool  # True when lane material was summarized to the cap
    correlation_id: str
    task_id: str
    attempt: int = 1
    graph_id: str | None = None
    repo: str | None = None
    node_id: str | None = None
    agent: str | None = None
    supersedes: str | None = None  # entry id this lesson contradicts (supersession proposal)


def build_candidate(outcome: Mapping[str, Any]) -> LessonCandidate | None:
    """Build a structured lesson from unit-close ``outcome`` fields.

    Reads ``verdict``, ``failure_mode``, ``root_cause`` / ``pattern``
    (``first_pass_pattern`` accepted as an alias), the join keys
    ``graph_id`` / ``node_id`` (``unit_id`` alias) / ``agent``
    (``surface`` alias), ``repo``, the write identity
    ``correlation_id`` / ``task_id`` / ``attempt``, and an optional
    ``supersedes`` (``contradicts`` alias) entry id for a lesson this
    outcome contradicts. Returns ``None`` when the outcome carries no
    lesson (no failure mode, root cause or pattern): empty outcomes
    write nothing.
    """
    failure_mode = str(outcome.get("failure_mode") or "").strip()
    root_cause = str(outcome.get("root_cause") or "").strip()
    pattern = str(outcome.get("pattern") or outcome.get("first_pass_pattern") or "").strip()
    if not failure_mode and not root_cause and not pattern:
        return None

    kind = "retro" if (failure_mode or root_cause) else "pattern"
    raw_subject = failure_mode or pattern or root_cause.splitlines()[0]
    subject = _norm_subject(raw_subject)
    if not subject:
        return None

    verdict = str(outcome.get("verdict") or "").strip()
    graph_id = outcome.get("graph_id") or None
    node_id = outcome.get("node_id") or outcome.get("unit_id") or None
    agent = outcome.get("agent") or outcome.get("surface") or None
    repo = outcome.get("repo") or None
    keys = " ".join(
        part
        for part in (
            f"graph={graph_id}" if graph_id else "",
            f"node={node_id}" if node_id else "",
            f"agent={agent}" if agent else "",
        )
        if part
    )
    lines = [f"lane lesson ({kind}): {failure_mode or pattern}"]
    if kind == "retro" and root_cause:
        lines.append(f"root cause: {root_cause}")
    if verdict:
        lines.append(f"verdict: {verdict}")
    if keys:
        lines.append(f"keys: {keys}")
    text, summarized = _summarize("\n".join(lines))

    scope = "graph" if graph_id else ("repo" if repo else "global")
    supersedes = outcome.get("supersedes") or outcome.get("contradicts") or None
    attempt = outcome.get("attempt", 1)
    try:
        attempt = int(attempt)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        attempt = 1
    return LessonCandidate(
        kind=kind,
        scope=scope,
        subject=subject,
        text=text,
        summarized=summarized,
        correlation_id=str(outcome.get("correlation_id") or ""),
        task_id=str(outcome.get("task_id") or ""),
        attempt=attempt if attempt >= 1 else 1,
        graph_id=str(graph_id) if graph_id else None,
        repo=str(repo) if repo else None,
        node_id=str(node_id) if node_id else None,
        agent=str(agent) if agent else None,
        supersedes=str(supersedes) if supersedes else None,
    )


@dataclass(frozen=True)
class OfferResult:
    """What offering one candidate decided. ``wrote`` tells whether a POST went out."""

    state: str
    subject: str
    entry_id: str | None = None
    supersedes: str | None = None
    wrote: bool = False
    reason: str = ""
    idempotency_key: str = ""


def _write_kwargs(candidate: LessonCandidate) -> dict[str, Any]:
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
    return kw


def _map_outcome(outcome: _memory.WriteOutcome) -> str:
    if outcome.ok:
        return ADMITTED
    if outcome.status == _memory.PROPOSAL:
        return PROPOSAL
    if outcome.status == _memory.QUARANTINED:
        return QUARANTINED
    if outcome.status == _memory.CONFLICT:
        return CONFLICT
    return UNAVAILABLE


def _known_down_skip() -> str | None:
    """Why memory is known down before any POST, else None.

    A known-down memory (the X1 function map, or the substrate integration
    off) skips the offer without a single POST: nothing went out, so the
    caller reports ``wrote=False``. Anything discovered only mid-flight is
    UNKNOWN — the POST may have landed — and stays retry-safe by key.
    Never raises.
    """
    try:
        from . import store_capabilities as _sc

        get = getattr(_sc, "get", None)
        if callable(get):
            try:
                state = get("memory")
            except Exception:
                state = None
            down = getattr(_sc, "DOWN", "down")
            degraded = getattr(_sc, "DEGRADED", "degraded")
            if state in (down, degraded):
                return f"skip: x1 memory-function:{state}, no write attempted"
    except Exception:
        pass
    try:
        from . import substrate_client as _client

        if not _client.enabled():
            return "substrate.disabled"
    except Exception:
        pass
    return None


def offer(
    candidate: LessonCandidate | None,
    *,
    search: Callable[..., list[dict[str, Any]]] | None = None,
    write: Callable[..., _memory.WriteOutcome] | None = None,
) -> OfferResult:
    """Offer ``candidate`` to governed memory. Never raises: any failure,
    including the memory path being down, yields ``UNAVAILABLE``.

    A known-down memory (the X1 function map marks it down/degraded, or the
    substrate integration is off) skips without a single POST: ``wrote``
    is False. A failure discovered only mid-flight (socket dead, lost
    reply) is UNKNOWN — the POST may have landed — so ``wrote`` is True
    and the same idempotency key replays safely.

    Dedup runs first via ``memory_search`` on the subject: an entry with
    the same normalized subject is a duplicate (``CITED``, no write).
    A candidate naming ``supersedes`` is a contradiction signal: a
    supersession-proposal entry is written and the old lesson is left
    untouched (``SUPERSESSION_CANDIDATE`` on admit). Otherwise the
    candidate is written and the governance outcome mapped to
    ``ADMITTED`` / ``QUARANTINED`` / ``PROPOSAL`` / ``CONFLICT`` /
    ``UNAVAILABLE``. ``None`` (an empty outcome) offers nothing:
    ``EMPTY`` with no search and no write.
    """
    if candidate is None:
        return OfferResult(state=EMPTY, subject="", reason="empty outcome: nothing to offer")
    skip = _known_down_skip()
    if skip is not None:
        return OfferResult(state=UNAVAILABLE, subject=candidate.subject, wrote=False, reason=skip)
    find = search or _memory.memory_query
    send = write or _memory.memory_write
    try:
        if candidate.supersedes:
            # Contradiction: file a supersession-proposal entry. The old
            # lesson is left untouched (this only POSTs a new entry);
            # governance reviews the proposal.
            text, _ = _summarize(f"supersedes {candidate.supersedes}: {candidate.text}")
            outcome = send(candidate.kind, candidate.scope, text, **_write_kwargs(candidate))
            if outcome.ok:
                return OfferResult(
                    state=SUPERSESSION_CANDIDATE,
                    subject=candidate.subject,
                    entry_id=outcome.entry_id,
                    supersedes=candidate.supersedes,
                    wrote=True,
                    reason=outcome.reason,
                    idempotency_key=outcome.idempotency_key,
                )
            return OfferResult(
                state=_map_outcome(outcome),
                subject=candidate.subject,
                entry_id=outcome.entry_id,
                supersedes=candidate.supersedes,
                wrote=True,
                reason=outcome.reason,
                idempotency_key=outcome.idempotency_key,
            )
        entries = find(candidate.subject, limit=100) or []
        same = [e for e in entries if isinstance(e, dict) and _norm_subject(e.get("subject")) == candidate.subject]
        if same:
            first = same[0].get("id")
            return OfferResult(
                state=CITED,
                subject=candidate.subject,
                entry_id=first if isinstance(first, str) else None,
                wrote=False,
                reason="duplicate subject: cited existing entry, no write",
            )
        outcome = send(candidate.kind, candidate.scope, candidate.text, **_write_kwargs(candidate))
        state = _map_outcome(outcome)
        return OfferResult(
            state=state,
            subject=candidate.subject,
            entry_id=outcome.entry_id,
            wrote=True,
            reason=outcome.reason,
            idempotency_key=outcome.idempotency_key,
        )
    except Exception as exc:  # fail-open: memory trouble never fails unit close
        # Mid-flight failure: the POST may have landed (result UNKNOWN), so
        # report wrote=True — unavailable is not proof nothing was written
        # (WriteOutcome docs); the same idempotency key replays safely.
        return OfferResult(
            state=UNAVAILABLE, subject=candidate.subject, wrote=True, reason=f"offer failed open (unknown, may have written): {exc}"
        )
