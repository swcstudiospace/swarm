"""Graph intake validation and wave scheduling for custom task DAGs (Phase 10, U38).

Pure validation/scheduling over raw task dicts as they appear in a custom
plan file: each task has an ``id`` (the graph node id) and an optional
``depends_on`` list of other task ids. Invalid graphs are refused with
typed ``SwarmError(E_INPUT)`` messages rather than partially scheduled.
"""
from __future__ import annotations

from typing import Any, Iterator
from .errors import ErrorCode, SwarmError
from .continuum import kernel


__all__ = ["validate_graph", "schedule_waves"]


def _tid(task: dict[str, Any]) -> str:
    return str(task.get("id"))


def _deps(task: dict[str, Any]) -> list[str]:
    deps = task.get("depends_on") or []
    return [str(dep) for dep in deps]


def validate_graph(tasks: list[dict[str, Any]]) -> None:
    """Raise SwarmError(E_INPUT) with a typed message if ``tasks`` is not a valid DAG.

    Typed messages:
    - ``graph-duplicate-id: <id>``
    - ``graph-dangling-ref: <task> depends on missing <dep>``
    - ``graph-cycle: a -> b -> a`` (actual cycle path)
    - ``graph-self-loop: <id>``
    """
    ids: dict[str, None] = {}  # insertion-ordered set

    def register(task: dict[str, Any]) -> None:
        tid = _tid(task)
        if tid in ids:
            raise SwarmError(ErrorCode.E_INPUT, f"graph-duplicate-id: {tid}")
        ids[tid] = None

    kernel.each(register, tasks)

    deps_by_id: dict[str, list[str]] = {}

    def record_deps(task: dict[str, Any]) -> None:
        tid = _tid(task)
        deps = _deps(task)
        if tid in deps:
            raise SwarmError(ErrorCode.E_INPUT, f"graph-self-loop: {tid}")
        deps_by_id[tid] = deps

    kernel.each(record_deps, tasks)

    dangling = next(((tid, dep) for tid, deps in deps_by_id.items() for dep in deps if dep not in ids), None)
    if dangling is not None:
        raise SwarmError(ErrorCode.E_INPUT, f"graph-dangling-ref: {dangling[0]} depends on missing {dangling[1]}")

    # Cycle detection: input-order DFS over task -> dependency edges with an explicit stack, so a long
    # dependency chain cannot hit the recursion limit. A grey (on-stack) dependency closes a cycle.
    WHITE, GREY, BLACK = 0, 1, 2
    color = {tid: WHITE for tid in ids}
    stack: list[str] = []
    pending: list[Iterator[str]] = []  # the dependencies still to visit, one iterator per node on `stack`

    def enter(node: str) -> None:
        if color[node] == GREY:
            cycle = stack[stack.index(node) :] + [node]
            raise SwarmError(ErrorCode.E_INPUT, f"graph-cycle: {' -> '.join(str(n) for n in cycle)}")
        if color[node] == WHITE:
            color[node] = GREY
            stack.append(node)
            pending.append(iter(deps_by_id[node]))

    def advance() -> bool | None:
        if not pending:
            return True
        dep = next(pending[-1], None)
        if dep is None:
            pending.pop()
            color[stack.pop()] = BLACK
        else:
            enter(dep)
        return None

    def visit(root: str) -> None:
        enter(root)
        kernel.unfold(advance)

    kernel.each(visit, ids)


def schedule_waves(tasks: list[dict[str, Any]]) -> list[list[str]]:
    """Topological levels for a valid graph; refuses invalid graphs (no partial waves).

    Wave 0 holds tasks with no dependencies; each later wave holds tasks whose
    dependencies all landed in earlier waves. Order within a wave follows the
    input order of ``tasks``.
    """
    validate_graph(tasks)
    ids: list[str] = [_tid(task) for task in tasks]
    deps_by_id: dict[str, set[str]] = {_tid(task): set(_deps(task)) for task in tasks}
    done: set[str] = set()
    waves: list[list[str]] = []

    def place_wave(remaining: list[str]) -> list[str] | kernel.Land[list[list[str]]]:
        if not remaining:
            return kernel.Land(waves)
        wave = [tid for tid in remaining if deps_by_id[tid] <= done]
        # validate_graph guarantees acyclicity, so wave is never empty here.
        waves.append(wave)
        done.update(wave)
        return [tid for tid in remaining if tid not in done]

    return kernel.drive(place_wave, ids)
