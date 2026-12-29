"""SP-5 Realm profile: a Realm specialisation over nested graphs.

A `RealmProfile` runs one sandboxed lifecycle — placement (capacity-gated,
fail-closed), lane attach/view over schedulable node types, joint checkpoint
pairs a rework loop rolls back to, and close with a ledger/anchor run proof —
as a single ordered trace.

Seam law: Realm is reached only via MCP/CLI. This profile invents no direct
Realm client; it consumes the host/stub lane pattern already in
:mod:`swarm.realm` (`Resolver` with an injectable transport, and an injectable
status transport). Capacity is read from an injectable provider — no fabric
capacity surface exists in this checkout (`swarm.fabric` has frontier/claim,
not capacity), so the provider is a named seam, and its absence fails closed.

Honest limits: a live end-to-end proof needs a Realm daemon plus podman /
OpenShell on the UAT host. The contract is proven with injectable doubles;
the live proof is UAT, not a claim. The local `anchor_position`
computation has landed as a dry-run slice (U28): by default
:meth:`RealmProfile.close` still probes `request_anchor` and carries a
`pending` anchor while the live surface is unlanded, never a fabricated
root; the computed dry-run root is available via an injected `anchor_fn`.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Mapping

from swarm import anchor_proof, checkpoints, ledger_proof, loop_trace, nested_graphs, realm
from swarm.errors import ErrorCode, SwarmError

#: Profile states, in lifecycle order.
PLACEMENT_CHECKED = "PLACEMENT_CHECKED"
LANE_ATTACHED = "LANE_ATTACHED"
LANE_VIEWING = "LANE_VIEWING"
CHECKPOINT_PAIRED = "CHECKPOINT_PAIRED"
ROLLBACK_EXECUTED = "ROLLBACK_EXECUTED"
PROOF_ANCHORED = "PROOF_ANCHORED"
#: Honest non-state for a close whose live anchor surface has not landed yet.
PROOF_PENDING = "PROOF_PENDING"

#: Schedulable node types in the child graph. Desktop and Machine lanes are
#: first-class schedulable node types, not special cases.
NODE_TYPES = frozenset({"sandbox", "desktop", "machine"})

#: Capacity record missing (no provider, None reply, or malformed record).
MISSING_CAPACITY = "capacity record missing (no fabric capacity surface; inject a provider)"

#: Capacity provider: return the lane's capacity record mapping, or None.
CapacityProvider = Callable[[], Mapping[str, Any] | None]
#: Anchor callable: (correlation_id, events) -> anchor record (request_anchor shape).
AnchorFn = Callable[[str, list[Mapping[str, Any]]], Mapping[str, Any]]
#: Ledger verify callable: (events) -> verify verdict mapping.
VerifyFn = Callable[[list[Mapping[str, Any]]], Mapping[str, Any]]


def _capacity_figures(record: Any) -> tuple[int | None, int | None]:
    """(total, used) from a capacity record, tolerating the landed key spellings."""
    if not isinstance(record, Mapping):
        return None, None

    def _num(*keys: str) -> int | None:
        return next(
            (
                value
                for value in map(record.get, keys)
                if isinstance(value, int) and not isinstance(value, bool)
            ),
            None,
        )

    return _num("total", "capacity"), _num("used", "reserved", "allocated")


class RealmProfile:
    """One sandboxed Realm lifecycle with a single ordered trace.

    ``capacity_provider`` / ``realm_transport`` / ``status_transport`` /
    ``anchor_fn`` / ``verify_fn`` are the injectable seams; the defaults are
    the landed fabric/Realm/ledger/anchor surfaces. ``store`` is an optional
    TaskStore-like handle threaded to :func:`swarm.checkpoints` (no direct
    store client lives here). ``clock`` defaults to :func:`time.time`.
    """

    def __init__(
        self,
        *,
        correlation_id: str,
        node_id: str,
        capacity_provider: CapacityProvider | None = None,
        realm_transport: realm.Transport | None = None,
        status_transport: realm.StatusTransport | None = None,
        anchor_fn: AnchorFn | None = None,
        verify_fn: VerifyFn | None = None,
        store: Any | None = None,
        clock: Callable[[], float] | None = None,
        parent_graph_id: str | None = None,
    ) -> None:
        if not isinstance(correlation_id, str) or not correlation_id.strip():
            raise SwarmError(ErrorCode.E_INPUT, "RealmProfile: correlation_id must be a non-empty string")
        if not isinstance(node_id, str) or not node_id.strip():
            raise SwarmError(ErrorCode.E_INPUT, "RealmProfile: node_id must be a non-empty string")
        self.correlation_id = correlation_id.strip()
        self.node_id = node_id.strip()
        self._capacity_provider = capacity_provider
        self._realm_transport = realm_transport
        self._status_transport = status_transport
        self._anchor_fn = anchor_fn
        self._verify_fn = verify_fn
        self._store = store
        self._clock = clock or time.time
        self.parent_graph_id = parent_graph_id
        self.events: list[dict[str, Any]] = []
        self.placed: list[dict[str, str]] = []
        self.binding_record: dict[str, Any] | None = None
        self.child_graph_id: str | None = None
        self.snapshot: dict[str, Any] = {}
        self.checkpoint_pair: dict[str, Any] | None = None
        self._checkpoint_snapshot: dict[str, Any] | None = None
        self.proof: dict[str, Any] | None = None

    @property
    def trace(self) -> list[dict[str, Any]]:
        """The single lifecycle trace (placed, looped back, closed — one list)."""
        return list(self.events)

    def _emit(self, state: str, **fields: Any) -> dict[str, Any]:
        event: dict[str, Any] = {
            "state": state,
            "at": self._clock(),
            "correlation_id": self.correlation_id,
            "node_id": self.node_id,
            "seq": len(self.events),
        }
        event.update(fields)
        self.events.append(event)
        return event

    def _check_capacity(self) -> dict[str, Any]:
        """Read the capacity record; fail closed without one, refuse over-subscription."""
        record = self._capacity_provider() if self._capacity_provider is not None else None
        total, used = _capacity_figures(record)
        if record is None or total is None or used is None:
            raise SwarmError(ErrorCode.E_DEP, f"PLACEMENT_REFUSED: {MISSING_CAPACITY}",
                             property="realm", reason="capacity-missing")
        if used >= total:
            raise SwarmError(ErrorCode.E_CAPACITY,
                             f"PLACEMENT_REFUSED: lane over capacity (used={used} total={total}); never over-subscribe",
                             property="realm", total=total, used=used)
        return {"capacity_total": total, "capacity_used": used}

    def place(self, nodes: list[Mapping[str, Any]], *, requirement: realm.SandboxRequirement | None = None) -> dict[str, Any]:
        """Place the lifecycle: capacity check, sandbox resolve, child graph.

        Fails closed before any state is recorded when the capacity record is
        missing or the lane is full. ``nodes`` carry ``node_id`` and
        ``node_type`` (a schedulable type in :data:`NODE_TYPES`).
        """
        capacity = self._check_capacity()

        def placement(node: Mapping[str, Any]) -> dict[str, str]:
            nid = node.get("node_id") if isinstance(node, Mapping) else None
            ntype = node.get("node_type") if isinstance(node, Mapping) else None
            if not isinstance(nid, str) or not nid.strip():
                raise SwarmError(ErrorCode.E_INPUT, "place: every node needs a non-empty node_id")
            if ntype not in NODE_TYPES:
                raise SwarmError(ErrorCode.E_INPUT,
                                 f"place: node_type {ntype!r} is not schedulable (want one of {sorted(NODE_TYPES)})",
                                 node_id=nid)
            return {"node_id": nid.strip(), "node_type": str(ntype)}

        placed = [placement(node) for node in nodes or []]
        if not placed:
            raise SwarmError(ErrorCode.E_INPUT, "place: at least one node is required")
        requirement = requirement or realm.SandboxRequirement(project=self.node_id)
        binding = realm.Resolver(self._realm_transport).resolve(requirement)
        child_state: str | None = None
        if self._status_transport is not None:
            poll = realm.poll_lane_state(binding.sandbox_id, status_transport=self._status_transport)
            child_state = poll.get("realm_state") if isinstance(poll, Mapping) else None
        self.placed = placed
        self.binding_record = nested_graphs.child_binding_record(
            binding, parent_graph_id=self.parent_graph_id,
            parent_correlation_id=self.correlation_id, child_state=child_state)
        self.child_graph_id = self.binding_record["child_graph_id"]
        return self._emit(PLACEMENT_CHECKED, nodes=[dict(n) for n in placed],
                          child_graph_id=self.child_graph_id, **capacity)

    def _node(self, node_id: str) -> dict[str, str]:
        hit = next((node for node in self.placed if node["node_id"] == node_id), None)
        if hit is not None:
            return hit
        raise SwarmError(ErrorCode.E_INPUT, f"lane node {node_id!r} is not placed in this child graph",
                         child_graph_id=self.child_graph_id)

    def attach(self, node_id: str) -> dict[str, Any]:
        """Attach a placed lane node -> ``LANE_ATTACHED`` in the child graph."""
        node = self._node(node_id)
        return self._emit(LANE_ATTACHED, child_graph_id=self.child_graph_id, **node)

    def view(self, node_id: str) -> dict[str, Any]:
        """View a placed lane node -> ``LANE_VIEWING`` in the child graph."""
        node = self._node(node_id)
        return self._emit(LANE_VIEWING, child_graph_id=self.child_graph_id, **node)

    def checkpoint(self, swarm_checkpoint: str, substrate_checkpoint: str,
                   snapshot: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Record a joint restore pair -> ``CHECKPOINT_PAIRED``.

        Both halves are required: a swarm checkpoint without its substrate
        counterpart is not a restore point. With ``store`` supplied, the pair
        is persisted through :func:`swarm.checkpoints.record_checkpoint_pair`.
        """
        if not (isinstance(swarm_checkpoint, str) and swarm_checkpoint.strip()):
            raise SwarmError(ErrorCode.E_INPUT, "checkpoint: swarm_checkpoint must be a non-empty string")
        if not (isinstance(substrate_checkpoint, str) and substrate_checkpoint.strip()):
            raise SwarmError(ErrorCode.E_INPUT, "checkpoint: substrate_checkpoint must be a non-empty string (joint pair)")
        this_snapshot = dict(snapshot or {})
        if self._store is not None:
            self.checkpoint_pair = checkpoints.record_checkpoint_pair(
                self._store, self.node_id, swarm_checkpoint.strip(), substrate_checkpoint.strip())
        else:
            self.checkpoint_pair = {"swarm_checkpoint": swarm_checkpoint.strip(),
                                    "substrate_checkpoint": substrate_checkpoint.strip(), "at": self._clock()}
        self._checkpoint_snapshot = dict(this_snapshot)
        self.snapshot = dict(this_snapshot)
        return self._emit(CHECKPOINT_PAIRED, child_graph_id=self.child_graph_id, **self.checkpoint_pair)

    def rollback(self) -> dict[str, Any]:
        """Roll a rework loop back to the checkpoint pair -> ``ROLLBACK_EXECUTED``."""
        if self.checkpoint_pair is None or self._checkpoint_snapshot is None:
            raise SwarmError(ErrorCode.E_INPUT, "rollback: no checkpoint pair recorded for this lifecycle")
        self.snapshot = dict(self._checkpoint_snapshot)
        return self._emit(ROLLBACK_EXECUTED, child_graph_id=self.child_graph_id,
                          swarm_checkpoint=self.checkpoint_pair["swarm_checkpoint"],
                          substrate_checkpoint=self.checkpoint_pair["substrate_checkpoint"])

    def close(self) -> dict[str, Any]:
        """Close the run with a ledger/anchor run proof (Solana-citable refs).

        Ledger verdict via :func:`swarm.ledger_proof.verify`; anchor via
        :func:`swarm.anchor_proof.request_anchor`. When the anchor surface
        answers `anchored`, the close event is `PROOF_ANCHORED` and the
        proof cites its root; otherwise `PROOF_PENDING` — honest, never
        fabricated. Both seams are injectable for tests.
        """
        events: list[Mapping[str, Any]] = [dict(e) for e in self.events]
        verdict = self._verify_fn(events) if self._verify_fn is not None else ledger_proof.verify(events)
        anchor = (self._anchor_fn(self.correlation_id, events) if self._anchor_fn is not None
                  else anchor_proof.request_anchor(self.correlation_id, events=events))
        anchored = isinstance(anchor, Mapping) and anchor.get("status") == anchor_proof.ANCHORED
        proof_refs = [f"ledger:{verdict.get('verdict', 'unknown')}"]
        if anchored:
            proof_refs.append(f"anchor:{anchor.get('root')}")
            proof_refs.append(f"verify_entrypoint:{anchor.get('verify_entrypoint', anchor_proof.ANCHOR_TOOL)}")
        self.proof = {"ledger_verdict": dict(verdict), "anchor": dict(anchor), "proof_refs": proof_refs}
        state = PROOF_ANCHORED if anchored else PROOF_PENDING
        return self._emit(state, child_graph_id=self.child_graph_id, proof_refs=proof_refs,
                          anchor_root=anchor.get("root") if isinstance(anchor, Mapping) else None)

    def five_layer_trace(self) -> list[dict[str, Any]]:
        """This lifecycle's trace in the five-layer loop trace, realm layer fed."""
        return loop_trace.trace_for_node(self.correlation_id, self.node_id, realm=self.trace)
