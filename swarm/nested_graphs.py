"""Nested graphs (SW-4): a sandboxed lane's Realm worktree graph as a
child graph of the run graph.

When a lane binds to a Realm sandbox (W3), the sandbox's per-worktree
GraphState machine is a graph in its own right, running *inside* the
parent run's graph: node -> lane -> worktree graph. This module is the
nesting machinery, swarm side:

- :func:`child_graph_id` names the child graph deterministically from
  the sandbox binding (the Realm session when known, else the sandbox).
- :func:`child_binding_record` extends the W3 binding record with the
  parent linkage — parent correlation id always, parent graph id when
  the substrate binding resolves it (never invented) — plus the X8
  mapping version and the last observed raw child state, so the trace
  (F4) can nest and later polls can classify sequences.
- :func:`classify_child_transition` + :class:`ChildGraphTracker` turn
  child state sequences into declared parent events: a loop-back is a
  re-entry — the child returning to ``queued`` / ``running`` from
  ``conflicted`` / ``reconciling`` / ``failed`` / ``paused``. Ordinary
  progress (``waiting -> running``, ``queued -> running``) is not a
  loop-back. A classified loop-back is emitted at the parent task as a
  ``graph.child_loopback`` runlog event (mapped in the substrate tee),
  so the parent's record shows the child's rework as a declared
  transition, not a surprise.

Realm states are read through the X8 mapping in :mod:`swarm.realm`
(``REALM_STATE_TO_LANE``, versioned); this module never invents a
mapping of its own. Pure and fail-open throughout: classification and
record-building never raise into the lane path, and an unobserved child
simply produces no events.

Honest limit (W3's, unchanged): a live end-to-end proof needs a Realm
daemon plus podman/OpenShell on the UAT host. The contract is proven
with injectable transports against a real TaskStore and runlog; the
live proof is UAT, not a claim.
"""

from __future__ import annotations

from typing import Any, Mapping

from . import realm

CHILD_GRAPH_PREFIX = "realm:"
LOOPBACK_EVENT = "graph.child_loopback"

#: Raw Realm GraphStates a re-entry can depart from: the child was
#: disrupted (conflicted/reconciling), stopped (paused) or failed.
LOOPBACK_FROM = frozenset({"conflicted", "reconciling", "failed", "paused"})
#: Raw Realm GraphStates that count as re-entry.
LOOPBACK_TO = frozenset({"queued", "running"})


def child_graph_id(binding: Any) -> str:
    """The child graph id for a sandbox binding (session preferred).

    Accepts a ``realm.SandboxBinding`` or a binding record mapping.
    Deterministic: the same binding always names the same child graph.
    """
    session_id = None
    sandbox_id = None
    if isinstance(binding, Mapping):
        session_id = binding.get("session_id")
        sandbox_id = binding.get("sandbox_id")
    else:
        session_id = getattr(binding, "session_id", None)
        sandbox_id = getattr(binding, "sandbox_id", None)
    ident = session_id if isinstance(session_id, str) and session_id.strip() else sandbox_id
    return f"{CHILD_GRAPH_PREFIX}{str(ident or '').strip()}"


def child_binding_record(
    binding: Any,
    *,
    parent_graph_id: str | None,
    parent_correlation_id: str | None,
    child_state: str | None = None,
) -> dict[str, Any]:
    """The W3 binding record extended with the parent/child linkage.

    ``parent_correlation_id`` is recorded whenever known;
    ``parent_graph_id`` only when the substrate binding actually
    resolved one — an unresolved parent graph id is omitted, never
    invented. ``child_state`` is the last observed raw Realm GraphState
    (None until the first poll observes one).
    """
    if isinstance(binding, Mapping):
        record: dict[str, Any] = dict(binding)
    else:
        record = dict(binding.to_record())
    record["child_graph_id"] = child_graph_id(binding)
    record["mapping_version"] = realm.X8MAPPING_VERSION
    if isinstance(parent_correlation_id, str) and parent_correlation_id.strip():
        record["parent_correlation_id"] = parent_correlation_id.strip()
    if isinstance(parent_graph_id, str) and parent_graph_id.strip():
        record["parent_graph_id"] = parent_graph_id.strip()
    record["child_state"] = child_state
    return record


def _raw(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    return None


def classify_child_transition(prev_raw: Any, next_raw: Any) -> dict[str, Any] | None:
    """Classify one child state step; a loop-back descriptor or None.

    A loop-back is a re-entry: ``next`` in :data:`LOOPBACK_TO` from
    ``prev`` in :data:`LOOPBACK_FROM`. The descriptor carries the raw
    Realm states and their X8-mapped lane states. Anything else —
    progress, terminal steps, unobserved states — returns None.
    """
    prev = _raw(prev_raw)
    nxt = _raw(next_raw)
    if prev is None or nxt is None or prev == nxt:
        return None
    if prev in LOOPBACK_FROM and nxt in LOOPBACK_TO:
        return {
            "kind": "child-loopback",
            "child_from": prev,
            "child_to": nxt,
            "lane_from": realm.map_realm_state(prev),
            "lane_to": realm.map_realm_state(nxt),
        }
    return None


class ChildGraphTracker:
    """Last-state memory per child graph, turning polls into events.

    Feed it ``realm.poll_lane_state`` results via :meth:`observe`; it
    returns a ``graph.child_loopback`` event payload when the observed
    step is a loop-back, else None. Seed it with
    :meth:`seed` when a previous dispatch already recorded a child
    state (the binding record's ``child_state``), so a retry's first
    poll classifies against the earlier dispatch — a lane retried
    after its child failed is exactly a loop-back spanning dispatches.
    """

    def __init__(self) -> None:
        self._last: dict[str, str] = {}

    def seed(self, child_id: str, raw_state: Any) -> None:
        state = _raw(raw_state)
        if state is not None and child_id:
            self._last[child_id] = state

    def last(self, child_id: str) -> str | None:
        return self._last.get(child_id)

    def observe(
        self,
        poll: Mapping[str, Any] | None,
        *,
        task_id: str | None,
        parent_graph_id: str | None,
        parent_correlation_id: str | None,
        child_id: str | None = None,
    ) -> dict[str, Any] | None:
        """One poll result in; a loop-back event payload or None out.

        ``child_id`` is the binding record's child graph id when the
        caller has one (it may name the Realm session, which polls do
        not carry); without it the id is derived from the poll's
        sandbox id.
        """
        try:
            if not isinstance(poll, Mapping):
                return None
            sandbox_id = poll.get("sandbox_id")
            if not (isinstance(child_id, str) and child_id.strip()):
                child_id = f"{CHILD_GRAPH_PREFIX}{sandbox_id}" if isinstance(sandbox_id, str) and sandbox_id.strip() else None
            if child_id is None:
                return None
            nxt = _raw(poll.get("realm_state"))
            if nxt is None:
                return None
            prev = self._last.get(child_id)
            self._last[child_id] = nxt
            step = classify_child_transition(prev, nxt)
            if step is None:
                return None
            payload: dict[str, Any] = {
                **step,
                "task_id": task_id,
                "child_graph_id": child_id,
                "sandbox_id": sandbox_id,
                "mapping_version": poll.get("mapping_version", realm.X8MAPPING_VERSION),
            }
            if isinstance(parent_graph_id, str) and parent_graph_id.strip():
                payload["parent_graph_id"] = parent_graph_id.strip()
            if isinstance(parent_correlation_id, str) and parent_correlation_id.strip():
                payload["parent_correlation_id"] = parent_correlation_id.strip()
            return payload
        except Exception:  # noqa: BLE001 - classification never disturbs the lane
            return None
