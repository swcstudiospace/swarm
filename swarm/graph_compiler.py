"""The stack's shared DAG compiler (SW-2).

One validate + schedule code path for every graph document the stack
hands Swarm, whatever project authored it:

- **Swarm native** — a list of task dicts (``id`` / ``depends_on``),
  the shape ``scripts/orch_plan.py`` plans from;
- **Ultrathink uplift graphs** — a document with ``nodes`` (deps under
  ``depends_on``, ``deps``, ``after`` or ``dependencies``);
- **Realm session graphs** — a document with ``tasks`` (same fields as
  native; the session's worktree graph is a task DAG);
- **GSD PLAN.md** — step ids from ``swarm.gsd_bind.parse_steps``,
  chained in document order (GSD plans execute in order).

Every shape ends up validated and scheduled by the single authority —
``swarm.graph_intake.validate_graph`` / ``schedule_waves`` — so a
refusal is the same typed ``SwarmError(E_INPUT)`` (``graph-duplicate-id``,
``graph-dangling-ref``, ``graph-cycle``, ``graph-self-loop``) whoever
authored the graph. Malformed documents refuse with
``graph-bad-shape: ...`` before validation.

Native task lists are delegated to graph_intake *uninterpreted*: the
list path is the parity-pinned oracle behaviour (the Rust
``plan_derive`` mirrors it, warts included — see
``tests/test_plan_vectors_fresh.py``), so the compiler never
reinterprets a native list. Only *documents* (``tasks`` / ``nodes``
mappings) are normalised first, which is where the dep-key flexibility
(``depends_on`` / ``deps`` / ``after`` / ``dependencies``) applies.

The compilation record pins what was compiled: origin, graph id (when
the document carries one), node ids in input order, the waves, and a
sha256 digest of the normalised graph — the digest a plan record
cites when it says which graph it scheduled (SW-3's corpus work
builds on it).

Scope note: ``swarm.graph_planner`` remains the controller's internal
planner (TaskNode assignments, file-conflict checks, priority
ordering) — a different job from compiling graph *documents*. This
module is the single compiler for documents; nothing here duplicates
the planner.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .errors import ErrorCode, SwarmError
from .graph_intake import schedule_waves, validate_graph
from .gsd_bind import parse_steps

__all__ = ["COMPILER_VERSION", "compile_graph", "compile_plan_md"]

COMPILER_VERSION = "1"

_DEP_KEYS = ("depends_on", "deps", "after", "dependencies")


def _bad_shape(why: str) -> SwarmError:
    return SwarmError(ErrorCode.E_INPUT, f"graph-bad-shape: {why}")


def _node_id(node: Any) -> str:
    if not isinstance(node, dict):
        raise _bad_shape(f"node is not a mapping: {node!r}")
    raw = node.get("id") or node.get("node_id") or node.get("step_id")
    if raw is None or not str(raw).strip():
        raise _bad_shape(f"node names no id: {node!r}")
    return str(raw)


def _node_deps(node: dict[str, Any]) -> list[str]:
    for key in _DEP_KEYS:
        deps = node.get(key)
        if deps is None:
            continue
        if isinstance(deps, str):
            return [d.strip() for d in re.split(r"[,\s]+", deps) if d.strip()]
        if isinstance(deps, (list, tuple)):
            return [str(d) for d in deps]
        raise _bad_shape(f"node {_node_id(node)}: {key} is not a list: {deps!r}")
    return []


def _normalise_document_nodes(nodes: Any) -> list[dict[str, Any]]:
    """Normalise a *document's* node list to native task dicts."""
    if not isinstance(nodes, (list, tuple)):
        raise _bad_shape(f"graph nodes must be a list, got {type(nodes).__name__}")
    out: list[dict[str, Any]] = []
    for node in nodes:
        if not isinstance(node, dict):
            raise _bad_shape(f"node is not a mapping: {node!r}")
        normalised = dict(node)
        normalised["id"] = _node_id(node)
        normalised["depends_on"] = _node_deps(node)
        out.append(normalised)
    return out


def _native_view(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The record's view of a native task list, in graph_intake's own
    terms (``str(task.get('id'))``, ``depends_on`` coerced elementwise)
    — used for the digest and node list so the record describes exactly
    what the oracle validated."""
    return [
        {"id": str(task.get("id")),
         "depends_on": [str(d) for d in (task.get("depends_on") or [])]}
        for task in tasks
    ]


def _digest(view: list[dict[str, Any]]) -> str:
    body = [{"id": t["id"], "depends_on": sorted(t["depends_on"])} for t in view]
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def compile_graph(source: Any, *, origin: str = "swarm") -> dict[str, Any]:
    """Validate + schedule one graph document; return the compilation record.

    ``source`` is a task list, a ``{"tasks": [...]}`` document, or a
    ``{"nodes": [...]}`` document. Refusals are the typed
    ``SwarmError(E_INPUT)`` of ``swarm.graph_intake`` (plus
    ``graph-bad-shape`` for malformed documents) — never a partial
    schedule.
    """
    graph_id: Any = None
    if isinstance(source, dict):
        graph_id = source.get("graph_id") or source.get("id")
        if "tasks" in source:
            nodes = source["tasks"]
        elif "nodes" in source:
            nodes = source["nodes"]
        else:
            raise _bad_shape("document carries neither 'tasks' nor 'nodes'")
        tasks = _normalise_document_nodes(nodes)
    else:
        tasks = source
    validate_graph(tasks)
    waves = schedule_waves(tasks)
    view = _native_view(tasks)
    return {
        "compiler": "swarm.graph_compiler",
        "compiler_version": COMPILER_VERSION,
        "origin": origin,
        "graph_id": str(graph_id) if graph_id is not None else None,
        "nodes": [t["id"] for t in view],
        "waves": waves,
        "digest": _digest(view),
    }


def compile_plan_md(plan: str | Path, *, origin: str = "gsd") -> dict[str, Any]:
    """Compile a GSD PLAN.md into the same record :func:`compile_graph`
    returns. Step ids come from ``swarm.gsd_bind.parse_steps`` and the
    steps form a chain — each step depends on the previous one —
    because a GSD plan's steps execute in document order. A plan that
    needs a different dependency shape compiles the equivalent task
    list through :func:`compile_graph` instead; the chain is the
    PLAN.md rule, stated here so nobody has to guess it."""
    text = Path(plan).read_text(encoding="utf-8") if isinstance(plan, Path) else plan
    steps = parse_steps(text)
    if not steps:
        raise _bad_shape("PLAN.md names no steps")
    tasks = [
        {"id": step, "depends_on": [steps[i - 1]] if i > 0 else []}
        for i, step in enumerate(steps)
    ]
    record = compile_graph(tasks, origin=origin)
    record["graph_id"] = record["graph_id"] or f"plan:{record['digest'][:12]}"
    return record
