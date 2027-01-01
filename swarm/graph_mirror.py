"""Thin verified Python mirror of the canonical Rust graph authority (U6).

Authority: ``crates/gsd-sched-core/src/graph/simple.rs`` (exported through
``swarm._native.graph_validate`` / ``graph_schedule``). Since U24 the seam is
inverted: the planner's compute path delegates to ``graph_schedule`` (single
compute authority) and Python only verifies the result structurally
(:func:`check_order`). :func:`python_graph_order` therefore rides that same
native compute through the planner — it is no longer an independent Python
ordering — and the drift tests in ``tests/test_graph_authority_mirror.py``
prove validity, error classes and topological order properties on both paths.
"""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .continuum import kernel

__all__ = ["GraphMirrorMismatch", "check_order", "native_graph_order", "python_graph_order"]


class GraphMirrorMismatch(RuntimeError):
    """The mirror or a candidate ordering disagrees with the canonical graph authority."""


def _native_module() -> Any | None:
    try:
        from . import _native
    except ImportError:
        return None
    return _native


def native_graph_order(nodes: Sequence[str], edges: Sequence[tuple[str, str]], *, legacy_fallback: bool = False) -> list[str]:
    """Delegate to the canonical Rust graph authority for a validated deterministic order."""
    module = _native_module()
    if module is None:
        raise GraphMirrorMismatch("swarm._native is unavailable; the canonical graph authority is required")
    return [str(item) for item in module.graph_schedule(list(nodes), [tuple(edge) for edge in edges], legacy_fallback=legacy_fallback)]


def python_graph_order(nodes: Sequence[str], edges: Sequence[tuple[str, str]]) -> list[str]:
    """Return the planner order: native compute via ``plan_graph``, structurally verified there."""
    from .graph_planner import DuplicateNodeError, UnknownDependencyError, plan_graph

    deps: dict[str, list[str]] = {}

    def add_node(node: str) -> None:
        key = str(node)
        if key in deps:
            raise DuplicateNodeError(f"duplicate node {key!r}")
        deps[key] = []

    kernel.each(add_node, nodes)

    def add_edge(source: str, target: str) -> None:
        source_key, target_key = str(source), str(target)
        if source_key not in deps:
            raise UnknownDependencyError(f"unknown dependency {source_key!r}")
        if target_key not in deps:
            raise UnknownDependencyError(f"unknown dependency {target_key!r}")
        deps[target_key].append(source_key)

    kernel.each_star(add_edge, edges)
    payload = [{"id": key, "dependencies": dependencies} for key, dependencies in deps.items()]
    plan = plan_graph(payload)
    return list(plan.order)


def check_order(order: Sequence[str], nodes: Sequence[str], edges: Sequence[tuple[str, str]]) -> None:
    """Verify ``order`` contains every node once and puts every edge's source before its target."""
    if len(order) != len(nodes) or set(order) != set(nodes):
        raise GraphMirrorMismatch(f"order nodes {sorted(order)!r} do not match graph nodes {sorted(nodes)!r}")
    position = {node: index for index, node in enumerate(order)}
    misordered = next(((s, t) for s, t in edges if position[str(s)] >= position[str(t)]), None)
    if misordered is not None:
        source, target = misordered
        raise GraphMirrorMismatch(f"edge {source!r}->{target!r} is not topologically ordered in {list(order)!r}")
