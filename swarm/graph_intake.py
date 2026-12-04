"""Graph intake validation and wave scheduling for custom task DAGs (Phase 10, U38).

Pure validation/scheduling over raw task dicts as they appear in a custom
plan file: each task has an ``id`` (the graph node id) and an optional
``depends_on`` list of other task ids. Invalid graphs are refused with
typed ``SwarmError(E_INPUT)`` messages rather than partially scheduled.
"""
from __future__ import annotations

from typing import Any
from .errors import ErrorCode, SwarmError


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
    ids: list[str] = []
    seen: set[str] = set()
    for task in tasks:
        tid = _tid(task)
        if tid in seen:
            raise SwarmError(ErrorCode.E_INPUT, f"graph-duplicate-id: {tid}")
        seen.add(tid)
        ids.append(tid)

    deps_by_id: dict[str, list[str]] = {}
    for task in tasks:
        tid = _tid(task)
        deps = _deps(task)
        if tid in deps:
            raise SwarmError(ErrorCode.E_INPUT, f"graph-self-loop: {tid}")
        deps_by_id[tid] = deps

    for task in tasks:
        tid = _tid(task)
        for dep in deps_by_id[tid]:
            if dep not in seen:
                raise SwarmError(ErrorCode.E_INPUT, f"graph-dangling-ref: {tid} depends on missing {dep}")

    # Cycle detection: iterative-order-preserving DFS (input order), following
    # task -> dependency edges. A grey (on-stack) dependency closes a cycle.
    WHITE, GREY, BLACK = 0, 1, 2
    color = {tid: WHITE for tid in ids}
    stack: list[str] = []

    def visit(node: str) -> None:
        color[node] = GREY
        stack.append(node)
        for dep in deps_by_id[node]:
            if color[dep] == GREY:
                start = stack.index(dep)
                cycle = stack[start:] + [dep]
                raise SwarmError(ErrorCode.E_INPUT, f"graph-cycle: {' -> '.join(str(n) for n in cycle)}")
            if color[dep] == WHITE:
                visit(dep)
        stack.pop()
        color[node] = BLACK

    for tid in ids:
        if color[tid] == WHITE:
            visit(tid)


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
    remaining = list(ids)
    while remaining:
        wave = [tid for tid in remaining if deps_by_id[tid] <= done]
        # validate_graph guarantees acyclicity, so wave is never empty here.
        waves.append(wave)
        done.update(wave)
        remaining = [tid for tid in remaining if tid not in done]
    return waves
