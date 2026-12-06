"""Graph-shaped planning library (phase X3).

Sole owner of prior-graph similarity. Shapes only: archetype multisets,
wave structure, size, and outcome counters. No briefing text, titles, or
lesson contents are ever loaded or stored.

Substrate note: the swarm calls exactly ``graph_bind`` / ``frontier`` /
``health``, ``memory_search``, ``POST /memory`` and ``POST /brief``. There
is NO prior-graph list / history / similarity surface, so this module reads
only the local archive (``.swarm/plans/*.json``). The missing surface is
named by :data:`MISSING_SUBSTRATE_SURFACE` and cited by every none-found
result instead of being invented.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

# The Substrate surface X3 needs but that does not exist (verified gap, PLAN
# Discuss). Named here so empty-archive / no-candidate results can cite the
# real dependency instead of failing silently.
MISSING_SUBSTRATE_SURFACE = (
    "substrate prior-graph list/history/similarity surface "
    "(swarm calls only graph_bind/frontier/health, memory_search, "
    "POST /memory, POST /brief)"
)

# Size bands over task count. Boundaries are arbitrary but fixed so that
# band membership is deterministic and shapes-only (no text involved).
SIZE_BANDS: dict[str, tuple[int, int]] = {
    "xs": (1, 3),
    "s": (4, 6),
    "m": (7, 12),
    "l": (13, 24),
    "xl": (25, 10**9),
}


def band_of(size: int) -> str:
    """Size band label for a task count."""
    for band, (lo, hi) in SIZE_BANDS.items():
        if lo <= size <= hi:
            return band
    return "xs" if size < 1 else "xl"


def _band_range(size_band: str | tuple[int, int] | int) -> tuple[int, int]:
    if isinstance(size_band, int):
        return (size_band, size_band)
    if isinstance(size_band, tuple):
        lo, hi = size_band
        return (int(lo), int(hi))
    try:
        return SIZE_BANDS[size_band]
    except KeyError:
        raise ValueError(f"unknown size band: {size_band!r}") from None


def archetype_of(task: Mapping[str, Any]) -> str:
    """Structural archetype of one plan task: capability head, else agent id."""
    capability = task.get("capability")
    if isinstance(capability, str) and capability.strip():
        return capability.split(".")[0].strip() or "unknown"
    agent_id = task.get("agent_id")
    if isinstance(agent_id, str) and agent_id.strip():
        return agent_id.strip()
    return "unknown"


@dataclass(frozen=True)
class GraphShape:
    """Shapes-only summary of one archived plan record."""

    source: str
    size: int
    archetypes: tuple[tuple[str, int], ...] = ()
    wave_sizes: tuple[int, ...] = ()
    depth: int = 0
    outcome: Mapping[str, object] = field(default_factory=lambda: {"status": "unknown"})

    @property
    def archetype_mix(self) -> Counter[str]:
        return Counter(dict(self.archetypes))

    @property
    def size_band(self) -> str:
        return band_of(self.size)


def shape_of(record: Mapping[str, Any], source: str) -> GraphShape:
    """Project one plan record dict to its shape. Never reads text fields."""
    tasks = record.get("tasks")
    if not isinstance(tasks, list):
        tasks = []
    tasks = [t for t in tasks if isinstance(t, Mapping)]
    mix = Counter(archetype_of(t) for t in tasks)
    depths: Counter[int] = Counter()
    for t in tasks:
        depth = t.get("dag_depth")
        if isinstance(depth, bool) or not isinstance(depth, int):
            continue
        depths[depth] += 1
    ordered = tuple(depths[d] for d in sorted(depths))
    outcome = record.get("outcome")
    if not (isinstance(outcome, Mapping) and all(isinstance(v, (int, float)) for v in outcome.values())):
        # Plan records carry no outcome counters; mark unknown, never invent.
        outcome = {"status": "unknown"}
    else:
        outcome = dict(outcome)
    return GraphShape(
        source=source,
        size=len(tasks),
        archetypes=tuple(sorted(mix.items())),
        wave_sizes=ordered,
        depth=len(ordered),
        outcome=outcome,
    )


def _plans_dir(root: str | Path) -> Path:
    root = Path(root)
    if root.name == "plans" and root.is_dir():
        return root
    candidate = root / ".swarm" / "plans"
    if candidate.is_dir():
        return candidate
    return candidate  # missing dir: read_archive yields []


def read_archive(root: str | Path) -> list[GraphShape]:
    """Load plan shapes from ``<root>/.swarm/plans/*.json`` (or ``<root>`` itself
    when it is the plans dir). Malformed files are skipped (fail-open);
    text fields (brief, titles, notes, inputs, acceptance) are never stored.
    """
    shapes: list[GraphShape] = []
    plans = _plans_dir(root)
    if not plans.is_dir():
        return shapes
    for path in sorted(plans.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, Mapping):
            continue
        source = record.get("correlation_id")
        if not isinstance(source, str) or not source:
            source = path.stem
        shapes.append(shape_of(record, source))
    return shapes


def _normalize_mix(archetype_mix: Mapping[str, int] | Counter[str] | list[str] | tuple[str, ...]) -> Counter[str]:
    if isinstance(archetype_mix, Counter):
        return Counter({k: int(v) for k, v in archetype_mix.items()})
    if isinstance(archetype_mix, Mapping):
        return Counter({str(k): int(v) for k, v in archetype_mix.items()})
    return Counter(archetype_mix)


@dataclass(frozen=True)
class TemplateResult:
    """Outcome of :func:`find_template`."""

    found: bool
    shape: GraphShape | None = None
    score: float | None = None
    detail: Mapping[str, object] = field(default_factory=dict)


def _outcome_bonus(shape: GraphShape) -> float:
    """Prefer shapes with known good outcomes; unknown stays neutral (0.0).

    Never invents outcomes: only explicit numeric counters on the shape are
    honoured, anything else scores no bonus and no penalty.
    """
    outcome = shape.outcome
    if not isinstance(outcome, Mapping) or outcome.get("status") == "unknown":
        return 0.0
    try:
        passed_raw: object = outcome.get("passed", 0) or 0
        failed_raw: object = outcome.get("failed", 0) or 0
        passed = float(passed_raw) if isinstance(passed_raw, (int, float)) else 0.0
        failed = float(failed_raw) if isinstance(failed_raw, (int, float)) else 0.0
    except (TypeError, ValueError):
        return 0.0
    total = passed + failed
    if total <= 0:
        return 0.0
    return -(passed / total)  # better record -> lower (better) score


def _score(mix: Counter[str], lo: int, hi: int, shape: GraphShape) -> float:
    target = (lo + hi) / 2
    arche_keys = set(mix) | set(shape.archetype_mix)
    arche_distance = sum(abs(mix.get(k, 0) - shape.archetype_mix.get(k, 0)) for k in arche_keys)
    if lo <= shape.size <= hi:
        size_distance = 0.0
    else:
        size_distance = float(min(abs(shape.size - lo), abs(shape.size - hi)))
        # Scale size distance against the band target so one task more or
        # less does not outweigh a whole archetype mismatch.
        size_distance /= max(target, 1.0)
    return arche_distance + size_distance + _outcome_bonus(shape)


def find_template(
    archetype_mix: Mapping[str, int] | Counter[str] | list[str] | tuple[str, ...],
    size_band: str | tuple[int, int] | int,
    shapes: list[GraphShape] | tuple[GraphShape, ...] = (),
) -> TemplateResult:
    """Return the structurally-nearest prior graph for the requested mix.

    Scoring uses only the archetype multiset, the size band, and known
    outcome counters. No text is ever compared: a textually identical brief
    with a different structure always loses to a textually distant plan
    with the same structure.

    Empty archive (or no shapes passed) -> explicit none-found result that
    names :data:`MISSING_SUBSTRATE_SURFACE` as the dependency.
    """
    mix = _normalize_mix(archetype_mix)
    lo, hi = _band_range(size_band)
    if not shapes:
        return TemplateResult(
            found=False,
            detail={
                "reason": "none-found",
                "dependency": MISSING_SUBSTRATE_SURFACE,
                "hint": "local archive holds no plan shapes; no Substrate list surface to fall back to",
            },
        )
    best: GraphShape | None = None
    best_score = float("inf")
    for shape in shapes:
        score = _score(mix, lo, hi, shape)
        if score < best_score:
            best, best_score = shape, score
    assert best is not None  # shapes non-empty
    return TemplateResult(
        found=True,
        shape=best,
        score=best_score,
        detail={"size_band": band_of(best.size), "requested_band": (lo, hi)},
    )
