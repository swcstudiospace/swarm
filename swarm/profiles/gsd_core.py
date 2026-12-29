"""SP-1 GSD core profile: PLAN.md steps as guarded work units.

A GSD plan is compiled with :func:`swarm.graph_compiler.compile_plan_md`
(step ids, document-order chain plus stated deps, per-step criteria). Each
step becomes a work unit whose entry/exit guard is the plan's own
verification criteria for that step (``AC:``/acceptance lines and task boxes
from ``parse_step_criteria``; for plans whose headings name no parseable
steps, the step section's own text, recorded as ``guard_basis:
"section-text"``). Plans naming neither are still found: their unit is
recorded ``guarded: False`` rather than silently skipped.

Each unit runs the bounded FSM::

    STEP_PENDING -> STEP_GUARDED -> STEP_RUNNING -> STEP_VERIFYING
      -> STEP_REWORK_QUEUED (loop count in the trace, bounded)
      -> STEP_VERIFIED | STEP_FAILED

The executor and checker are caller-supplied. The executor produces
evidence; the checker judges it against the guard text. A checker FAIL
with budget left queues ``STEP_REWORK_QUEUED`` and retries; exhausting
``max_rework`` lands ``STEP_FAILED`` — the loop always terminates.

Evidence rides the ledger surfaces that exist locally:
:func:`swarm.runlog.emit` (``tee=False``) appends each transition, the
record is read back by index so it carries a real runlog ``seq``, and
citations come from :func:`swarm.ledger_gates.citation_for_record`.
Per-step traces are assembled with
:func:`swarm.loop_trace.trace_for_node`, and verdict citations are routed
through :func:`swarm.gate_evidence.cite_gate_evidence` (X6 shape).

:func:`archetype_stats` queries the corpus surface
(:func:`swarm.cross_project_corpus.fetch_corpus`) and the local archive
(:func:`swarm.graph_library.read_archive`, shapes only). With no corpus
available it aggregates this profile's own ledger durations and returns an
honest ``local-fallback`` record naming the missing surface — never
fabricated corpus numbers.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple

from .. import runlog
from ..errors import ErrorCode, SwarmError
from ..gate_evidence import cite_gate_evidence
from ..graph_compiler import compile_plan_md
from ..ledger_gates import citation_for_record
from ..loop_trace import trace_for_node
from ..continuum import kernel

__all__ = [
    "STATES",
    "compile_plan",
    "run_profile",
    "archetype_stats",
]

#: The exact FSM states this profile emits, in lifecycle order.
STATES: tuple[str, ...] = (
    "STEP_PENDING",
    "STEP_GUARDED",
    "STEP_RUNNING",
    "STEP_VERIFYING",
    "STEP_REWORK_QUEUED",
    "STEP_VERIFIED",
    "STEP_FAILED",
)

SOURCE = "profiles.gsd_core"
_HEADING_RE = re.compile(r"^##\s+(.*\S)\s*$")
_PREFIX_STRIP_RE = re.compile(r"^(?:>\s*)?(?:[-*+]\s*)?(?:\[[ xX]\]\s*)?(?:\d+[.)]\s*)?")
_TASK_BOX_RE = re.compile(r"^(?:[-*+]\s*)?\[[ xX]\]\s*(\S.*)$")
_CRITERION_RE = re.compile(
    r"^(?:AC\s*[:\-]|AC-\d|acceptance\b|criteri(?:on|a)\b|done\s+when\b|definition\s+of\s+done\b)",
    re.IGNORECASE,
)
_PASS = {"PASS", "PASSED", "OK", "APPROVED", "TRUE", "YES", "DONE"}
_FAIL = {"FAIL", "FAILED", "REJECTED", "CHANGES_REQUESTED", "FALSE", "NO", "BLOCKED", "ESCALATED"}


def _slug(heading: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", heading.lower()).strip("-")
    return slug or "step"


def _heading_sections(text: str) -> list[tuple[str, str]]:
    """``(heading, body)`` per ``## `` section, in document order."""
    lines = text.splitlines()
    heads = [(index, match[1]) for index, line in enumerate(lines) if (match := _HEADING_RE.match(line))]
    ends = [index for index, _ in heads[1:]] + [len(lines)]
    return [
        (heading, "".join(line + "\n" for line in lines[start + 1 : end]))
        for (start, heading), end in zip(heads, ends)
    ]


def _criterion_line(raw: str) -> str | None:
    """The criterion a body line states (task box / AC marker), else None."""
    stripped = raw.strip()
    if not stripped:
        return None
    box = _TASK_BOX_RE.match(stripped)
    if box:
        return box.group(1)
    plain = _PREFIX_STRIP_RE.sub("", raw).strip()
    return plain if plain and _CRITERION_RE.match(plain) else None


def _derived_criteria(body: str) -> tuple[str, str]:
    """Guard text for a heading-derived step from its section body.

    Criteria lines (task boxes / AC markers) win; otherwise the section's
    own stated text is the guard. Returns ``(text, guard_basis)``.
    """
    lines = [line for line in map(_criterion_line, body.splitlines()) if line is not None]
    if lines:
        return "\n".join(lines), "criteria-lines"
    text = "\n".join(line.strip() for line in body.splitlines() if line.strip())
    return text, "section-text"


def compile_plan(plan: str | Path) -> dict[str, Any]:
    """Compile PLAN.md text/path to work units with guard criteria.

    Primary path is :func:`swarm.graph_compiler.compile_plan_md`. When the
    plan's headings name no parseable steps it refuses; then step ids are
    derived from ``## `` headings, recorded as ``derived: True`` (the ids
    are slugs of real headings, never invented steps).
    """
    if isinstance(plan, Path) or (isinstance(plan, str) and "\n" not in plan and Path(plan).exists()):
        text = Path(plan).read_text(encoding="utf-8")
    else:
        text = str(plan)
    try:
        record = compile_plan_md(text)
    except SwarmError:
        sections = _heading_sections(text)
        if not sections:
            raise
        seen: dict[str, int] = {}

        def step_id(heading: str) -> str:
            base = _slug(heading)
            seen[base] = seen.get(base, 0) + 1
            return base if seen[base] == 1 else f"{base}-{seen[base]}"

        nodes = [step_id(heading) for heading, _ in sections]
        criteria = {
            sid: {"text": guard, "gates": [], "guard_basis": basis}
            for sid, (guard, basis) in zip(nodes, (_derived_criteria(body) for _, body in sections))
        }
        return {
            "origin": "gsd-heading-derived",
            "derived": True,
            "nodes": nodes,
            "waves": [[sid] for sid in nodes],
            "criteria": criteria,
        }

    def guard_of(sid: Any) -> dict[str, Any]:
        entry = record["criteria"].get(sid, {"text": "", "gates": []})
        text_guard = entry.get("text", "")
        return {
            "text": text_guard,
            "gates": list(entry.get("gates", [])),
            "guard_basis": "criteria-lines" if text_guard else "none",
        }

    criteria_out = {sid: guard_of(sid) for sid in record["nodes"]}
    return {
        "origin": record.get("origin", "gsd"),
        "derived": False,
        "nodes": list(record["nodes"]),
        "waves": record.get("waves", []),
        "digest": record.get("digest"),
        "criteria": criteria_out,
    }


def _normalise_checker(raw: Any) -> tuple[bool, str]:
    """Checker output to ``(passed, verdict)``; unknown never passes."""
    if isinstance(raw, bool):
        return raw, "PASS" if raw else "FAIL"
    if isinstance(raw, str):
        return raw.strip().upper() in _PASS, raw.strip().upper()
    if isinstance(raw, Mapping):
        verdict = str(raw.get("verdict", "")).strip().upper()
        if not verdict:
            return False, "FAIL"
        return verdict in _PASS, verdict
    return False, "FAIL"


def _emit(
    payload: dict[str, Any],
    *,
    correlation_id: str,
    state_dir: Any,
    root: Any,
) -> tuple[dict[str, Any], int, dict[str, Any]]:
    """Append one transition to the runlog; return ``(record, seq, citation)``."""
    record = runlog.emit(
        "gsd.step",
        payload,
        source=SOURCE,
        correlation_id=correlation_id,
        node_id=str(payload.get("step")),
        root=root,
        state_dir=state_dir,
        tee=False,
    )
    events = runlog.read_events(state_dir=state_dir, root=root)
    seq = len(events) - 1
    known = events[seq] if seq >= 0 else record
    return record, seq, citation_for_record(known, seq)


class _Rework(NamedTuple):
    """Where a unit stands between attempts."""

    attempts: int = 0
    loop_count: int = 0


class _Outcome(NamedTuple):
    """How a unit's guard/rework loop ended."""

    final_state: str
    attempts: int
    loop_count: int
    findings: list[Any]


def run_profile(
    plan: str | Path,
    executor: Callable[[Any, int], Any],
    checker: Callable[[Any, Any, int], Any],
    *,
    max_rework: int = 2,
    correlation_id: str = "sp1-gsd-core",
    root: Any = None,
    state_dir: Any = None,
) -> dict[str, Any]:
    """Run every unit of ``plan`` through the guard/rework FSM.

    ``executor(unit, attempt)`` returns step evidence (a mapping, or any
    value coerced to ``{"value": ...}``). ``checker(unit, evidence,
    attempt)`` returns a bool, a verdict string, or a mapping with
    ``{"id", "guard_text", "guard_basis", "gates"}``.
    """
    if isinstance(max_rework, bool) or not isinstance(max_rework, int) or max_rework < 0:
        raise SwarmError(ErrorCode.E_INPUT, f"max_rework must be a non-negative int, got {max_rework!r}")
    if not callable(executor) or not callable(checker):
        raise SwarmError(ErrorCode.E_INPUT, "executor and checker must be callable")

    compiled = compile_plan(plan)

    def unit_of(sid: Any) -> dict[str, Any]:
        crit = compiled["criteria"].get(sid, {})
        guard = crit.get("text", "")
        return {
            "id": sid,
            "guard_text": guard,
            "guard_basis": crit.get("guard_basis", "none"),
            "gates": list(crit.get("gates", [])),
            "guarded": bool(guard),
        }

    units = [unit_of(sid) for sid in compiled["nodes"]]

    proof_events: list[dict[str, Any]] = []

    def run_unit(unit: dict[str, Any]) -> dict[str, Any]:
        sid = unit["id"]
        transitions: list[dict[str, Any]] = []

        def transition(state: str, **extra: Any) -> None:
            started = time.monotonic()
            payload: dict[str, Any] = {"step": sid, "state": state, **extra}
            payload["elapsed_s"] = time.monotonic() - started
            record, seq, citation = _emit(
                payload, correlation_id=correlation_id, state_dir=state_dir, root=root
            )
            transitions.append({
                "state": state,
                "seq": seq,
                "msg_id": record.get("msg_id"),
                "citation": citation,
                "elapsed_s": time.monotonic() - started,
                **extra,
            })
            proof_events.append({"seq": seq, "msg_id": record.get("msg_id")})

        transition("STEP_PENDING", loop_count=0, guard_basis=unit["guard_basis"])
        transition("STEP_GUARDED", loop_count=0, guarded=unit["guarded"], guard_text=unit["guard_text"])

        def run_attempt(rework: _Rework) -> _Rework | kernel.Land[_Outcome]:
            attempts, loop_count = rework.attempts + 1, rework.loop_count
            transition("STEP_RUNNING", loop_count=loop_count, attempt=attempts)
            try:
                evidence = executor(unit, attempts)
            except Exception as exc:  # noqa: BLE001 - an executor crash is a failed attempt
                evidence = {"error": f"{type(exc).__name__}: {exc}"}
            if evidence is None:
                evidence = {}
            elif not isinstance(evidence, Mapping):
                evidence = {"value": evidence}
            evidence = dict(evidence)
            evidence.setdefault("step", sid)
            evidence.setdefault("attempt", attempts)
            transition("STEP_VERIFYING", loop_count=loop_count, attempt=attempts)
            try:
                raw_verdict = checker(unit, evidence, attempts)
            except Exception as exc:  # noqa: BLE001 - a checker crash never passes
                raw_verdict = {"verdict": "FAIL", "findings": [f"checker error: {type(exc).__name__}: {exc}"]}
            passed, verdict = _normalise_checker(raw_verdict)
            findings: list[Any] = []
            if isinstance(raw_verdict, Mapping) and isinstance(raw_verdict.get("findings"), list):
                findings = list(raw_verdict["findings"])
            elif not passed and evidence.get("error"):
                findings = [evidence["error"]]
            if passed:
                next_state = "STEP_VERIFIED"
            elif loop_count >= max_rework:
                next_state = "STEP_FAILED"
            else:
                next_state = "STEP_REWORK_QUEUED"
            transition(next_state, loop_count=loop_count, attempt=attempts, verdict=verdict, findings=findings)
            if passed or loop_count >= max_rework:
                return kernel.Land(_Outcome(next_state, attempts, loop_count, findings))
            return _Rework(attempts, loop_count + 1)

        outcome = kernel.drive(run_attempt, _Rework())

        # Per-step trace (swarm layer, seq-ordered) via the X10 trace shape.
        trace_records = [
            {"state": t["state"], "seq": t["seq"], "loop_count": t.get("loop_count", 0)}
            for t in transitions
        ]
        trace = trace_for_node(correlation_id, sid, swarm=trace_records)
        return {
            "step": sid,
            "guard_text": unit["guard_text"],
            "guard_basis": unit["guard_basis"],
            "guarded": unit["guarded"],
            "gates": unit["gates"],
            "final_state": outcome.final_state,
            "attempts": outcome.attempts,
            "loop_count": outcome.loop_count,
            "states": [t["state"] for t in transitions],
            "seqs": [t["seq"] for t in transitions],
            "citations": [t["citation"] for t in transitions],
            "findings": outcome.findings,
            "trace": trace,
        }

    results = [run_unit(unit) for unit in units]

    # X6 gate-evidence shape over the whole run's proof bundle (one verdict).
    terminal = all(r["final_state"] == "STEP_VERIFIED" for r in results)
    gate_citation = cite_gate_evidence(
        {"gate": "GSD_CORE", "verdict": "APPROVED" if terminal else "FAILED", "task_id": correlation_id},
        {"source": "ledger", "events": proof_events},
    )
    return {
        "profile": "gsd_core",
        "correlation_id": correlation_id,
        "origin": compiled["origin"],
        "derived": compiled["derived"],
        "graph_id": compiled.get("digest"),
        "steps": results,
        "complete": terminal,
        "gate_evidence": gate_citation,
    }


def archetype_stats(
    *,
    env: Mapping[str, str] | None = None,
    root: Any = None,
    state_dir: Any = None,
) -> dict[str, Any]:
    """Per-archetype duration stats from corpus-or-local-fallback histories.

    Tries :func:`swarm.cross_project_corpus.fetch_corpus` (merged with
    local ledger durations via ``merge_samples``). When the corpus/index
    surface is unavailable, aggregates this profile's own runlog durations
    and returns ``source: "local-fallback"`` naming the missing surface.
    """
    from ..cost_model import distributions
    from ..cross_project_corpus import fetch_corpus, merge_samples
    from ..graph_library import MISSING_SUBSTRATE_SURFACE, read_archive

    local: dict[str, list[float]] = {}
    try:
        events = runlog.read_events(state_dir=state_dir, root=root)
    except Exception:  # noqa: BLE001 - unreadable ledger: no local history
        events = []

    def step_duration(event: dict[str, Any]) -> tuple[str, float] | None:
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            return None
        elapsed = payload.get("elapsed_s")
        step = payload.get("step")
        if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool) and isinstance(step, str) and step:
            return step, float(elapsed)
        return None

    def add_sample(step: str, seconds: float) -> None:
        local.setdefault(step, []).append(seconds)

    step_samples = list(filter(None, map(step_duration, events)))
    kernel.each_star(add_sample, step_samples)
    durations: list[float] = [seconds for _step, seconds in step_samples]

    corpus = fetch_corpus(env)
    unavailable_note = f"store index/corpus unavailable ({MISSING_SUBSTRATE_SURFACE}); local ledger durations used"
    if corpus.get("available"):
        merged, provenance = merge_samples(local, corpus)
        stats = distributions(merged)
        return {
            "source": "corpus",
            "stats": stats,
            "provenance": provenance,
            "local_n": {k: len(v) for k, v in local.items()},
            "fallback_note": unavailable_note,
        }
    stats = distributions(local) if local else {}
    shapes = read_archive(root) if root is not None else []
    return {
        "source": "local-fallback",
        "stats": stats,
        "local_n": {k: len(v) for k, v in local.items()},
        "local_durations_n": len(durations),
        "plan_shapes_n": len(shapes),
        "missing_surface": MISSING_SUBSTRATE_SURFACE,
        "fallback_note": unavailable_note,
    }
