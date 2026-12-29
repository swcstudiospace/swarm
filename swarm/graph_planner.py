"""Deterministic graph planner for parallel swarm work.

Accepts task nodes described by ``id``, ``files``, ``dependencies``,
``complexity``, ``priority`` and/or ``duration`` (as mappings, :class:`TaskNode`
instances, or objects with matching attributes), validates the graph, and
returns a :class:`Plan` with topological waves, branch names, per-node work
assignments, and a makespan.

Semantics
---------
* Waves are topological levels: a node sits in the earliest wave after
  all of its dependencies, so every node in a wave may run in parallel.
  The ordering authority is the native ``graph_schedule``
  (``crates/gsd-sched-core/src/graph/simple.rs``, U6/U24): this module
  delegates the order to it, verifies it structurally, and only layers
  the verified order into waves. There is no Python ordering compute.
* The frontier (:func:`frontier`/:func:`graph_health`) only validates
  via ``_normalise`` and classifies directly: a non-terminal node is
  ready iff every dependency is terminal, otherwise blocked. A cycle
  among non-terminal nodes therefore classifies as blocked (never
  refused), as before the native ordering seam.
* When the native extension is unavailable (pure-Python deployments),
  ordering falls back to a deterministic Python Kahn order with the
  same wave/cycle semantics; an empty graph short-circuits to no waves
  without consulting the native binding.
* Within a wave nodes are ordered by descending ``priority`` then ascending
  ``id``. This canonical order is independent of input ordering.
* A node's duration is its explicit ``duration`` when given, otherwise its
  ``complexity`` (default ``1.0``).
* The makespan is the sum, over waves, of the longest duration in the wave
  (nodes in a wave run in parallel); assignments start when the previous
  wave finishes.
* Nodes that would run in parallel (same wave) must not claim overlapping
  files - equal paths or a path nested under another claimed path - or
  planning is refused with :class:`FileConflictError`. Sequential waves may
  safely reuse files.
* Unknown dependencies, duplicate ids, malformed fields and dependency
  cycles are refused before any plan is produced.

No CLI or registry integration: importing this module is the whole surface.
"""
from __future__ import annotations

import math
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from itertools import accumulate, groupby
from typing import Any
from .continuum import kernel

__all__ = [
    "Assignment",
    "BlockedNode",
    "Blocker",
    "CycleError",
    "DuplicateNodeError",
    "FileConflictError",
    "Frontier",
    "GraphError",
    "GraphHealth",
    "GraphPlanner",
    "Plan",
    "TERMINAL_NODE_STATES",
    "TaskNode",
    "UnknownDependencyError",
    "frontier",
    "graph_health",
    "plan_graph",
    "topological_waves",
    "validate_graph",
]


class GraphError(ValueError):
    """Base class for every graph-planning refusal."""


class DuplicateNodeError(GraphError):
    """Two nodes share the same id."""


class UnknownDependencyError(GraphError):
    """A node depends on an id that is not in the graph."""


class CycleError(GraphError):
    """The dependency graph contains a cycle."""


class FileConflictError(GraphError):
    """Nodes scheduled in parallel claim overlapping files."""


@dataclass(frozen=True)
class TaskNode:
    """One unit of work. ``files``/``dependencies`` accept a single string."""

    id: str
    files: Iterable[str] = ()
    dependencies: Iterable[str] = ()
    complexity: float = 1.0
    priority: float = 0
    duration: float | None = None

    def __post_init__(self) -> None:
        # Normalise through the same coercion the planner applies, so a
        # TaskNode and the equivalent mapping always plan identically.
        object.__setattr__(self, "files", _as_str_tuple(self.files, "files"))
        object.__setattr__(self, "dependencies", _as_str_tuple(self.dependencies, "dependencies"))


@dataclass(frozen=True)
class Assignment:
    """Where and when one node runs."""

    node_id: str
    branch: str
    wave: int
    start: float
    finish: float
    duration: float
    files: tuple[str, ...]
    dependencies: tuple[str, ...]


@dataclass(frozen=True)
class Plan:
    """The result of :func:`plan_graph`."""

    waves: tuple[tuple[str, ...], ...]
    assignments: dict[str, Assignment]
    makespan: float
    order: tuple[str, ...] = field(default=())
    branches: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.order:
            object.__setattr__(self, "order", tuple(n for wave in self.waves for n in wave))
        if not self.branches:
            object.__setattr__(self, "branches", {n: a.branch for n, a in self.assignments.items()})

TERMINAL_NODE_STATES: frozenset[str] = frozenset(
    {
        # Rust scheduler terminals (crates/gsd-sched-core/src/graph/state.rs).
        "succeeded",
        "failed",
        "cancelled",
        "timed_out",
        "skipped",
        # Substrate loop done-words (packages/graph/src/frontier.ts TERMINAL_STATES).
        "complete",
        "completed",
        "done",
        "shipped",
        "passed",
        "verified",
    }
)
"""Node states that mean finished: the union of the Rust scheduler terminals
in ``crates/gsd-sched-core/src/graph/state.rs`` (``succeeded``, ``failed``,
``cancelled``, ``timed_out``, ``skipped``) and the substrate loop done-words
in ``packages/graph/src/frontier.ts`` (``complete``, ``completed``, ``done``,
``shipped``, ``passed``, ``verified``). States are matched after
``strip().lower()`` normalisation; any other state string is non-terminal.
"""


@dataclass(frozen=True)
class Blocker:
    """One direct dependency keeping a node blocked, with its current state.

    Unlike the substrate frontier there is no age: this planner owns no
    timestamps, so no clock-derived fields are carried.
    """

    node_id: str
    state: str


@dataclass(frozen=True)
class BlockedNode:
    """A non-terminal node that cannot start yet, with its direct blockers."""

    node_id: str
    blockers: tuple[Blocker, ...]


@dataclass(frozen=True)
class Frontier:
    """Every node classified exactly once: ``ready``, ``blocked`` or ``terminal``.

    No clock/age fields: the planner owns no timestamps (the substrate
    frontier measures blocker ages from state history; that omission is
    deliberate here).
    """

    ready: tuple[str, ...]
    blocked: tuple[BlockedNode, ...]
    terminal: tuple[str, ...]


@dataclass(frozen=True)
class GraphHealth:
    """Whole-graph counts: ``ready_count + blocked_count + terminal_count == total``.

    Counts only: the substrate loopback count is planner-out-of-scope.
    """

    total: int
    ready_count: int
    blocked_count: int
    terminal_count: int


def _as_str_tuple(value: Any, what: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items: tuple[Any, ...] = (value,)
    elif isinstance(value, Iterable):
        items = tuple(value)
    else:
        raise GraphError(f"{what} must be a string or iterable of strings, got {value!r}")

    def checked(item: Any) -> str:
        if not isinstance(item, str) or not item.strip():
            raise GraphError(f"{what} entries must be non-empty strings, got {item!r}")
        return item

    # de-duplicated, first occurrence wins
    return tuple(dict.fromkeys(map(checked, items)))


def _number(value: Any, what: str, *, allow_none: bool = False) -> float | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise GraphError(f"{what} must be a finite number, got {value!r}")
    return float(value)


def _field(node: Any, name: str, default: Any) -> Any:
    if isinstance(node, Mapping):
        return node.get(name, default)
    return getattr(node, name, default)


def _coerce(node: Any) -> TaskNode:
    if isinstance(node, TaskNode):
        # TaskNode construction does not enforce numeric/id invariants, so
        # re-validate on the planning path exactly as mapping inputs are.
        if not isinstance(node.id, str) or not node.id.strip():
            raise GraphError(f"node id must be a non-empty string, got {node.id!r}")
        _number(node.complexity, f"complexity of {node.id!r}")
        if node.complexity < 0:
            raise GraphError(f"complexity of {node.id!r} must be >= 0, got {node.complexity}")
        _number(node.priority, f"priority of {node.id!r}")
        duration = _number(node.duration, f"duration of {node.id!r}", allow_none=True)
        if duration is not None and duration < 0:
            raise GraphError(f"duration of {node.id!r} must be >= 0, got {duration}")
        return node
    node_id = _field(node, "id", None)
    if not isinstance(node_id, str) or not node_id.strip():
        raise GraphError(f"node id must be a non-empty string, got {node_id!r}")
    complexity = _number(_field(node, "complexity", 1.0), f"complexity of {node_id!r}")
    assert complexity is not None
    if complexity < 0:
        raise GraphError(f"complexity of {node_id!r} must be >= 0, got {complexity}")
    duration = _number(_field(node, "duration", None), f"duration of {node_id!r}", allow_none=True)
    if duration is not None and duration < 0:
        raise GraphError(f"duration of {node_id!r} must be >= 0, got {duration}")
    priority = _number(_field(node, "priority", 0), f"priority of {node_id!r}")
    assert priority is not None
    return TaskNode(
        id=node_id,
        files=_as_str_tuple(_field(node, "files", ()), f"files of {node_id!r}"),
        dependencies=_as_str_tuple(_field(node, "dependencies", ()), f"dependencies of {node_id!r}"),
        complexity=complexity,
        priority=priority,
        duration=duration,
    )


def _normalise(nodes: Iterable[Any]) -> list[TaskNode]:
    if nodes is None or isinstance(nodes, (str, Mapping)):
        raise GraphError(f"nodes must be an iterable of nodes, got {nodes!r}")
    coerced = [_coerce(n) for n in nodes]
    seen: set[str] = set()

    def claim_id(node: TaskNode) -> None:
        if node.id in seen:
            raise DuplicateNodeError(f"duplicate node id {node.id!r}")
        seen.add(node.id)

    kernel.each(claim_id, coerced)
    by_id = {n.id: n for n in coerced}
    unknown = next(((node.id, dep) for node in coerced for dep in node.dependencies if dep not in by_id), None)
    if unknown is not None:
        raise UnknownDependencyError(f"node {unknown[0]!r} depends on unknown node {unknown[1]!r}")
    return coerced


def _sort_key(node: TaskNode) -> tuple[float, str]:
    return (-node.priority, node.id)


def _native_module() -> Any | None:
    """The ``swarm._native`` module when importable, else ``None``.

    Direct import, mirroring ``graph_mirror._native_module``: the
    ``SWARM_PURE_PYTHON`` gate only skips the ``swarm/__init__`` handshake
    load, it does not hide a built extension from graph callers.
    """
    try:
        from . import _native
    except Exception:
        return None
    return _native if callable(getattr(_native, "graph_schedule", None)) else None


def _python_order(nodes: list[TaskNode]) -> list[str]:
    """Deterministic Kahn order for pure-Python deployments (no native).

    Only consulted when ``swarm._native`` is unavailable/broken, so
    ``SWARM_PURE_PYTHON`` environments can still plan. Raises
    :class:`CycleError` (with the ``_find_cycle`` detail) on a cycle,
    exactly like the native ``E-CONTRACT`` path.
    """
    by_id = {n.id: n for n in nodes}
    pending: dict[str, set[str]] = {
        n.id: {d for d in n.dependencies if d in by_id} for n in nodes
    }
    dependents: dict[str, list[str]] = {n.id: [] for n in nodes}


    def link(dep: str, node_id: str) -> None:
        dependents[dep].append(node_id)

    kernel.each_star(link, ((dep, node.id) for node in nodes for dep in pending[node.id]))
    ready = sorted((n for n in nodes if not pending[n.id]), key=_sort_key)

    def release_next() -> tuple[str]:
        node = ready.pop(0)

        def satisfy(dependent_id: str) -> None:
            pending[dependent_id].discard(node.id)
            if not pending[dependent_id]:
                ready.append(by_id[dependent_id])

        kernel.each(satisfy, dependents[node.id])
        ready.sort(key=_sort_key)
        return (node.id,)

    order = list(kernel.emit_while(lambda: ready, release_next))
    if len(order) < len(nodes):
        remaining = {i: by_id[i] for i in by_id if i not in set(order)}
        cycle = _find_cycle(remaining)
        detail = " -> ".join(cycle) if cycle else ", ".join(sorted(remaining))
        raise CycleError(f"dependency cycle detected: {detail}")
    return order


def _native_order(nodes: list[TaskNode]) -> list[str]:
    """Ordering compute: delegate to native ``graph_schedule`` when present.

    Empty input short-circuits to ``[]`` without consulting the binding
    (which may refuse an empty id list). When the extension is absent
    or unimportable, falls back to :func:`_python_order`. Otherwise
    Python's role is verification only — ``graph_mirror``
    ``check_order`` proves the result is a permutation of the input ids
    with every dependency before its dependent. Duplicate/unknown
    refusals already happened in ``_normalise`` (typed, unchanged);
    native ``E-CONTRACT`` maps to :class:`CycleError` and ``E-INPUT`` to
    :class:`GraphError`, per the U6 binding taxonomy.
    """
    if not nodes:
        return []
    module = _native_module()
    if module is None:
        return _python_order(nodes)
    # Native ids are CheckedId (no spaces/forbidden characters); planner ids
    # are any non-empty string. Native orders opaque tokens, so map ids to
    # index tokens and translate the result back — acceptance is unchanged.
    token_of = {node.id: f"n{index}" for index, node in enumerate(nodes)}
    id_of = {token: node_id for node_id, token in token_of.items()}
    edges = [(token_of[dep], token_of[node.id]) for node in nodes for dep in node.dependencies]
    try:
        order = [id_of[str(item)] for item in module.graph_schedule(list(token_of.values()), edges, legacy_fallback=False)]
    except Exception as exc:
        text = str(exc)
        if "E-CONTRACT" in text:
            by_id = {n.id: n for n in nodes}
            cycle = _find_cycle(by_id)
            detail = " -> ".join(cycle) if cycle else ", ".join(sorted(by_id))
            raise CycleError(f"dependency cycle detected: {detail}") from exc
        if "E-INPUT" in text:
            raise GraphError(f"native graph_schedule refused the graph: {exc}") from exc
        raise GraphError(f"native graph_schedule failed: {exc}") from exc
    from .graph_mirror import GraphMirrorMismatch, check_order

    real_edges = [(dep, node.id) for node in nodes for dep in node.dependencies]
    try:
        check_order(order, [n.id for n in nodes], real_edges)
    except GraphMirrorMismatch as exc:
        raise GraphError(f"native graph order failed structural verification: {exc}") from exc
    return order


def _waves(nodes: list[TaskNode]) -> tuple[tuple[TaskNode, ...], ...]:
    """Layer the verified native order into earliest-possible waves.

    Longest-chain layering over a topological order gives each node the
    earliest wave after all its dependencies (Kahn levels), so wave,
    makespan and file-conflict behavior is unchanged; within a wave the
    existing ``_sort_key`` ordering applies. This groups an order that
    already exists — it computes no ordering.
    """
    order = _native_order(nodes)
    by_id = {n.id: n for n in nodes}
    level: dict[str, int] = {}

    def assign_level(node_id: str) -> None:
        deps = by_id[node_id].dependencies
        level[node_id] = 0 if not deps else 1 + max(level[d] for d in deps)

    kernel.each(assign_level, order)

    def level_of(node: TaskNode) -> int:
        return level[node.id]

    # A node at level d > 0 has a dependency at level d - 1, so the levels present are contiguous.
    layered = sorted((by_id[node_id] for node_id in order), key=level_of)
    return tuple(tuple(sorted(wave, key=_sort_key)) for _, wave in groupby(layered, key=level_of))


def _find_cycle(remaining: dict[str, TaskNode]) -> list[str]:
    """Return one dependency cycle among ``remaining`` (DFS, deterministic).

    Diagnostic only (U24): renders the ``CycleError`` detail path after
    the native authority refuses. Never orders nodes or decides waves.
    """
    state: dict[str, int] = {}  # 0=unvisited implied, 1=in stack, 2=done
    stack: list[str] = []

    frames: list[Iterator[str]] = []

    def enter(node_id: str) -> None:
        state[node_id] = 1
        stack.append(node_id)
        frames.append(iter(sorted(remaining[node_id].dependencies)))

    def search_step(depth: int) -> int | kernel.Land[list[str] | None]:
        dep = next((d for d in frames[-1] if d in remaining and state.get(d) != 2), None)
        if dep is None:
            frames.pop()
            state[stack.pop()] = 2
            if frames:
                return depth - 1
            return kernel.Land(None)
        if state.get(dep) == 1:
            return kernel.Land(stack[stack.index(dep):] + [dep])
        enter(dep)
        return depth + 1

    def search_from(root: str) -> list[str] | None:
        if state.get(root, 0) != 0:
            return None
        enter(root)
        return kernel.drive(search_step, 1)

    found = kernel.first(search_from, sorted(remaining))
    return sorted(remaining) if found is None else found


def _paths_overlap(a: str, b: str) -> bool:
    a, b = a.rstrip("/"), b.rstrip("/")
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _check_file_conflicts(waves: tuple[tuple[TaskNode, ...], ...]) -> None:
    def check_wave(index: int, wave: tuple[TaskNode, ...]) -> None:
        owner: dict[str, str] = {}

        def claim(node_id: str, path: str) -> None:
            clash = next(
                (
                    (claimed, holder)
                    for claimed, holder in owner.items()
                    if holder != node_id and _paths_overlap(claimed, path)
                ),
                None,
            )
            if clash is not None:
                claimed, holder = clash
                raise FileConflictError(
                    f"nodes {holder!r} and {node_id!r} both claim overlapping file "
                    f"{path!r} (vs {claimed!r}) in parallel wave {index}"
                )
            owner.setdefault(path, node_id)

        kernel.each_star(claim, ((node.id, path) for node in wave for path in node.files))

    kernel.each_star(check_wave, enumerate(waves))


def _branch_name(node_id: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", node_id).strip("-.")
    return f"graph/{slug or 'task'}"


def _effective_duration(node: TaskNode) -> float:
    return node.duration if node.duration is not None else node.complexity


def validate_graph(nodes: Iterable[Any]) -> tuple[TaskNode, ...]:
    """Coerce and validate ``nodes``; return them in canonical wave order."""
    coerced = _normalise(nodes)
    waves = _waves(coerced)
    _check_file_conflicts(waves)
    return tuple(node for wave in waves for node in wave)


def topological_waves(nodes: Iterable[Any]) -> tuple[tuple[str, ...], ...]:
    """Validated topological waves as tuples of node ids."""
    coerced = _normalise(nodes)
    waves = _waves(coerced)
    _check_file_conflicts(waves)
    return tuple(tuple(n.id for n in wave) for wave in waves)


def plan_graph(nodes: Iterable[Any]) -> Plan:
    """Validate ``nodes`` and return waves, branches, assignments and makespan."""
    coerced = _normalise(nodes)
    waves = _waves(coerced)
    _check_file_conflicts(waves)

    # starts[i] is when wave i begins; the final entry is the makespan.
    starts = list(
        accumulate((max((_effective_duration(n) for n in wave), default=0.0) for wave in waves), initial=0.0)
    )
    assignments = {
        node.id: Assignment(
            node_id=node.id,
            branch=_branch_name(node.id),
            wave=index,
            start=start,
            finish=start + duration,
            duration=duration,
            files=tuple(node.files),
            dependencies=tuple(node.dependencies),
        )
        for index, (wave, start) in enumerate(zip(waves, starts))
        for node in wave
        for duration in (_effective_duration(node),)
    }
    return Plan(
        waves=tuple(tuple(n.id for n in wave) for wave in waves),
        assignments=assignments,
        makespan=starts[-1],
        order=tuple(n.id for wave in waves for n in wave),
        branches={node_id: assignment.branch for node_id, assignment in assignments.items()},
    )


def _node_states(
    nodes: list[TaskNode], states: Mapping[str, str] | None
) -> dict[str, str]:
    """Normalised state per node id; a missing node defaults to ``'queued'``.

    Normalisation is ``strip().lower()`` (the substrate convention). Unknown
    state strings are kept as-is (normalised) and are simply non-terminal:
    they never raise.
    """

    def normalised(node_id: str) -> str:
        raw: Any = "queued" if states is None else states.get(node_id, "queued")
        if raw is None:
            return "queued"
        return (raw if isinstance(raw, str) else str(raw)).strip().lower()

    return {node.id: normalised(node.id) for node in nodes}


def _verify_frontier(
    result: Frontier, coerced: list[TaskNode], state_by_id: Mapping[str, str]
) -> None:
    """Structural verification of a native frontier — pure checks only.

    Mirrors ``graph_mirror.check_order`` for the U24 ordering seam: prove
    the classification partitions the graph exactly once, every ready id
    is non-terminal with all dependencies terminal, every blocked id is
    non-terminal whose blockers are exactly its non-terminal direct
    dependencies, and the terminal set is exactly the terminal-state ids.
    This decides nothing; it only refuses a native result that disagrees
    with the declared states and edges.
    """
    classified = [
        *result.ready,
        *(blocked.node_id for blocked in result.blocked),
        *result.terminal,
    ]
    if sorted(classified) != sorted(node.id for node in coerced):
        raise GraphError(
            f"native frontier failed structural verification: classified "
            f"{sorted(classified)!r} is not the graph node set"
        )
    by_id = {node.id: node for node in coerced}

    def check_ready(node_id: str) -> None:
        if state_by_id[node_id] in TERMINAL_NODE_STATES or any(
            state_by_id[dep] not in TERMINAL_NODE_STATES
            for dep in by_id[node_id].dependencies
        ):
            raise GraphError(
                f"native frontier failed structural verification: ready "
                f"node {node_id!r} is terminal or has a non-terminal dependency"
            )

    kernel.each(check_ready, result.ready)

    def check_blocked(blocked: BlockedNode) -> None:
        expected = tuple(
            Blocker(node_id=dep, state=state_by_id[dep])
            for dep in by_id[blocked.node_id].dependencies
            if state_by_id[dep] not in TERMINAL_NODE_STATES
        )
        if (
            state_by_id[blocked.node_id] in TERMINAL_NODE_STATES
            or not expected
            or blocked.blockers != expected
        ):
            raise GraphError(
                f"native frontier failed structural verification: blocked "
                f"node {blocked.node_id!r} blockers {blocked.blockers!r} != {expected!r}"
            )

    kernel.each(check_blocked, result.blocked)
    terminal_ids = {
        node.id for node in coerced if state_by_id[node.id] in TERMINAL_NODE_STATES
    }
    if set(result.terminal) != terminal_ids:
        raise GraphError(
            f"native frontier failed structural verification: terminal "
            f"{sorted(result.terminal)!r} != terminal-state ids {sorted(terminal_ids)!r}"
        )


def frontier(
    nodes: Iterable[Any], states: Mapping[str, str] | None = None
) -> Frontier:
    """Classify every node exactly once as ready, blocked or terminal.

    Classification only — it never consults cycles (restoring the
    pre-native-seam contract): a non-terminal node whose dependencies
    are all terminal (or absent) is ready; one with any non-terminal
    direct dependency is blocked, listing those dependencies as
    blockers. A cycle among non-terminal nodes therefore classifies
    as blocked (each cyclic node has a non-terminal dependency), and
    :func:`graph_health` can still report it — never :class:`CycleError`.
    This also works with no native extension (pure-Python).

    Validates via :func:`_normalise` (duplicates and unknown dependencies
    refuse exactly as elsewhere); file conflicts are not consulted.
    ``states`` maps node id to its current state string; a missing node
    defaults to ``'queued'``. Ordering is deterministic: ready by
    ``_sort_key`` (priority descending, then id), blocked and terminal by
    node id, blockers in dependency order.
    """
    coerced = _normalise(nodes)
    state_by_id = _node_states(coerced, states)
    terminal_ids = {
        node.id for node in coerced if state_by_id[node.id] in TERMINAL_NODE_STATES
    }

    def _blockers(node: TaskNode) -> tuple[Blocker, ...]:
        return tuple(
            Blocker(node_id=dep, state=state_by_id[dep])
            for dep in node.dependencies
            if state_by_id[dep] not in TERMINAL_NODE_STATES
        )

    open_nodes = [n for n in coerced if n.id not in terminal_ids]
    ready = tuple(
        n.id for n in sorted((n for n in open_nodes if not _blockers(n)), key=_sort_key)
    )
    blocked = tuple(
        BlockedNode(node_id=n.id, blockers=_blockers(n))
        for n in sorted(open_nodes, key=lambda node: node.id)
        if _blockers(n)
    )
    result = Frontier(
        ready=ready,
        blocked=blocked,
        terminal=tuple(sorted(terminal_ids)),
    )
    _verify_frontier(result, coerced, state_by_id)
    return result


def graph_health(
    nodes: Iterable[Any], states: Mapping[str, str] | None = None
) -> GraphHealth:
    """Whole-graph counts over :func:`frontier` (see :class:`GraphHealth`)."""
    result = frontier(nodes, states)
    return GraphHealth(
        total=len(result.ready) + len(result.blocked) + len(result.terminal),
        ready_count=len(result.ready),
        blocked_count=len(result.blocked),
        terminal_count=len(result.terminal),
    )


class GraphPlanner:
    """Thin reusable wrapper around :func:`plan_graph`."""

    def plan(self, nodes: Iterable[Any]) -> Plan:
        return plan_graph(nodes)

    def waves(self, nodes: Iterable[Any]) -> tuple[tuple[str, ...], ...]:
        return topological_waves(nodes)

    def validate(self, nodes: Iterable[Any]) -> tuple[TaskNode, ...]:
        return validate_graph(nodes)

    def frontier(
        self, nodes: Iterable[Any], states: Mapping[str, str] | None = None
    ) -> Frontier:
        return frontier(nodes, states)

    def graph_health(
        self, nodes: Iterable[Any], states: Mapping[str, str] | None = None
    ) -> GraphHealth:
        return graph_health(nodes, states)
