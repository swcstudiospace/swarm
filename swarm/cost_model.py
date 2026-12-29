"""X5 cost model: per-archetype duration distributions, wave ordering, drift, scorecard.

Pure computation over caller-supplied histories (local Task Store rows,
runlog activity, fixtures). No I/O, no Task Store import, stdlib only
(besides the sibling :mod:`swarm.template_stats` counter conventions this
unit extends). History lives outside: callers turn ``created_at`` /
``updated_at`` and transition ``ts`` rows into durations (see
:func:`task_duration`) and pass them in; when the index history surface
lands, only the caller changes.

Policy knobs (stated defaults in :data:`DEFAULT_POLICY`):

- ``critical_p95`` (True): critical-path tasks are costed at p95,
  everything else at p50.
- ``band`` (0.5): relative-divergence threshold for :func:`detect_drift`.
- ``half_life_s`` (7 days): exponential recency decay for
  :func:`distributions`; a single old outlier never flips policy without
  recency weight.
- ``thin_n`` (5): sample counts below this are usable but marked.
- ``default_seconds`` (300.0): declared fallback, mirroring
  ``swarm.fabric.DEFAULT_ESTIMATE_S``; zero-history archetypes take it,
  never zero or infinity.

Thin-data rules: ``n == 0`` -> mark ``"default"``; ``0 < n < thin_n`` ->
mark ``"thin-data"`` (estimates still computed); otherwise ``"ok"``.
:func:`order_wave_detail` additionally marks per-task fallbacks
(``"point-estimate"`` when a task carries its own estimate,
``"default"`` otherwise).

Scorecard fields: per-wave ``predicted_s`` / ``actual_s`` / ``delta_s`` /
``ratio``; per-archetype and cited-vs-uncited task counters
(``tasks``, ``with_outcomes``, ``first_pass``, ``reworked``, ``failed``,
``unknown``) with ``first_pass_rate`` / ``rework_rate`` (``None`` with no
denominator, mirroring :mod:`swarm.template_stats`); plan-level totals.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from functools import reduce
from itertools import accumulate
from operator import add
from typing import Any

from swarm import template_stats as _template_stats
from swarm.continuum import kernel

__all__ = [
    "DEFAULT_SECONDS",
    "DEFAULT_HALF_LIFE_S",
    "THIN_N",
    "DEFAULT_BAND",
    "THIN_DATA",
    "DEFAULT_MARK",
    "OK_MARK",
    "POINT_MARK",
    "DEFAULT_POLICY",
    "archetype_of",
    "task_duration",
    "distributions",
    "order_wave",
    "order_wave_detail",
    "detect_drift",
    "scorecard",
]

#: Declared fallback duration in seconds. Mirrors
#: ``swarm.fabric.DEFAULT_ESTIMATE_S`` (the W1 point-estimate path).
DEFAULT_SECONDS = 300.0

#: Exponential recency half-life for distribution weights (7 days).
DEFAULT_HALF_LIFE_S = 7.0 * 24 * 3600

#: Sample counts below this are usable but marked thin.
THIN_N = 5

#: Default relative-divergence band for drift detection.
DEFAULT_BAND = 0.5

#: Mark for usable-but-small samples (``0 < n < thin_n``).
THIN_DATA = "thin-data"

#: Mark for zero-history archetypes (declared default taken).
DEFAULT_MARK = "default"

#: Mark for healthy samples (``n >= thin_n``).
OK_MARK = "ok"

#: Per-task mark when the wave order falls back to the task's own point
#: estimate (the W1 path) because its archetype has no distribution.
POINT_MARK = "point-estimate"

#: Stated default policy. ``critical_p95`` costs critical-path tasks at
#: p95 and everything else at p50; ``band`` is the drift threshold.
DEFAULT_POLICY: dict[str, Any] = {
    "critical_p95": True,
    "band": DEFAULT_BAND,
    "half_life_s": DEFAULT_HALF_LIFE_S,
    "thin_n": THIN_N,
    "default_seconds": DEFAULT_SECONDS,
}

_STATUSES = ("first_pass", "reworked", "failed", "unknown")


def archetype_of(task_or_capability: Any) -> str:
    """Archetype key: the capability head (``code.backend`` -> ``code``).

    Mappings may carry an explicit ``archetype`` (preferred) or a
    ``capability``; bare strings are capabilities. Unusable input maps to
    ``"unknown"``, never ``""``.
    """
    if isinstance(task_or_capability, Mapping):
        explicit = task_or_capability.get("archetype")
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()
        return archetype_of(task_or_capability.get("capability"))
    if isinstance(task_or_capability, str) and task_or_capability.strip():
        return task_or_capability.strip().split(".")[0].strip() or "unknown"
    return "unknown"


def task_duration(row: Mapping[str, Any]) -> float | None:
    """Duration in seconds of a Task Store-shaped row, or None when unknown.

    Read-only duration source: ``updated_at - created_at``. A backwards
    clock clamps to ``0.0``; missing or non-numeric stamps yield None
    (never invented). Bools are never timestamps.
    """
    if not isinstance(row, Mapping):
        return None
    created = row.get("created_at")
    updated = row.get("updated_at")
    if (
        isinstance(created, bool)
        or isinstance(updated, bool)
        or not isinstance(created, (int, float))
        or not isinstance(updated, (int, float))
        or not math.isfinite(created)
        or not math.isfinite(updated)
    ):
        return None
    return max(0.0, float(updated) - float(created))


def _sample_parts(item: Any) -> tuple[float | None, float | None, float | None]:
    """``(seconds, ts, age_s)`` of one history sample; ``(None, None, None)`` when invalid."""
    if isinstance(item, bool):
        return (None, None, None)
    if isinstance(item, (int, float)):
        if not math.isfinite(item) or item < 0:
            return (None, None, None)
        return (float(item), None, None)
    if isinstance(item, Mapping):
        seconds: Any = next(
            (item.get(key) for key in ("seconds", "duration", "elapsed_s") if item.get(key) is not None), None
        )
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            return (None, None, None)
        if not math.isfinite(seconds) or seconds < 0:
            return (None, None, None)
        ts = item.get("ts", item.get("ended_at", item.get("updated_at")))
        if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
            ts = None
        age = item.get("age_s", item.get("age"))
        if isinstance(age, bool) or not isinstance(age, (int, float)) or not math.isfinite(age):
            age = None
        return (
            float(seconds),
            float(ts) if ts is not None else None,
            max(0.0, float(age)) if age is not None else None,
        )
    return (None, None, None)


def _weights(samples: list[tuple[float, float | None, float | None]], half_life_s: float) -> list[float]:
    """Exponential recency weights; equal weights without timestamps or decay."""
    if not half_life_s or half_life_s <= 0 or not math.isfinite(half_life_s):
        return [1.0] * len(samples)
    stamps = [ts for _, ts, _ in samples if ts is not None]
    now = max(stamps) if stamps else 0.0
    ages = (
        age if age is not None else max(0.0, now - ts) if ts is not None else 0.0
        for _, ts, age in samples
    )
    return [0.5 ** (age / half_life_s) for age in ages]


def _weighted_quantile(points: list[tuple[float, float]], q: float) -> float | None:
    """First value whose cumulative weight reaches ``q`` of the total (sorted)."""
    total = sum(w for _, w in points)
    if not points or total <= 0:
        return None
    target = q * total
    ordered = sorted(points)
    reached = zip(ordered, accumulate(weight for _, weight in ordered))
    return next((seconds for (seconds, _), cumulative in reached if cumulative >= target), ordered[-1][0])


def distributions(
    histories: Mapping[str, Any],
    *,
    half_life_s: float = DEFAULT_HALF_LIFE_S,
    thin_n: int = THIN_N,
    default_seconds: float = DEFAULT_SECONDS,
) -> dict[str, dict[str, Any]]:
    """Per-archetype ``{p50, p95, n, effective_n, mark}`` duration distributions.

    ``histories`` maps archetype -> samples; each sample is seconds (a
    number) or a mapping with ``seconds``/``duration``/``elapsed_s`` plus
    an optional ``ts``/``ended_at`` (or a direct ``age_s``) for recency
    decay. Weights decay as ``0.5 ** (age / half_life_s)`` with ``now``
    taken as the newest stamp (pure: no clock read); samples without
    stamps weigh equally. Zero-history archetypes (missing, None or
    empty) take ``default_seconds`` for both p50 and p95 with mark
    ``"default"``; ``n < thin_n`` keeps the computed quantiles with mark
    ``"thin-data"``. Estimates are always finite and positive.
    """
    if not isinstance(histories, Mapping):
        raise ValueError("histories must be a mapping of archetype to samples")
    if (
        isinstance(default_seconds, bool)
        or not isinstance(default_seconds, (int, float))
        or not math.isfinite(default_seconds)
        or default_seconds <= 0
    ):
        raise ValueError("default_seconds must be a finite positive number")
    if isinstance(thin_n, bool) or not isinstance(thin_n, int) or thin_n < 0:
        raise ValueError("thin_n must be a non-negative int")

    def distribution(archetype: str, samples: Any) -> dict[str, Any]:
        if not isinstance(archetype, str) or not archetype:
            raise ValueError("archetype keys must be non-empty strings")
        if samples is None:
            items: list[Any] = []
        elif isinstance(samples, (list, tuple)):
            items = list(samples)
        else:
            raise ValueError(f"histories[{archetype!r}] must be a list of samples or None")
        parsed = [_sample_parts(item) for item in items]
        valid = [(seconds, ts, age) for seconds, ts, age in parsed if seconds is not None]
        n = len(valid)
        if n == 0:
            return {
                "p50": float(default_seconds),
                "p95": float(default_seconds),
                "n": 0,
                "effective_n": 0.0,
                "mark": DEFAULT_MARK,
            }
        weights = _weights(valid, half_life_s)
        points = [(seconds, weight) for (seconds, _, _), weight in zip(valid, weights)]
        p50 = _weighted_quantile(points, 0.5)
        p95 = _weighted_quantile(points, 0.95)
        assert p50 is not None and p95 is not None  # n > 0 with positive weights
        return {
            "p50": p50,
            "p95": p95,
            "n": n,
            "effective_n": sum(weights),
            "mark": THIN_DATA if n < thin_n else OK_MARK,
        }

    return {archetype: distribution(archetype, samples) for archetype, samples in histories.items()}


def _policy_of(policy: Mapping[str, Any] | None) -> dict[str, Any]:
    """Policy merged over :data:`DEFAULT_POLICY` (``critical_p95``, ``default_seconds``)."""
    merged = {"critical_p95": True, "default_seconds": DEFAULT_SECONDS}
    if policy is None:
        return merged
    if not isinstance(policy, Mapping):
        raise ValueError("policy must be a mapping or None")
    if "critical_p95" in policy:
        merged["critical_p95"] = bool(policy["critical_p95"])
    if "default_seconds" in policy:
        default_seconds = policy["default_seconds"]
        if (
            isinstance(default_seconds, bool)
            or not isinstance(default_seconds, (int, float))
            or not math.isfinite(default_seconds)
            or default_seconds <= 0
        ):
            raise ValueError("policy default_seconds must be a finite positive number")
        merged["default_seconds"] = float(default_seconds)
    return merged


def _point_estimate(task: Mapping[str, Any]) -> float | None:
    """A task's own point estimate in seconds (the W1 path), or None."""
    candidate: Any = task.get("seconds", task.get("estimate"))
    entry = task.get("cost_estimate")
    if isinstance(entry, Mapping) and entry.get("seconds") is not None:
        candidate = entry.get("seconds")
    elif not isinstance(entry, Mapping) and entry is not None:
        candidate = entry
    if isinstance(candidate, bool) or not isinstance(candidate, (int, float)):
        return None
    if not math.isfinite(candidate) or candidate < 0:
        return None
    return float(candidate)


def _cost_of(
    task: Mapping[str, Any],
    dists: Mapping[str, Any],
    policy: Mapping[str, Any],
) -> tuple[float, str]:
    """``(cost_seconds, mark)`` of one task under ``policy``."""
    archetype = archetype_of(task)
    entry = dists.get(archetype) if isinstance(dists, Mapping) else None
    p50: Any = entry.get("p50") if isinstance(entry, Mapping) else None
    p95: Any = entry.get("p95") if isinstance(entry, Mapping) else None
    usable = (
        isinstance(p50, (int, float))
        and isinstance(p95, (int, float))
        and not isinstance(p50, bool)
        and not isinstance(p95, bool)
        and math.isfinite(p50)
        and math.isfinite(p95)
        and p50 >= 0
        and p95 >= 0
    )
    if usable:
        critical = bool(task.get("critical", False))
        cost = float(p95) if (policy["critical_p95"] and critical) else float(p50)
        mark = entry.get("mark", OK_MARK) if isinstance(entry, Mapping) else OK_MARK
        return (cost, mark if mark in (OK_MARK, THIN_DATA, DEFAULT_MARK) else OK_MARK)
    point = _point_estimate(task)
    if point is not None:
        return (point, POINT_MARK)
    return (float(policy["default_seconds"]), DEFAULT_MARK)


def order_wave_detail(
    tasks: Any,
    dists: Mapping[str, Any] | None,
    policy: Mapping[str, Any] | None = None,
) -> tuple[list[str], float, dict[str, str]]:
    """``(ordered_ids, predicted_makespan_s, marks_by_id)`` for one wave.

    Tasks are mappings with ``task_id`` (``id``/``node_id`` accepted), an
    archetype (``archetype``, else the ``capability`` head) and an
    optional ``critical`` flag; bare strings are ids with no archetype.
    Cost is p95 for critical-path tasks and p50 elsewhere (``policy``
    ``critical_p95``, default True); archetypes without a distribution
    fall back to the task's point estimate (marked ``"point-estimate"``)
    or the declared default (marked ``"default"``). The wave runs in
    parallel, so the predicted makespan is the max cost and the order is
    longest-first (stable: ties keep input order). Empty waves predict
    ``0.0``.
    """
    merged = _policy_of(policy)
    dists = dists if isinstance(dists, Mapping) else {}
    if tasks is None:
        items: list[Any] = []
    elif isinstance(tasks, (list, tuple)):
        items = list(tasks)
    else:
        raise ValueError("tasks must be a list of task mappings or None")

    def cost_row(index: int, task: Any) -> tuple[int, str, float, str]:
        if isinstance(task, str):
            task = {"task_id": task}
        if not isinstance(task, Mapping):
            raise ValueError("tasks must be mappings or task-id strings")
        task_id = task.get("task_id", task.get("id", task.get("node_id")))
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("every task needs a non-empty task_id")
        cost, mark = _cost_of(task, dists, merged)
        return (index, task_id, cost, mark)

    indexed = [cost_row(index, task) for index, task in enumerate(items)]
    ordered = sorted(indexed, key=lambda row: -row[2])
    ordered_ids = [task_id for _, task_id, _, _ in ordered]
    predicted = max((cost for _, _, cost, _ in ordered), default=0.0)
    marks = {task_id: mark for _, task_id, _, mark in ordered}
    return (ordered_ids, float(predicted), marks)


def order_wave(
    tasks: Any,
    dists: Mapping[str, Any] | None,
    policy: Mapping[str, Any] | None = None,
) -> tuple[list[str], float]:
    """``(ordered_ids, predicted_makespan_s)``; see :func:`order_wave_detail`."""
    ordered_ids, predicted, _ = order_wave_detail(tasks, dists, policy)
    return (ordered_ids, predicted)


def _p50_of(value: Any) -> float | None:
    """Unweighted p50 of raw durations, a stats mapping's p50, or a bare number."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) and value >= 0 else None
    if isinstance(value, Mapping):
        p50 = value.get("p50", value.get("median"))
        if isinstance(p50, bool) or not isinstance(p50, (int, float)):
            return None
        return float(p50) if math.isfinite(p50) and p50 >= 0 else None
    if isinstance(value, (list, tuple)):
        points = [(seconds, 1.0) for seconds, _, _ in (_sample_parts(item) for item in value) if seconds is not None]
        return _weighted_quantile(points, 0.5)
    return None


def detect_drift(
    recent: Mapping[str, Any],
    history: Mapping[str, Any],
    band: float = DEFAULT_BAND,
) -> dict[str, dict[str, Any]]:
    """Flag archetypes whose recent p50 diverges from history beyond ``band``.

    ``recent``/``history`` map archetype -> raw durations, a stats
    mapping with ``p50``, or a bare number. ``band`` is the allowed
    relative divergence (``abs(recent - history) / history``); a
    degenerate (non-positive) history flags on any movement. Flagged
    archetypes carry cause hypotheses, including the X1 sick-store
    cross-check flag (``sick_store_check`` True). Archetypes missing on
    either side report ``status`` ``"unknown"`` and never flag.
    """
    if not isinstance(recent, Mapping) or not isinstance(history, Mapping):
        raise ValueError("recent and history must be mappings of archetype to durations")
    if isinstance(band, bool) or not isinstance(band, (int, float)) or not math.isfinite(band) or band < 0:
        raise ValueError("band must be a finite non-negative number")

    def assess(archetype: str) -> dict[str, Any]:
        if not isinstance(archetype, str) or not archetype:
            raise ValueError("archetype keys must be non-empty strings")
        history_p50 = _p50_of(history.get(archetype)) if archetype in history else None
        recent_p50 = _p50_of(recent.get(archetype)) if archetype in recent else None
        if history_p50 is None or recent_p50 is None:
            return {
                "history_p50": history_p50,
                "recent_p50": recent_p50,
                "relative_change": None,
                "band": float(band),
                "flagged": False,
                "status": "unknown",
                "causes": [],
                "sick_store_check": False,
            }
        if history_p50 > 0:
            change = (recent_p50 - history_p50) / history_p50
            relative_change = change
            flagged = abs(change) > band
        else:
            relative_change = None
            flagged = recent_p50 != history_p50
        return {
            "history_p50": history_p50,
            "recent_p50": recent_p50,
            "relative_change": relative_change,
            "band": float(band),
            "flagged": flagged,
            "status": "drift" if flagged else "ok",
            "causes": (
                [
                    "duration shift beyond band — new tooling or bigger repos?",
                    "sick store — cross-check via the X1 map",
                ]
                if flagged
                else []
            ),
            "sick_store_check": flagged,
        }

    return {
        archetype: assess(archetype)
        for archetype in list(history.keys()) + [k for k in recent.keys() if k not in history]
    }


def _blank_counts() -> dict[str, Any]:
    return {
        "tasks": 0,
        "with_outcomes": 0,
        "first_pass": 0,
        "reworked": 0,
        "failed": 0,
        "unknown": 0,
        "first_pass_rate": None,
        "rework_rate": None,
    }


def _classify_outcome(outcome: Mapping[str, Any]) -> str:
    """One of ``first_pass`` / ``reworked`` / ``failed`` / ``unknown``.

    Accepts X3 outcome rows (``rework_loops`` / ``rework_transitions`` /
    ``verdicts``, via :mod:`swarm.template_stats`), direct keys
    (``first_pass`` / ``reworked`` / ``failed``), or an explicit
    ``status``. Rework wins over failure, as in :func:`plan_status`.
    """
    status = outcome.get("status")
    if isinstance(status, str) and status in _STATUSES:
        return status
    if any(key in outcome for key in ("rework_loops", "rework_transitions", "verdicts")):
        if _template_stats.task_reworked(outcome):
            return "reworked"
        verdict = _template_stats.task_verdict(outcome)
        if verdict == "pass":
            return "first_pass"
        if verdict == "fail":
            return "failed"
        return "unknown"
    if outcome.get("reworked") is True:
        return "reworked"
    if outcome.get("failed") is True:
        return "failed"
    first_pass = outcome.get("first_pass")
    if first_pass is True:
        return "first_pass"
    if first_pass is False:
        return "failed"
    return "unknown"


def _outcome_cited(outcome: Mapping[str, Any]) -> bool:
    """Cited group of one outcome: explicit ``cited`` or its plan record."""
    cited = outcome.get("cited")
    if cited is not None:
        return bool(cited)
    plan = outcome.get("plan")
    if isinstance(plan, Mapping):
        return _template_stats.group_of(plan) == _template_stats.CITED
    return False


def _finish_rates(counts: dict[str, Any]) -> None:
    denominator = counts["with_outcomes"]
    if denominator:
        counts["first_pass_rate"] = counts["first_pass"] / denominator
        counts["rework_rate"] = counts["reworked"] / denominator


def _coerce_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return float(value)


def scorecard(
    waves: Any = (),
    outcomes: Any = (),
) -> dict[str, Any]:
    """Milestone scorecard: predicted-vs-actual makespan per wave, gate rates per archetype.

    ``waves`` are mappings with ``wave_id`` plus ``predicted_s`` /
    ``actual_s`` (``predicted`` / ``actual`` accepted); missing values
    stay None and are excluded from totals. ``outcomes`` are mappings
    with an archetype (``archetype``, else the ``capability`` head, else
    ``"unknown"``), a cited flag (``cited``, else the ``plan`` record via
    :mod:`swarm.template_stats`), and either X3 outcome rows or direct
    ``first_pass`` / ``reworked`` / ``failed`` keys. Returns ``waves``
    (per-wave ``predicted_s``, ``actual_s``, ``delta_s``,
    ``ratio``), ``by_archetype`` and ``groups`` (``cited`` /
    ``uncited``) counters with ``first_pass_rate`` / ``rework_rate``
    (None with no denominator), and ``totals``. Hand-reproducible: pure
    arithmetic over the inputs.
    """
    if not isinstance(waves, (list, tuple)):
        raise ValueError("waves must be a list of wave mappings")
    if not isinstance(outcomes, (list, tuple)):
        raise ValueError("outcomes must be a list of outcome mappings")
    wave_rows = list(waves)
    outcome_rows = list(outcomes)

    def wave_row(index: int, wave: Any) -> dict[str, Any]:
        if not isinstance(wave, Mapping):
            raise ValueError("waves must be mappings")
        wave_id = wave.get("wave_id", wave.get("id", f"wave-{index}"))
        predicted = _coerce_seconds(wave.get("predicted_s", wave.get("predicted")))
        actual = _coerce_seconds(wave.get("actual_s", wave.get("actual")))
        return {
            "wave_id": wave_id,
            "predicted_s": predicted,
            "actual_s": actual,
            "delta_s": (actual - predicted) if (predicted is not None and actual is not None) else None,
            "ratio": (actual / predicted) if (predicted is not None and actual is not None and predicted > 0) else None,
        }

    wave_out = [wave_row(index, wave) for index, wave in enumerate(wave_rows)]
    # Plain left-to-right addition: sum() compensates float error and would shift the totals.
    predicted_total = reduce(add, (w["predicted_s"] for w in wave_out if w["predicted_s"] is not None), 0.0)
    actual_total = reduce(add, (w["actual_s"] for w in wave_out if w["actual_s"] is not None), 0.0)
    by_archetype: dict[str, dict[str, Any]] = {}
    groups: dict[str, dict[str, Any]] = {_template_stats.CITED: _blank_counts(), _template_stats.UNCITED: _blank_counts()}
    totals = _blank_counts()

    def count_outcome(outcome: Any) -> None:
        if not isinstance(outcome, Mapping):
            raise ValueError("outcomes must be mappings")
        archetype = outcome.get("archetype")
        archetype = archetype.strip() if isinstance(archetype, str) and archetype.strip() else archetype_of(outcome.get("capability"))
        if not isinstance(archetype, str) or not archetype:
            archetype = "unknown"
        status = _classify_outcome(outcome)
        group = groups[_template_stats.CITED if _outcome_cited(outcome) else _template_stats.UNCITED]
        counts = by_archetype.setdefault(archetype, _blank_counts())

        def bump(bucket: dict[str, Any]) -> None:
            bucket["tasks"] += 1
            if status != "unknown":
                bucket["with_outcomes"] += 1
            if status in ("first_pass", "reworked", "failed"):
                bucket[status] += 1
            else:
                bucket["unknown"] += 1

        kernel.each(bump, (counts, group, totals))

    kernel.each(count_outcome, outcome_rows)
    kernel.each(_finish_rates, list(by_archetype.values()) + list(groups.values()) + [totals])
    has_predicted = any(w["predicted_s"] is not None for w in wave_out)
    has_actual = any(w["actual_s"] is not None for w in wave_out)
    return {
        "waves": wave_out,
        "makespan": {
            "predicted_s": predicted_total if has_predicted else None,
            "actual_s": actual_total if has_actual else None,
            "delta_s": (actual_total - predicted_total) if (has_predicted and has_actual) else None,
            "ratio": (actual_total / predicted_total) if (has_predicted and has_actual and predicted_total > 0) else None,
        },
        "by_archetype": by_archetype,
        "groups": groups,
        "totals": totals,
    }
