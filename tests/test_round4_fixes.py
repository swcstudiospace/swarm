"""Round-4 regression tests (F-52..F-63)."""
from __future__ import annotations

import pytest

from swarm import loop_contract
from swarm.errors import SwarmError
from swarm.hitl_ledger_store import approval_token
from swarm.taskstore import RETRY_EXHAUSTION_REASON, TaskStore


def test_mint_wait_kind_does_not_require_owner_authority(monkeypatch):
    monkeypatch.delenv("SWARM_ATTESTATION_MINT_TOKEN", raising=False)
    proof = loop_contract._mint_wait_kind_proof("run-1", "deps_satisfied", "dependency", episode=1, attempt=0)
    assert proof["wait_kind"] == "dependency" and len(proof["digest"]) == 64


def test_wait_attested_requires_episode_and_attempt_on_event():
    proof = loop_contract._mint_wait_kind_proof("walk", "deps_satisfied", "dependency", episode=1, attempt=0)
    ev = loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="run", entity_id="walk",
        frm="waiting", to="queued", wait_kind="dependency", evidence=proof)
    with pytest.raises(SwarmError):
        loop_contract.validate_event(ev)


def test_unbound_approval_token_mintable_legacy():
    tok = approval_token("k" * 32, "alice")
    assert isinstance(tok, str) and len(tok) == 64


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
