"""Ultrathink (Graph-of-Thought) profile: uplift-DAG scheduling.

A small, dependency-light, stdlib-only profile. Graph-of-Thought nodes
schedule in dependency order; each node may fan its chain-of-thought
into a *sub-wave* of branches. Two waiting kinds are first-class
states, never blockers for sibling branches:

- ``NODE_WAITING_ON_DECISION`` — a decision answer is still owed;
- ``NODE_WAITING_ON_HTIL`` — an HTIL answer is still owed. The SB-4
  F6 shared bus exists server-side (agent-substrate `htil_ask` /
  `htil_queue` / `htil_answer`); since P-SPE-20 E6, when
  :func:`execute_uplift_dag` is given an ``htil_bus`` client
  (`swarm.htil_bus.HtilBusClient`) the wait is *published* to that
  bus and the trace detail carries the bus record (fingerprint
  included). With no client the wait remains a *local stub*
  recording the `bus_wait` contract's shape — no bus round-trip is
  claimed for that mode. Answer-driven transitions live in
  `swarm.htil_bus.HtilScheduler` (delivery via the E5 wake channel).

Each node that reaches recall gets a :class:`RecallPack` carrying
per-plane provenance, read from :mod:`swarm.embedding_reach`
(F2 dual planes) when that surface is reachable, and an explicit
``local_fallback`` provenance when it is not. The pack holds only
caller-supplied local items — no retrieval is invented.

Exceeding a node's token budget is the ordinary contract transition
``NODE_BUDGET_EXCEEDED_AS_TRANSITION``: it is recorded in the trace
and stops that node, it is never raised as an error, and it never
stops sibling branches.

Pure and fail-open: no store access, no I/O, no keys, no devnet.
Events are exported in the record shape :mod:`swarm.loop_trace`
consumes (``state`` / ``seq`` / ``origin`` / ``at``).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence


class NodeState(str, Enum):
    """The contracted Graph-of-Thought node states."""

    NODE_PLANNED = "NODE_PLANNED"
    NODE_SUBWAVE_FANNED_OUT = "NODE_SUBWAVE_FANNED_OUT"
    NODE_WAITING_ON_DECISION = "NODE_WAITING_ON_DECISION"
    NODE_WAITING_ON_HTIL = "NODE_WAITING_ON_HTIL"
    NODE_RECALLING = "NODE_RECALLING"
    NODE_BUDGET_EXCEEDED_AS_TRANSITION = "NODE_BUDGET_EXCEEDED_AS_TRANSITION"
    NODE_COMPLETED = "NODE_COMPLETED"


#: The seven states above, as plain strings, for contract checks.
STATES: tuple[str, ...] = tuple(s.value for s in NodeState)

#: Wait kinds a node may declare.
WAIT_KINDS: tuple[str, ...] = ("decision", "htil")

#: What an HTIL wait records when no bus client is supplied: the record
#: shape ``swarm.waiting`` explains as ``notes["bus_wait"]``, unpublished.
HTIL_STUB_SB4 = "SB-4 F6 HTIL bus not engaged (no bus client supplied); local stub records bus_wait shape only, no bus round-trip"


def _embedding_reach() -> Any | None:
    """The embedding_reach module, or None when it is unreachable.

    Tried as a package sibling first, then as an absolute import, so
    this file also loads standalone (tests load it by file path).
    """
    try:
        from swarm import embedding_reach as reach

        return reach
    except Exception:  # noqa: BLE001 - fail-open: local fallback provenance
        return None


@dataclass(frozen=True)
class UpliftNode:
    """One Graph-of-Thought node to schedule."""

    node_id: str
    depends_on: tuple[str, ...] = ()
    cot_fan_out: int = 0
    """Chain-of-thought branches to fan out as a sub-wave (0 = none)."""
    token_budget: int | None = None
    """Per-node token budget; None = unbounded."""
    estimated_tokens: int = 0
    """Estimated cost, compared against ``token_budget``."""
    query: str = ""
    """Recall query for the node's recall pack."""
    wait_kind: str | None = None
    """None, ``"decision"`` or ``"htil"``."""
    item_id: str = ""
    """HTIL stub item id (recorded in the bus_wait-shaped detail)."""


@dataclass(frozen=True)
class TraceEvent:
    """One state transition in the uplift trace."""

    seq: int
    node_id: str
    state: NodeState
    detail: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RecallPack:
    """A node's recall pack with per-plane provenance."""

    node_id: str
    query: str
    embedding_plane: str
    """Serving plane, or ``"local-fallback"`` when none is known up."""
    provenance: Mapping[str, Any]
    items: tuple[Any, ...] = ()


@dataclass
class TraceResult:
    """The outcome of :func:`execute_uplift_dag`."""

    events: list[TraceEvent] = field(default_factory=list)
    final_states: dict[str, NodeState] = field(default_factory=dict)
    recall_packs: dict[str, RecallPack] = field(default_factory=dict)
    subwaves: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def states(self) -> list[str]:
        """Every emitted state, in seq order (duplicates kept)."""
        return [e.state.value for e in self.events]

    def events_for(self, node_id: str) -> list[TraceEvent]:
        """Events for one node, in seq order."""
        return [e for e in self.events if e.node_id == node_id]

    def trace_records_for(self, node_id: str) -> list[dict[str, Any]]:
        """Events for one node in the loop_trace record shape."""
        return [
            {
                "state": e.state.value,
                "seq": e.seq,
                "origin": "ultrathink-profile",
                "at": e.detail.get("at"),
                "node_id": e.node_id,
            }
            for e in self.events_for(node_id)
        ]


def build_recall_pack(
    node_id: str,
    query: str,
    local_items: Iterable[Any] = (),
) -> RecallPack:
    """Build a recall pack with per-plane provenance.

    Plane facts come from ``embedding_reach`` when reachable; when
    the surface is absent, or no plane is known up, the pack is
    marked ``local_fallback`` and carries only the caller-supplied
    items. Never raises for a missing surface.
    """
    reach = _embedding_reach()
    plane_states: dict[str, str] = {}
    down: list[str] = []
    serving: str | None = None
    planes: tuple[str, ...] = ()
    if reach is not None:
        try:
            planes = tuple(reach.PLANES)
        except Exception:  # noqa: BLE001 - fail-open
            planes = ()
        try:
            plane_states = dict(reach.plane_states())
        except Exception:  # noqa: BLE001 - fail-open
            plane_states = {}
        try:
            down = list(reach.down_planes())
        except Exception:  # noqa: BLE001 - fail-open
            down = []
        try:
            serving = reach.serving_plane()
        except Exception:  # noqa: BLE001 - fail-open
            serving = None
    local_fallback = serving is None
    per_plane: dict[str, dict[str, Any]] = {
        plane: {
            "state": plane_states.get(plane, "unknown"),
            "serving": plane == serving,
            "down": plane in down,
        }
        for plane in planes
    }
    provenance: dict[str, Any] = {
        "embedding_plane": serving if serving is not None else "local-fallback",
        "source": "embedding_reach" if not local_fallback else "local-fallback",
        "local_fallback": local_fallback,
        "plane_states": dict(plane_states),
        "per_plane": per_plane,
        "down_planes": list(down),
    }
    return RecallPack(
        node_id=node_id,
        query=query,
        embedding_plane=str(provenance["embedding_plane"]),
        provenance=provenance,
        items=tuple(local_items),
    )


def _topological(nodes: Sequence[UpliftNode]) -> list[UpliftNode]:
    """Deps-first order (input order tie-break); ValueError on bad input."""
    by_id: dict[str, UpliftNode] = {}

    def index(node: UpliftNode) -> None:
        if not node.node_id:
            raise ValueError("uplift node with empty node_id")
        if node.node_id in by_id:
            raise ValueError(f"duplicate uplift node {node.node_id!r}")
        if node.wait_kind is not None and node.wait_kind not in WAIT_KINDS:
            raise ValueError(f"node {node.node_id!r}: unknown wait_kind {node.wait_kind!r}")
        by_id[node.node_id] = node

    # Import-free module (loaded standalone), so `map`, not `kernel.each`: these callables raise no StopIteration.
    deque(map(index, nodes), maxlen=0)
    ordered: list[UpliftNode] = []
    done: set[str] = set()

    def deferred(node: UpliftNode) -> bool:
        """Order ``node`` if its dependencies are done; True when it must wait."""
        missing = [d for d in node.depends_on if d not in by_id]
        if missing:
            raise ValueError(f"node {node.node_id!r}: unknown dependency {missing[0]!r}")
        if not all(d in done for d in node.depends_on):
            return True
        ordered.append(node)
        done.add(node.node_id)
        return False

    pending = tuple(nodes)

    def sweep() -> bool:
        """One pass over the waiting nodes; False when none are left."""
        nonlocal pending
        if not pending:
            return False
        waiting = tuple(filter(deferred, pending))
        if len(waiting) == len(pending):
            raise ValueError("uplift DAG has a dependency cycle")
        pending = waiting
        return True

    deque(iter(sweep, False), maxlen=0)
    return ordered


def execute_uplift_dag(
    nodes: Sequence[UpliftNode],
    answers: Mapping[str, Any] | None = None,
    *,
    local_items: Mapping[str, Iterable[Any]] | None = None,
    htil_bus: Any | None = None,
    graph_id: str = "ultrathink-uplift",
) -> TraceResult:
    """Schedule a Graph-of-Thought uplift DAG; never raises for waits/budgets.

    ``answers`` maps node_id → the decision/HTIL answer that unlocks
    that node; a waiting node with no answer stays in its waiting
    state while independent siblings proceed. ``local_items`` maps
    node_id → the local items for its recall pack. ``htil_bus`` (a
    `swarm.htil_bus.HtilBusClient`) publishes each HTIL wait to the
    shared bus under ``graph_id``; the emitted detail then carries
    the publish outcome and the bus_wait record instead of the stub.

    Raises ``ValueError`` only for malformed input (empty/duplicate
    ids, unknown dep/wait_kind, cycle). Budget excess is the ordinary
    ``NODE_BUDGET_EXCEEDED_AS_TRANSITION`` state, not an exception.
    """
    answers = answers or {}
    local_items = local_items or {}
    result = TraceResult()
    seq = 0

    def emit(node_id: str, state: NodeState, detail: Mapping[str, Any] | None = None) -> None:
        nonlocal seq
        result.events.append(TraceEvent(seq=seq, node_id=node_id, state=state, detail=dict(detail or {})))
        result.final_states[node_id] = state
        seq += 1

    def run_node(node: UpliftNode) -> None:
        nid = node.node_id
        emit(nid, NodeState.NODE_PLANNED, {"depends_on": list(node.depends_on)})

        if node.cot_fan_out > 0:
            branches = tuple(f"{nid}:cot-{i}" for i in range(node.cot_fan_out))
            result.subwaves[nid] = branches
            emit(
                nid,
                NodeState.NODE_SUBWAVE_FANNED_OUT,
                {"subwave": f"{nid}:subwave", "branches": list(branches)},
            )

        if node.token_budget is not None and node.estimated_tokens > node.token_budget:
            emit(
                nid,
                NodeState.NODE_BUDGET_EXCEEDED_AS_TRANSITION,
                {
                    "estimated_tokens": node.estimated_tokens,
                    "token_budget": node.token_budget,
                    "contract_transition": True,
                },
            )
            return

        result.recall_packs[nid] = build_recall_pack(
            nid, node.query, local_items.get(nid, ())
        )
        emit(
            nid,
            NodeState.NODE_RECALLING,
            {
                "embedding_plane": result.recall_packs[nid].embedding_plane,
                "provenance": dict(result.recall_packs[nid].provenance),
                "item_count": len(result.recall_packs[nid].items),
            },
        )

        if node.wait_kind is not None:
            if node.wait_kind == "decision":
                emit(nid, NodeState.NODE_WAITING_ON_DECISION, {"wait_kind": "decision"})
            else:
                bus_wait: dict[str, Any] = {
                    "item_id": node.item_id or nid,
                    "project": "ultrathink",
                    "sla_class": "standard",
                }
                detail: dict[str, Any] = {"wait_kind": "htil", "bus_wait": bus_wait}
                if htil_bus is not None:
                    outcome = htil_bus.publish_wait(
                        question_id=node.item_id or nid,
                        project="ultrathink",
                        graph_id=graph_id,
                        node_id=nid,
                        header=f"HTIL answer owed: {nid}",
                        question=node.query or f"An HTIL answer is owed for node {nid}.",
                        sla_class="standard",
                    )
                    detail["stub"] = False
                    detail["publish_status"] = outcome.status
                    if outcome.record:
                        detail["bus_wait"] = dict(outcome.record)
                    else:
                        detail["publish_rule"] = outcome.rule
                else:
                    detail["stub"] = True
                    detail["sb4"] = HTIL_STUB_SB4
                emit(nid, NodeState.NODE_WAITING_ON_HTIL, detail)
            if nid not in answers:
                # Still waiting: leave the state; siblings proceed.
                return
            emit(
                nid,
                NodeState.NODE_COMPLETED,
                {"answer": answers[nid], "answer_source": "caller-supplied"},
            )
            return

        emit(nid, NodeState.NODE_COMPLETED, {})

    deque(map(run_node, _topological(nodes)), maxlen=0)

    return result
