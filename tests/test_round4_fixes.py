"""Round-4 regression tests (F-46..F-52)."""
from __future__ import annotations

import pytest

from swarm import loop_contract
from swarm.errors import SwarmError
from swarm.hitl_ledger_store import HitlLedgerStore, approval_token, migrator_token
from swarm.taskstore import RETRY_EXHAUSTION_REASON, TaskStore


def test_mint_wait_kind_requires_owner_authority(monkeypatch):
    monkeypatch.delenv("SWARM_ATTESTATION_MINT_TOKEN", raising=False)
    with pytest.raises(SwarmError):
        loop_contract._mint_wait_kind_proof("run-1", "deps_satisfied", "dependency", episode=1, attempt=0)


def test_wait_attested_requires_episode_and_attempt_on_event():
    proof = loop_contract._mint_wait_kind_proof("walk", "deps_satisfied", "dependency", episode=1, attempt=0)
    ev = loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="run", entity_id="walk",
        frm="waiting", to="queued", wait_kind="dependency", evidence=proof)
    with pytest.raises(SwarmError):
        loop_contract.validate_event(ev)


def test_unbound_approval_token_refused():
    with pytest.raises(ValueError):
        approval_token("k" * 32, "alice")


def test_expires_at_and_migrator_payload_contracts():
    with pytest.raises(ValueError):
        approval_token("k" * 32, "alice", payload={"kind": "answer"}, expires_at=1)
    with pytest.raises(ValueError):  # non-serialisable, payload=None: ValueError, not TypeError
        approval_token("k" * 32, "alice", payload={"kind": "answer"}, expires_at=object())
    with pytest.raises(ValueError):
        migrator_token("k" * 32, "alice", payload={"ledger_digest": "d" * 64, "approver": "mallory"})
    with pytest.raises(ValueError):
        migrator_token("k" * 32, "alice", ledger_digest=object())  # type: ignore[arg-type]


def test_legacy_store_without_new_sidecars_is_backfilled(tmp_path):
    import json as _json
    import secrets

    from swarm.hitl_ledger import default_ledger

    key = secrets.token_hex(32)
    path = tmp_path / "hitl.jsonl"
    store = HitlLedgerStore(path, signing_key=key, authorized_approvers={"alice"}, migrator="alice")
    from tests.test_hitl_ledger_store import _bound_migrator_proof, _store_id

    store.migrate_ledger(default_ledger(), migrator="alice",
                         migrator_proof=_bound_migrator_proof("alice", default_ledger(), store=_store_id(path)))
    recs = store.records()
    legacy_mac = store._legacy_head_mac(len(recs), recs[-1].hash)
    (tmp_path / "hitl.jsonl.head").write_text(
        _json.dumps({"seq": len(recs), "head": recs[-1].hash, "mac": legacy_mac}, sort_keys=True) + "\n",
        encoding="utf-8")
    (tmp_path / "hitl.jsonl.init").unlink()
    store._external_anchor_path.unlink()
    store._generation_path.unlink()
    assert store.records() == recs  # legacy head accepted, sidecars backfilled
    assert store._check_init_locked() and store._external_valid(len(recs), recs[-1].hash)


def test_retry_metrics_counts_exhaustion_with_interleaved_other_task(tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    c = store.conn
    c.execute("INSERT INTO transitions(id,task_id,from_state,to_state,reason) VALUES(1000,'T1','FAILED','RETRY',?)",
              (f"{RETRY_EXHAUSTION_REASON} for FAILED->RETRY (1/1); x",))
    c.execute("INSERT INTO transitions(id,task_id,from_state,to_state,reason) VALUES(1001,'T2','CREATED','VALIDATED','')")
    c.execute("INSERT INTO transitions(id,task_id,from_state,to_state,reason) VALUES(1002,'T1','RETRY','ESCALATED',?)",
              (RETRY_EXHAUSTION_REASON,))
    c.commit()
    assert store.retry_metrics("T1")["exhausted"] == 1
