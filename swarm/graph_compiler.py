"""The stack's shared DAG compiler (SW-2).

One validate + schedule code path for every graph document the stack
hands Swarm, whatever project authored it:

- **Swarm native** — a list of task dicts (``id`` / ``depends_on``),
  the shape ``scripts/orch_plan.py`` plans from;
- **Ultrathink uplift graphs** — a document with ``nodes`` (deps under
  ``depends_on``, ``deps``, ``after`` or ``dependencies``);
- **GSD PLAN.md** — step ids from ``swarm.gsd_bind.parse_steps``,
  chained in document order (GSD plans execute in order), with an
  explicitly-marked stated-dependency layer on top (see below).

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
builds on it). Since U7 it also carries ``phases``: a verdict-bearing
phase graph compiled from the nodes (see
:data:`NODE_KIND_TO_PHASE_KIND`; an unmapped Ultrathink ``kind``
refuses with ``graph-unknown-node-kind``, never a silent drop).

Stated dependencies (PLAN.md only): a step section may declare explicit
deps on one marker line per reference set. A marker line is a body line
of the step's own section that, after stripping leading whitespace and
one optional list/quote/number prefix (``-``, ``*``, ``>``, ``1.``) plus
an optional task-list box (``[ ]``/``[x]``), *starts with* one of the
markers ``after`` | ``depends on`` | ``depends_on`` | ``dependencies`` |
``deps`` | ``dep`` (case-insensitive), optionally followed by ``:``/``=``.
The remainder of the line lists step ids separated by commas, semicolons
or whitespace; the words ``and``/``or``/``&``/``+``/``with`` and a leading
``step``/``task``/``unit``/``phase``/``wave`` word are connectors, not
ids. A step whose section states ≥1 resolvable dep uses exactly those
deps — the stated edges REPLACE the chain default for that step only;
steps stating nothing keep the chain edge (each step depends on the
previous one). A stated ref naming no known step is never guessed: it
joins the typed ambiguity report and compilation REFUSES with
``graph-ambiguity: ...`` (steps and unknown refs named, HTIL-shaped for
plan-time resolution). Criteria capture: per-step acceptance lines —
task-list bullets and ``AC:``/``Acceptance:``/``Criteria:``/
``Criterion:``/``Done when:``/``Definition of done:`` lines — land in
``record["criteria"][step]`` as ``{"text", "gates"}``; gate refs are
``gate:<name>`` mentions plus bare ``A08``/``A09``/``A10``/``A12``/
``QA``/``REV``/``SEC``/``REL`` tokens found in the step section.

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
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from .errors import ErrorCode, SwarmError
from .graph_intake import schedule_waves, validate_graph
from .gsd_bind import _HEADING_RE, _NUMBERED_HEADING_RE, _step_id_from_heading, parse_steps
from .scheduler_ports import PhaseVerdict, WorkflowStage

__all__ = [
    "COMPILER_VERSION",
    "NODE_KIND_TO_PHASE_KIND",
    "compile_graph",
    "compile_plan_md",
    "parse_stated_dependencies",
    "parse_step_criteria",
]

# "2": the record schema gained ``phases`` and ``digest_v2`` (which
# binds graph_id, origin, waves and phases). The cited ``digest`` field
# deliberately KEEPS the v1 formula (id + depends_on only), so digests
# in existing plan records / SW-3 corpus citations still recompute
# under verifiers that assume the prior formula and never dispatch on
# compiler_version. New verifiers that need tamper-evidence over
# graph_id/origin/waves/phases use ``digest_v2``.
COMPILER_VERSION = "2"

_DEP_KEYS = ("depends_on", "deps", "after", "dependencies")

#: Ultrathink node-kind -> phase-kind (U7). The seven kinds are the stack's
#: authoritative set (`scripts/orch_from_graph.py` kind map; pinned fixtures
#: under ``tests/fixtures/graph/``). Values are ``WorkflowStage`` values —
#: the same enum ``swarm.fsm_map`` loads — so a compiled phase's kind is a
#: workflow stage, never a parallel vocabulary. The mapping lives here
#: because this compiler is the document-compile path that names Ultrathink
#: uplift documents as an input; ``fsm_map`` owns the cross-FSM table and
#: ``orch_from_graph`` maps kinds to agents, different jobs.
NODE_KIND_TO_PHASE_KIND: dict[str, str] = {
    "understand": WorkflowStage.DISCUSSING.value,
    "compare": WorkflowStage.DISCUSSING.value,
    "decompose": WorkflowStage.PLANNING.value,
    "generate": WorkflowStage.EXECUTING.value,
    "refine": WorkflowStage.EXECUTING.value,
    "critique": WorkflowStage.VERIFICATION.value,
    "synthesize": WorkflowStage.PLANNED.value,
}

#: Phase-kind of a kindless node (existing native/Realm inputs): the
#: not-yet-discussed stage, with ``kind=None`` preserved on the phase.
_KINDLESS_PHASE_KIND = WorkflowStage.UNDISCUSSED.value

#: Verdicts a compiled phase may receive — ``PhaseVerdict`` values in enum
#: order (the same values the loop-contract ``phase.*`` guards name).
_ALLOWED_VERDICTS: tuple[str, ...] = tuple(v.value for v in PhaseVerdict)


def _bad_shape(why: str) -> SwarmError:
    return SwarmError(ErrorCode.E_INPUT, f"graph-bad-shape: {why}")


def _node_id(node: Any) -> str:
    if not isinstance(node, Mapping):
        raise _bad_shape(f"node is not a mapping: {node!r}")
    raw = node.get("id") or node.get("node_id") or node.get("step_id")
    if raw is None or not str(raw).strip():
        raise _bad_shape(f"node names no id: {node!r}")
    return str(raw)


def _node_deps(node: Mapping[str, Any]) -> list[str]:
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


def _materialise_tasks(nodes: Any, *, allow_lazy: bool = False) -> list[dict[str, Any]]:
    """One shape gate for both paths: a list/tuple of mappings.

    The document path requires a list/tuple (as before); the native path
    (``allow_lazy``) also accepts a one-shot iterator/generator,
    materialising it once, preserving the pre-existing pass-through
    contract with ``validate_graph`` for lazy callers. Everything else
    — str/bytes/bytearray/memoryview, a Mapping (which would otherwise
    iterate its keys), sets/frozensets and arbitrary iterables, and
    other Sequences such as ``range`` — refuses type-named with
    ``graph-bad-shape`` before ``validate_graph`` (and before
    ``_node_kinds``/``_phase_graph`` can silently skip an item), so the
    native and document paths share one contract.
    """
    if isinstance(nodes, Mapping) or isinstance(nodes, (str, bytes, bytearray, memoryview)):
        raise _bad_shape(f"graph tasks must be a list, got {type(nodes).__name__}")
    if not isinstance(nodes, (list, tuple)) and not (allow_lazy and isinstance(nodes, Iterator)):
        raise _bad_shape(f"graph tasks must be a list, got {type(nodes).__name__}")
    out: list[dict[str, Any]] = []
    for node in nodes:
        if not isinstance(node, Mapping):
            raise _bad_shape(f"node is not a mapping: {node!r}")
        out.append(dict(node))
    return out


def _normalise_document_nodes(nodes: Any) -> list[dict[str, Any]]:
    """Normalise a *document's* node list to native task dicts."""
    out: list[dict[str, Any]] = []
    for node in _materialise_tasks(nodes):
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


def _canon_digest(body: Any) -> str:
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _digest_v1(view: list[dict[str, Any]]) -> str:
    """The cited ``digest``: the v1 formula (id + depends_on only).

    Kept byte-identical to the pre-phases compiler so plan records /
    corpus citations recorded under v1 still recompute for verifiers
    that never look at ``compiler_version``: the legacy digest hashed
    the top-level list ``[{"id": ..., "depends_on": ...}, ...]`` (not
    a ``{"nodes": [...]}`` mapping), in view order, with deps
    ``sorted()`` exactly as the old ``_digest`` did
    (``sorted(t["depends_on"])``) — ``_native_view`` has already
    ``str()``-coerced ids/deps, so they are hashed as-is here.
    """
    return _canon_digest([
        {"id": task["id"], "depends_on": sorted(task["depends_on"])}
        for task in view
    ])


def _digest(
    view: list[dict[str, Any]],
    phases: list[dict[str, Any]],
    waves: list[list[str]],
    *,
    graph_id: str | None = None,
    origin: str = "swarm",
) -> str:
    """The v2 full binding (``digest_v2``): graph_id/origin, the
    canonical view, wave grouping/order, and every emitted phase field.

    Phase lookup is keyed by ``str(id)`` on BOTH sides (view ids come
    from ``_native_view``, which already coerces with ``str()``; phase
    ids from ``_phase_graph`` over schedule_waves output, likewise
    ``str()``-coerced by graph_intake's ``_tid``), so coerced int ids
    cannot miss. A view id with no emitted phase, or a duplicate phase
    id, REFUSES with ``graph-bad-shape`` instead of falling back to
    kindless values or binding only the first copy: ``_digest`` is
    called directly in tests and by any future verifier, and a silent
    fallback would let tampering that removes a step's phase still
    yield a computable digest misrepresenting the node as kindless.
    On the compile path this is unreachable — ``validate_graph``
    refuses duplicate coerced ids and ``_phase_graph`` emits one phase
    per scheduled id.
    """
    phases_by_id: dict[str, dict[str, Any]] = {}
    for phase in phases:
        pid = str(phase["id"])
        if pid in phases_by_id:
            raise _bad_shape(f"duplicate phase id: {pid}")
        phases_by_id[pid] = phase
    nodes: list[dict[str, Any]] = []
    for task in view:
        phase_row = phases_by_id.get(str(task["id"]))
        if phase_row is None:
            raise _bad_shape(f"view node {task['id']!r} has no phase")
        nodes.append({
            "id": str(task["id"]),
            "depends_on": sorted(str(d) for d in task["depends_on"]),
            "kind": phase_row["kind"],
            "phase_kind": phase_row["phase_kind"],
        })
    body = {
        "graph_id": graph_id,
        "origin": origin,
        "nodes": nodes,
        "waves": waves,
        "phases": [
            {
                "id": phase["id"],
                "kind": phase["kind"],
                "phase_kind": phase["phase_kind"],
                "depends_on": sorted(phase["depends_on"]),
                "verdict": phase["verdict"],
                "allowed_verdicts": list(phase["allowed_verdicts"]),
            }
            for phase in phases
        ],
    }
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _node_kinds(tasks: list[dict[str, Any]]) -> dict[str, str | None]:
    """Node id -> Ultrathink kind (or None when kindless), refusing loudly.

    A present, non-None ``kind`` that is not in
    :data:`NODE_KIND_TO_PHASE_KIND` (including non-string/blank values)
    refuses with ``graph-unknown-node-kind`` — never a silent drop.
    Non-mapping tasks refuse with ``graph-bad-shape`` (never skipped).
    Kinds are keyed ONLY by the scheduled wave id
    ``str(task.get("id"))`` (graph_intake's ``_tid``, the oracle
    view/wave keying preserved for parity) — the one key
    ``_phase_graph`` looks up, since it emits phases from those ids.
    The resolved ``id``/``node_id``/``step_id`` is kept only for the
    unknown-kind error message, never as a second dict key: aliasing
    both keys let two ``node_id``-only tasks (both scheduled as
    ``"None"``) collide on the wave key and overwrite each other's
    kind order-dependently. A duplicate wave id here therefore
    refuses with ``graph-bad-shape`` instead of silently keeping the
    last kind (on the compile path ``validate_graph`` already refuses
    it as ``graph-duplicate-id``).
    """
    kinds: dict[str, str | None] = {}
    for task in tasks:
        if not isinstance(task, Mapping):
            raise _bad_shape(f"node is not a mapping: {task!r}")
        raw_id = task.get("id") or task.get("node_id") or task.get("step_id")
        node_id = str(raw_id) if raw_id else str(task.get("id"))
        wave_id = str(task.get("id"))
        raw = task.get("kind")
        if raw is None:
            kind: str | None = None
        elif isinstance(raw, str) and raw in NODE_KIND_TO_PHASE_KIND:
            kind = raw
        else:
            mapped = ", ".join(sorted(NODE_KIND_TO_PHASE_KIND))
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"graph-unknown-node-kind: node {node_id} kind {raw!r} is not a "
                f"mapped Ultrathink node-kind (mapped: {mapped}; name a mapped "
                f"kind or drop 'kind' — no phase was guessed)",
            )
        if wave_id in kinds:
            raise _bad_shape(f"duplicate scheduled id: {wave_id} (node {node_id})")
        kinds[wave_id] = kind
    return kinds


def _phase_graph(
    view: list[dict[str, Any]],
    waves: list[list[str]],
    kinds: dict[str, str | None],
) -> list[dict[str, Any]]:
    """Verdict-bearing phases in flattened wave order (deterministic).

    Deps come from the canonical ``view`` — the same ``depends_on``
    representation ``validate_graph``/``schedule_waves`` scheduled and
    the digest covers — never re-derived per task, so a phase's
    ``depends_on`` cannot diverge from wave order. Each phase carries
    its node kind, the mapped phase-kind (a ``WorkflowStage`` value;
    ``undiscussed`` when kindless), sorted unique deps, and a verdict
    slot starting at ``unverified`` with every ``PhaseVerdict`` allowed.
    """
    deps_by_id = {
        str(task["id"]): sorted({str(d) for d in task["depends_on"]}) for task in view
    }
    phases: list[dict[str, Any]] = []
    for wave in waves:
        for node_id in wave:
            # ``kinds`` is keyed by ``str(task.get("id"))`` and wave ids
            # by graph_intake's identical ``str()`` coercion, so this
            # lookup cannot miss on int/duplicate-coerced ids (duplicates
            # already refused by validate_graph). Default kindless
            # rather than refuse if the two ever diverge.
            kind = kinds.get(str(node_id))
            phases.append({
                "id": node_id,
                "kind": kind,
                "phase_kind": NODE_KIND_TO_PHASE_KIND[kind] if kind else _KINDLESS_PHASE_KIND,
                "depends_on": deps_by_id.get(node_id, []),
                "verdict": PhaseVerdict.UNVERIFIED.value,
                "allowed_verdicts": list(_ALLOWED_VERDICTS),
            })
    return phases


_STATED_DEP_RE = re.compile(
    r"^(?:depends\s+on|depends_on|dependencies|deps|dep|after)"
    r"\b\s*[:=,]?\s*(?P<refs>.*)$",
    re.IGNORECASE,
)

_PREFIX_STRIP_RE = re.compile(r"^(?:>\s*)?(?:[-*+]\s*)?(?:\[[ xX]\]\s*)?(?:\d+[.)]\s*)?")

_CONNECTORS = {"and", "or", "&", "+", "with", "plus"}
_ROLE_WORDS = {"step", "steps", "task", "tasks", "unit", "units", "phase", "phases", "wave", "waves"}

_CRITERION_RE = re.compile(
    r"^(?:AC\s*[:\-]|AC-\d|acceptance\b|criteri(?:on|a)\b|done\s+when\b|definition\s+of\s+done\b)",
    re.IGNORECASE,
)
_TASK_BOX_RE = re.compile(r"^(?:[-*+]\s*)?\[[ xX]\]\s*\S")
_GATE_NAME_RE = re.compile(r"\bgates?\s*[:=]\s*(?P<name>[A-Za-z0-9._-]+)", re.IGNORECASE)
_GATE_TOKEN_RE = re.compile(r"\b(A08|A09|A10|A12|QA|REV|SEC|REL)\b", re.IGNORECASE)


def _step_sections(plan_text: str, steps: list[str]) -> list[tuple[str, list[str]]]:
    """Body lines per step: text after the step's heading up to the next step heading."""
    lines = plan_text.splitlines()
    bounds: list[tuple[int, str]] = []
    claimed: set[str] = set()
    for i, line in enumerate(lines):
        match = _HEADING_RE.match(line)
        if match is None:
            continue
        sid = _step_id_from_heading(match.group(1))
        if sid is not None and sid in steps and sid not in claimed:
            claimed.add(sid)
            bounds.append((i, sid))
    if not bounds:
        for i, line in enumerate(lines):
            match = _NUMBERED_HEADING_RE.match(line)
            if match is not None and match.group(1) in steps and match.group(1) not in claimed:
                claimed.add(match.group(1))
                bounds.append((i, match.group(1)))
    bounds.sort(key=lambda bound: bound[0])
    bodies: dict[str, list[str]] = {}
    for k, (idx, sid) in enumerate(bounds):
        end = bounds[k + 1][0] if k + 1 < len(bounds) else len(lines)
        bodies[sid] = lines[idx + 1 : end]
    return [(step, bodies.get(step, [])) for step in steps]


def _split_refs(refs_text: str) -> list[str]:
    """Candidate step ids from a marker remainder: comma/semicolon/space split."""
    out: list[str] = []
    for chunk in re.split(r"[;,]", refs_text):
        for tok in chunk.split():
            cand = tok.strip("\"'`.,:;()[]")
            if not cand:
                continue
            lowered = cand.lower()
            if lowered in _CONNECTORS or lowered in _ROLE_WORDS:
                continue
            out.append(cand)
    return out


def parse_stated_dependencies(
    plan_text: str, steps: list[str] | None = None
) -> tuple[dict[str, list[str]], list[dict[str, str]]]:
    """Explicit per-step deps plus unresolvable refs (never guessed).

    Returns ``(stated, ambiguities)``: ``stated`` maps a step to its
    resolved deps in document order; ``ambiguities`` holds one
    ``{"step", "ref", "line"}`` row per stated ref naming no known
    step. Marker lines that name no candidate at all state nothing.
    """
    known = list(steps) if steps is not None else parse_steps(plan_text)
    stated: dict[str, list[str]] = {}
    ambiguities: list[dict[str, str]] = []
    for sid, body in _step_sections(plan_text, known):
        deps: list[str] = []
        for raw in body:
            rest = _PREFIX_STRIP_RE.sub("", raw).strip()
            if not rest:
                continue
            match = _STATED_DEP_RE.match(rest)
            if match is None:
                continue
            refs_text = match.group("refs").strip()
            if not refs_text:
                continue
            for cand in _split_refs(refs_text):
                if cand in known:
                    if cand not in deps:
                        deps.append(cand)
                else:
                    ambiguities.append({"step": sid, "ref": cand, "line": raw.strip()})
        if deps:
            stated[sid] = deps
    return stated, ambiguities


def _ambiguity_message(ambiguities: list[dict[str, str]]) -> str:
    detail = "; ".join(f"{item['step']} names unknown {item['ref']}" for item in ambiguities)
    noun = "dependency" if len(ambiguities) == 1 else "dependencies"
    return (
        f"graph-ambiguity: {len(ambiguities)} unresolvable stated {noun} "
        f"({detail}; HTIL: name an existing step id or drop the marker line "
        f"— no edge was guessed)"
    )


def parse_step_criteria(
    plan_text: str, steps: list[str] | None = None
) -> dict[str, dict[str, Any]]:
    """Per-step acceptance text plus gate refs (every known step present)."""
    known = list(steps) if steps is not None else parse_steps(plan_text)
    out: dict[str, dict[str, Any]] = {}
    for sid, body in _step_sections(plan_text, known):
        criteria: list[str] = []
        for raw in body:
            stripped = raw.strip()
            if not stripped:
                continue
            if _TASK_BOX_RE.match(stripped):
                criteria.append(re.sub(r"^(?:[-*+]\s*)?\[[ xX]\]\s*", "", stripped))
                continue
            plain = _PREFIX_STRIP_RE.sub("", raw).strip()
            if plain and _CRITERION_RE.match(plain):
                criteria.append(plain)
        gates: set[str] = set()
        for raw in body:
            for found in _GATE_NAME_RE.finditer(raw):
                gates.add(found.group("name"))
            for found in _GATE_TOKEN_RE.finditer(raw):
                gates.add(found.group(1).upper())
        out[sid] = {"text": "\n".join(criteria), "gates": sorted(gates)}
    return out


def compile_graph(source: Any, *, origin: str = "swarm") -> dict[str, Any]:
    """Validate + schedule one graph document; return the compilation record.

    ``source`` is a task list, a ``{"tasks": [...]}`` document, or a
    ``{"nodes": [...]}`` document. Refusals are the typed
    ``SwarmError(E_INPUT)`` of ``swarm.graph_intake`` (plus
    ``graph-bad-shape`` for malformed documents and
    ``graph-unknown-node-kind`` for an unmapped Ultrathink ``kind``) —
    never a partial schedule.

    The record also carries ``phases`` (U7): one verdict-bearing phase
    per node in flattened wave order — node kind, mapped phase-kind
    (:data:`NODE_KIND_TO_PHASE_KIND`), sorted deps, and a verdict slot
    starting ``unverified`` over every ``PhaseVerdict``. Kindless nodes
    compile exactly as before with ``phase_kind="undiscussed"``.
    """
    graph_id: Any = None
    if isinstance(source, Mapping):
        graph_id = source.get("graph_id") or source.get("id")
        if "tasks" in source:
            nodes = source["tasks"]
        elif "nodes" in source:
            nodes = source["nodes"]
        else:
            raise _bad_shape("document carries neither 'tasks' nor 'nodes'")
        tasks = _normalise_document_nodes(nodes)
    else:
        tasks = _materialise_tasks(source, allow_lazy=True)
    validate_graph(tasks)
    kinds = _node_kinds(tasks)
    waves = schedule_waves(tasks)
    view = _native_view(tasks)
    phases = _phase_graph(view, waves, kinds)
    graph_id_str = str(graph_id) if graph_id is not None else None
    return {
        "compiler": "swarm.graph_compiler",
        "compiler_version": COMPILER_VERSION,
        "origin": origin,
        "graph_id": graph_id_str,
        "nodes": [t["id"] for t in view],
        "waves": waves,
        "digest": _digest_v1(view),
        "digest_v2": _digest(view, phases, waves, graph_id=graph_id_str, origin=origin),
        "phases": phases,
    }


def compile_plan_md(plan: str | Path, *, origin: str = "gsd") -> dict[str, Any]:
    """Compile a GSD PLAN.md into the same record :func:`compile_graph`
    returns. Step ids come from ``swarm.gsd_bind.parse_steps`` and the
    steps form a chain — each step depends on the previous one —
    because a GSD plan's steps execute in document order; that chain
    is the default and is unchanged. A step section may additionally
    state explicit deps on marker lines (``after`` | ``depends on`` |
    ``depends_on`` | ``dependencies`` | ``deps`` | ``dep``): resolved
    refs REPLACE the chain edge for that step only. A stated ref
    naming no known step refuses with ``graph-ambiguity: ...`` naming
    the step and the unknown ref (HTIL-shaped, never a guessed edge).
    Per-step acceptance lines and gate refs land in
    ``record["criteria"]``; ``record["stated_deps"]`` pins the stated
    edges (``{}`` when the plan states none)."""
    text = Path(plan).read_text(encoding="utf-8") if isinstance(plan, Path) else plan
    steps = parse_steps(text)
    if not steps:
        raise _bad_shape("PLAN.md names no steps")
    stated, ambiguities = parse_stated_dependencies(text, steps)
    if ambiguities:
        raise SwarmError(ErrorCode.E_INPUT, _ambiguity_message(ambiguities))
    tasks = []
    for i, step in enumerate(steps):
        if step in stated:
            deps = list(stated[step])
        else:
            deps = [steps[i - 1]] if i > 0 else []
        tasks.append({"id": step, "depends_on": deps})
    record = compile_graph(tasks, origin=origin)
    record["graph_id"] = record["graph_id"] or f"plan:{record['digest'][:12]}"
    record["stated_deps"] = stated
    record["criteria"] = parse_step_criteria(text, steps)
    return record
