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


def test_sync_queue_post_commit_emit_failure_does_not_break_delivery(tmp_path, monkeypatch):
    queue = SyncQueue(tmp_path / "q.db")
    rec = queue.enqueue({"idempotency_key": "k1", "phase_id": "9", "op": "create_primary",
                           "tracker": "linear", "correlation_id": "c1"})
    assert rec["deduped"] is False
    attempts = {"n": 0}

    def raising_emit(**kwargs):
        attempts["n"] += 1
        raise RuntimeError("post-commit emit failure injected")

    monkeypatch.setattr(loop_contract, "emit_transition", raising_emit)
    results = queue.deliver_all(lambda it: None)
    # The failure was genuinely injected (not vacuous) and delivery still landed.
    assert attempts["n"] >= 1
    assert results and all(r["outcome"] == "delivered" for r in results)
    assert queue.pending() == []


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
    # Legacy keyword names and FileTransport(path) keep working.
    resolved_kw = loop_contract.resolve_replay_table(table="swarm.taskstore", table_version="1")
    assert resolved_kw["table"] == "swarm.taskstore" and resolved_kw["inferred"] is False
    resolved_rec_kw = loop_contract.resolve_replay_for_record(
        table="swarm.taskstore", record={"to_state": "VALIDATED", "table_version": "1"})
    assert resolved_rec_kw["state"] == "VALIDATED"
    with pytest.raises(SwarmError):
        loop_contract.resolve_replay_for_record("swarm.taskstore", ["not-a-mapping"])  # type: ignore[arg-type]
    transport = loop_contract.FileTransport(loop_contract.REGISTRY_PATH)
    assert transport.path == loop_contract.REGISTRY_PATH
    assert transport.fetch("loop-contract", loop_contract.CONTRACT_VERSION)["contract_version"] == loop_contract.CONTRACT_VERSION
    # A document whose contract_version does not match is refused.
    doc = loop_contract.load_registry()
    bad = {**doc, "contract_version": "999"}
    with pytest.raises(SwarmError):
        loop_contract.validate_registry(bad)
    with pytest.raises(SwarmError):
        loop_contract.load_registry(transport=_StubTransport(bad))


class _StubTransport(loop_contract.RegistryTransport):
    def __init__(self, doc):
        self._doc = doc

    def fetch(self, name, version):
        return dict(self._doc)
