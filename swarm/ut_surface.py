"""E12 — the Ultrathink <-> Swarm two-way surface (P-SPE-20 Phase 5).

One pair, one seam, two directions, one versioned contract:

- **Ultrathink -> Swarm (planning feed).** A real Ultrathink uplift
  session document (``sessionId`` + ``plan.graphId`` + ``graph.nodes``,
  deps under the camelCase ``dependsOn`` key, sometimes as a
  stringified list) is consumed through :func:`extract_uplift` /
  :func:`compile_uplift` — a defined intake over the single shared
  compiler ``swarm.graph_compiler``, not a local re-implementation of
  the graph model. The compilation record and every plan record built
  from it cite the uplift session id + graph id they came from
  (``provenance``), closing the SPE-46158 missing half.
- **Swarm -> Ultrathink (artefacts).** The ``.swarm/`` artefact
  convention (Swarm-owned, D-08: ``swarm.paths.swarm_dir`` resolution;
  writers ``swarm/telemetry.py``, ``scripts/orch_plan.py``) is pinned
  as a versioned contract — ``CONTRACT_VERSION`` plus the JSON schemas
  ``swarm/schemas/swarm.ut-uplift.v1.json``,
  ``swarm/schemas/swarm.plan.v1.json`` and
  ``swarm/schemas/swarm.artifact.v1.json`` — that both sides code
  against. Plan records written by :func:`write_plan_record` land in
  ``<swarm_dir>/plans/<correlation_id>.json``, the exact shape the
  existing readers (``swarm/archetype.py``, ``swarm/graph_library.py``)
  already consume.

Contract evolution: additive fields only within v1; any breaking
change bumps ``CONTRACT_VERSION`` and adds a new schema file — v1
readers must keep reading v1 records.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

from . import atomic_file
from .errors import ErrorCode, SwarmError
from .graph_compiler import compile_graph
from .paths import swarm_dir
from .schema import load_schema, validate

__all__ = [
    "CONTRACT_VERSION",
    "UPLIFT_SCHEMA",
    "PLAN_SCHEMA",
    "ARTIFACT_SCHEMA",
    "extract_uplift",
    "compile_uplift",
    "build_plan_record",
    "write_plan_record",
    "build_artifact_record",
    "write_artifact_record",
    "validate_uplift_envelope",
    "validate_plan_record",
    "validate_artifact_record",
]

CONTRACT_VERSION = "1"
UPLIFT_SCHEMA = "swarm.ut-uplift.v1"
PLAN_SCHEMA = "swarm.plan.v1"
ARTIFACT_SCHEMA = "swarm.artifact.v1"

_DEP_KEYS = ("depends_on", "dependsOn", "deps", "after", "dependencies")


def _bad(why: str) -> SwarmError:
    return SwarmError(ErrorCode.E_INPUT, f"ut-uplift-bad-shape: {why}")


def _parse_deps(raw: Any, node_id: str) -> list[str]:
    """Deps as recorded by Ultrathink: a list, a comma string, or a
    stringified Python list (``"['n1', 'n2']"`` — the session-file
    shape). Anything else is a typed refusal, never a guessed edge."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(d) for d in raw]
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = ast.literal_eval(text)
            except (SyntaxError, ValueError) as exc:
                raise _bad(f"node {node_id}: dependsOn is not a parseable list: {raw!r}") from exc
            if not isinstance(parsed, (list, tuple)):
                raise _bad(f"node {node_id}: dependsOn did not parse to a list: {raw!r}")
            return [str(d) for d in parsed]
        return [d.strip() for d in text.replace(";", ",").split(",") if d.strip()]
    raise _bad(f"node {node_id}: deps are not a list or string: {raw!r}")


def extract_uplift(session_doc: Any) -> dict[str, Any]:
    """Normalise a recorded Ultrathink session document into the
    v1 uplift envelope (``swarm.ut-uplift.v1``).

    Accepts the session shape (``sessionId``, ``plan.graphId``,
    ``graph.nodes``) or an already-shaped document carrying
    ``session_id``/``graph_id``/``nodes``. Refusals are typed
    ``SwarmError(E_INPUT)`` (``ut-uplift-bad-shape: ...``)."""
    if not isinstance(session_doc, dict):
        raise _bad(f"session document is not a mapping: {type(session_doc).__name__}")
    session_id = session_doc.get("sessionId") or session_doc.get("session_id")
    graph_raw = session_doc.get("graph")
    graph: dict[str, Any] = graph_raw if isinstance(graph_raw, dict) else session_doc
    plan_raw = session_doc.get("plan")
    plan: dict[str, Any] = plan_raw if isinstance(plan_raw, dict) else {}
    graph_id = plan.get("graphId") or graph.get("graph_id") or graph.get("graphId") or session_doc.get("graph_id")
    nodes = graph.get("nodes")
    if not session_id or not str(session_id).strip():
        raise _bad("session document names no sessionId")
    if not graph_id or not str(graph_id).strip():
        raise _bad("session document names no graph id (plan.graphId)")
    if not isinstance(nodes, list) or not nodes:
        raise _bad("session document carries no graph nodes")

    def normalise(node: Any) -> dict[str, Any]:
        if not isinstance(node, dict):
            raise _bad(f"graph node is not a mapping: {node!r}")
        raw_id = node.get("id") or node.get("node_id")
        if raw_id is None or not str(raw_id).strip():
            raise _bad(f"graph node names no id: {node!r}")
        node_id = str(raw_id)
        dep_key = next((key for key in _DEP_KEYS if key in node), None)
        deps: list[str] = [] if dep_key is None else _parse_deps(node.get(dep_key), node_id)
        normalised = dict(node)
        normalised["id"] = node_id
        normalised["depends_on"] = deps
        return normalised

    out_nodes = [normalise(node) for node in nodes]
    return {
        "contract": UPLIFT_SCHEMA,
        "contract_version": CONTRACT_VERSION,
        "session_id": str(session_id),
        "graph_id": str(graph_id),
        "goal": graph.get("goal"),
        "nodes": out_nodes,
    }


def _provenance(envelope: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": "ultrathink-uplift",
        "contract": UPLIFT_SCHEMA,
        "contract_version": CONTRACT_VERSION,
        "session_id": envelope["session_id"],
        "graph_id": envelope["graph_id"],
    }


def compile_uplift(session_doc: Any) -> dict[str, Any]:
    """Compile a real Ultrathink uplift through the shared compiler.

    Returns the ``swarm.graph_compiler`` record plus ``provenance``
    (and top-level ``uplift_session_id``) citing the uplift session +
    graph id the schedule came from."""
    envelope = extract_uplift(session_doc)
    record = compile_graph({"graph_id": envelope["graph_id"], "nodes": envelope["nodes"]}, origin="ultrathink")
    record["provenance"] = _provenance(envelope)
    record["uplift_session_id"] = envelope["session_id"]
    return record


def build_plan_record(
    session_doc: Any,
    *,
    correlation_id: str,
    brief: str = "",
    pattern: str = "ultrathink",
    risk_class: str = "medium",
) -> dict[str, Any]:
    """The ``.swarm/plans/<correlation_id>.json`` record for an uplift:
    the orch_plan plan shape (``correlation_id`` / ``pattern`` /
    ``risk_class`` / ``brief`` / ``tasks``) plus the v1 contract stamp
    and the uplift provenance citation."""
    envelope = extract_uplift(session_doc)
    compilation = compile_uplift(session_doc)
    tasks = [
        {"task_id": node["id"], "depends_on": list(node["depends_on"]), "title": node.get("title")}
        for node in envelope["nodes"]
    ]
    return {
        "contract": PLAN_SCHEMA,
        "contract_version": CONTRACT_VERSION,
        "correlation_id": correlation_id,
        "pattern": pattern,
        "risk_class": risk_class,
        "brief": brief,
        "provenance": _provenance(envelope),
        "compilation": compilation,
        "tasks": tasks,
    }


def write_plan_record(root: str | Path, record: dict[str, Any]) -> Path:
    """Validate then write a plan record under the ``.swarm/``
    convention (``<swarm_dir>/plans/<correlation_id>.json``)."""
    errors = validate_plan_record(record)
    if errors:
        raise SwarmError(ErrorCode.E_CONTRACT, f"plan record violates {PLAN_SCHEMA}: {'; '.join(errors)}")
    plans = swarm_dir(root, create=True) / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    path = plans / f"{record['correlation_id']}.json"
    atomic_file.write_text_atomic(path, json.dumps(record, indent=2))
    return path


def build_artifact_record(
    *,
    sha: str,
    correlation_id: str,
    producer: str,
    timestamp: str,
    branch: str | None = None,
    task_id: str | None = None,
    tree_digest: str | None = None,
    kind: str = "build.artifact",
) -> dict[str, Any]:
    """A ``.swarm/artifacts/<sha>.json`` record (the shape found in
    real trees, e.g. claude-ultrathink's) stamped with the v1 contract."""
    record: dict[str, Any] = {
        "contract": ARTIFACT_SCHEMA,
        "contract_version": CONTRACT_VERSION,
        "kind": kind,
        "sha": sha,
        "correlation_id": correlation_id,
        "producer": producer,
        "timestamp": timestamp,
    }
    if branch is not None:
        record["branch"] = branch
    if task_id is not None:
        record["task_id"] = task_id
    if tree_digest is not None:
        record["tree_digest"] = tree_digest
    return record


def write_artifact_record(root: str | Path, record: dict[str, Any]) -> Path:
    """Validate then write an artefact record under the ``.swarm/``
    convention (``<swarm_dir>/artifacts/<sha>.json``)."""
    errors = validate_artifact_record(record)
    if errors:
        raise SwarmError(ErrorCode.E_CONTRACT, f"artifact record violates {ARTIFACT_SCHEMA}: {'; '.join(errors)}")
    artifacts = swarm_dir(root, create=True) / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    path = artifacts / f"{record['sha']}.json"
    atomic_file.write_text_atomic(path, json.dumps(record, indent=2))
    return path


def validate_uplift_envelope(envelope: Any) -> list[str]:
    return validate(envelope, load_schema(UPLIFT_SCHEMA))


def validate_plan_record(record: Any) -> list[str]:
    return validate(record, load_schema(PLAN_SCHEMA))


def validate_artifact_record(record: Any) -> list[str]:
    return validate(record, load_schema(ARTIFACT_SCHEMA))
