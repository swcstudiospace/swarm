"""X3 template scorecard counters: cited-vs-uncited first-pass and rework rates.

Pure computation over plan records (the ``.swarm/plans/*.json`` shape:
``correlation_id``, ``tasks`` with ``task_id``/``capability``/``depends_on``/
``dag_depth``) plus per-task outcome rows. The outcome rows come from
read-only Task Store reads (task row ``rework_loops``, transition history,
latest gate verdicts) via :func:`collect_outcome`; every function here takes
plain mappings, so the counters stay hand-verifiable on fixtures. X5
publishes; this unit only computes.

Store law: shapes + outcome counters only. Briefing text is never read.
A plan with no outcome info for any of its tasks is ``unknown``, never
invented. First-pass means a gate-verdict pass with no rework loop:
any ``CHANGES_REQUESTED`` transition (or ``rework_loops > 0``) makes the
task reworked even when the latest verdict passes.

A plan is *cited* when it carries a template citation — the canonical
``plan["template"] = {"source_graph": <correlation_id>, "shape": ...}``
written by ``scripts/orch_plan.py`` when an adopted template shapes
waves/archetype order (``template_source`` top-level is accepted too).
Uncited plans are the control group.
"""

from __future__ import annotations

from typing import Any, Mapping
from .continuum import kernel

CITED = "cited"
UNCITED = "uncited"
GROUPS: tuple[str, ...] = (CITED, UNCITED)

FIRST_PASS = "first_pass"
REWORKED = "reworked"
FAILED = "failed"
UNKNOWN = "unknown"

#: Verdict values that count as a gate pass. Anything else recorded
#: (``fail``, ``blocked``, ...) counts as a gate fail.
PASS_VERDICTS = frozenset({"pass", "waive"})

#: Transition target that marks one rework loop (TaskState.CHANGES_REQUESTED).
REWORK_TRANSITION = "CHANGES_REQUESTED"


def is_cited(plan: Mapping[str, Any]) -> bool:
    """True when ``plan`` cites the prior graph it was shaped from."""
    template = plan.get("template")
    if isinstance(template, Mapping):
        source = template.get("source_graph")
        if isinstance(source, str) and source.strip():
            return True
    source = plan.get("template_source")
    return isinstance(source, str) and bool(source.strip())


def group_of(plan: Mapping[str, Any]) -> str:
    """The scorecard group of ``plan``: ``cited`` or ``uncited``."""
    return CITED if is_cited(plan) else UNCITED


def task_reworked(outcome: Mapping[str, Any]) -> bool:
    """True when the task went through at least one rework loop."""
    loops = outcome.get("rework_loops", 0) or 0
    transitions = outcome.get("rework_transitions", 0) or 0
    try:
        return int(loops) > 0 or int(transitions) > 0
    except (TypeError, ValueError):
        return True


def task_verdict(outcome: Mapping[str, Any]) -> str | None:
    """Overall gate verdict of one task outcome: ``pass``, ``fail`` or None.

    ``None`` means unknown — no verdict rows recorded yet. Any recorded
    non-pass verdict fails the task, even beside passes.
    """
    verdicts = outcome.get("verdicts") or []
    values = [v.get("verdict") for v in verdicts if isinstance(v, Mapping) and isinstance(v.get("verdict"), str)]
    if not values:
        return None
    if any(v not in PASS_VERDICTS for v in values):
        return "fail"
    return "pass"


def task_first_pass(outcome: Mapping[str, Any]) -> bool | None:
    """First-pass result of one task: True/False, or None when unknown.

    A reworked task is never first-pass, even when its latest verdict
    passes. A task with no verdict rows is unknown, not a pass.
    """
    if task_reworked(outcome):
        return False
    verdict = task_verdict(outcome)
    if verdict is None:
        return None
    return verdict == "pass"


def plan_task_ids(plan: Mapping[str, Any]) -> list[str]:
    """Task ids listed on a plan record, in record order."""
    return [
        tid
        for t in plan.get("tasks") or []
        if isinstance(t, Mapping) and isinstance(tid := t.get("task_id"), str) and tid
    ]


def plan_status(plan: Mapping[str, Any], outcomes_by_task: Mapping[str, Mapping[str, Any]]) -> str:
    """One of ``first_pass`` / ``reworked`` / ``failed`` / ``unknown``.

    ``reworked`` wins over ``failed``: any rework loop in any known task
    marks the plan reworked. ``unknown`` means no outcome info for any of
    the plan's tasks (still planned, or the store no longer holds them).
    """
    known = [outcomes_by_task[tid] for tid in plan_task_ids(plan) if tid in outcomes_by_task]
    if not known:
        return UNKNOWN
    if any(task_reworked(o) for o in known):
        return REWORKED
    verdicts = [task_verdict(o) for o in known]
    if all(v is None for v in verdicts):
        return UNKNOWN
    if any(v == "fail" for v in verdicts):
        return FAILED
    return FIRST_PASS


def _blank_group() -> dict[str, Any]:
    return {
        "plans": 0,
        "with_outcomes": 0,
        "first_pass": 0,
        "reworked": 0,
        "failed": 0,
        "unknown": 0,
        "first_pass_rate": None,
        "rework_rate": None,
    }


def summarize(
    plans: list[Mapping[str, Any]],
    outcomes_by_task: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Counters per group plus totals. Rates divide by plans *with outcomes*.

    A group with no outcomes gets ``None`` rates (no denominator), never 0.
    """
    groups: dict[str, dict[str, Any]] = {g: _blank_group() for g in GROUPS}

    def count_plan(plan: Mapping[str, Any]) -> None:
        stats = groups[group_of(plan)]
        stats["plans"] += 1
        status = plan_status(plan, outcomes_by_task)
        stats[status] += 1
        if status != UNKNOWN:
            stats["with_outcomes"] += 1

    kernel.each(count_plan, plans)

    def set_rates(stats: dict[str, Any]) -> None:
        denominator = stats["with_outcomes"]
        if denominator:
            stats["first_pass_rate"] = stats["first_pass"] / denominator
            stats["rework_rate"] = stats["reworked"] / denominator

    kernel.each(set_rates, groups.values())
    total = len(plans)
    with_outcomes = sum(s["with_outcomes"] for s in groups.values())
    first_pass = sum(s["first_pass"] for s in groups.values())
    reworked = sum(s["reworked"] for s in groups.values())
    return {
        "groups": groups,
        "plans": total,
        "with_outcomes": with_outcomes,
        "first_pass": first_pass,
        "reworked": reworked,
        "first_pass_rate": (first_pass / with_outcomes) if with_outcomes else None,
        "rework_rate": (reworked / with_outcomes) if with_outcomes else None,
    }


def collect_outcome(store: Any, task_id: str) -> dict[str, Any] | None:
    """Read-only Task Store reads for one task; None when the store holds nothing.

    Reads only: ``store.get`` (``rework_loops``), ``store.history``
    (``CHANGES_REQUESTED`` transition count) and ``store.latest_verdicts``
    (latest verdict per gate). A missing task, or any read failure,
    yields None — the plan stays ``unknown``, never invented.
    """
    try:
        row = store.get(task_id)
        history = store.history(task_id)
        latest = store.latest_verdicts(task_id)
    except Exception:
        return None
    try:
        loops = int((row or {}).get("rework_loops", 0) or 0)
    except (TypeError, ValueError):
        loops = 0
    rework_transitions = sum(1 for t in history or [] if isinstance(t, Mapping) and t.get("to_state") == REWORK_TRANSITION)
    verdicts = [
        {"gate": gate, "verdict": verdict_row["verdict"]}
        for gate, verdict_row in (latest.items() if isinstance(latest, Mapping) else ())
        if isinstance(verdict_row, Mapping) and isinstance(verdict_row.get("verdict"), str)
    ]
    return {
        "task_id": task_id,
        "rework_loops": loops,
        "rework_transitions": rework_transitions,
        "verdicts": verdicts,
    }


def collect_plan_outcomes(store: Any, plan: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Read-only outcome rows for every task of ``plan`` the store still holds."""
    return {
        task_id: outcome
        for task_id in plan_task_ids(plan)
        if (outcome := collect_outcome(store, task_id)) is not None
    }


def summarize_store(store: Any, plans: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Convenience: collect read-only outcomes for ``plans``, then :func:`summarize`."""
    outcomes = {
        task_id: outcome
        for plan in plans
        for task_id, outcome in collect_plan_outcomes(store, plan).items()
    }
    return summarize(plans, outcomes)
