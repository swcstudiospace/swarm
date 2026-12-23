"""Focused regressions for review findings F-2/F-3/F-4 (post-commit emit
fail-open, eventless guarded-edge refusal, transport/replay shims)."""
from __future__ import annotations

import pytest

from swarm import loop_contract
from swarm.errors import SwarmError
from swarm.sync_queue import SyncQueue


def test_eventless_guarded_lifecycle_edge_refused():
    ev = loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="task", entity_id="x",
        frm="waiting", to="running")
    with pytest.raises(SwarmError):
        loop_contract.validate_event(ev)


def test_sync_queue_post_commit_emit_failure_does_not_break_delivery(tmp_path):
    queue = SyncQueue(tmp_path / "q.db")
    rec = queue.enqueue({"idempotency_key": "k1", "phase_id": "9", "op": "create_primary",
                           "tracker": "linear", "correlation_id": "c1"})
    assert rec["deduped"] is False
    results = queue.deliver_all(lambda it: None)
    assert results and all(r["outcome"] == "delivered" for r in results)


def test_transport_and_replay_shims():
    with pytest.raises(loop_contract.RegistryTransportDeferredError):
        loop_contract.load_registry(transport=loop_contract.DeferredTransport())
    with pytest.raises(SwarmError):
        loop_contract.load_registry(name="nope")
    assert loop_contract.load_registry(
        transport=loop_contract.FileTransport())["digest"] == loop_contract.load_registry()["digest"]
    resolved = loop_contract.resolve_replay_for_record(
        "swarm.taskstore", {"to_state": "VALIDATED", "table_version": "1"})
    assert resolved["state"] == "VALIDATED" and resolved["inferred"] is False
    with pytest.raises(SwarmError):
        loop_contract.resolve_replay_table("swarm.taskstore", "99")
