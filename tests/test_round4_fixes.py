"""Round-4 regression tests (F-46..F-52)."""
from __future__ import annotations

import os

import pytest

from swarm import loop_contract
from swarm.errors import SwarmError
from swarm.hitl_ledger_store import HitlLedgerStore, approval_token, migrator_token
from swarm.taskstore import RETRY_EXHAUSTION_REASON, TaskStore


def test_mint_wait_kind_requires_owner_authority_in_mint_fn(monkeypatch):
    # F-79: minting itself requires owner authority, not only the telemetry boundary.
    monkeypatch.delenv("SWARM_ATTESTATION_MINT_TOKEN", raising=False)
    with pytest.raises(SwarmError):
        loop_contract._mint_wait_kind_proof("run-1", "deps_satisfied", "dependency", episode=1, attempt=0)
    monkeypatch.setenv("SWARM_ATTESTATION_MINT_TOKEN", os.environ["SWARM_SIGNING_KEY"])
    proof = loop_contract._mint_wait_kind_proof("run-1", "deps_satisfied", "dependency", episode=1, attempt=0)
    assert proof["wait_kind"] == "dependency" and proof["episode"] == 1


def test_wait_attested_requires_episode_and_attempt_on_event():
    proof = loop_contract._mint_wait_kind_proof("walk", "deps_satisfied", "dependency", episode=1, attempt=0)
    ev = loop_contract.build_transition_event(
        table="swarm.lifecycle", entity_kind="run", entity_id="walk",
        frm="waiting", to="queued", wait_kind="dependency", evidence=proof)
    with pytest.raises(SwarmError):
        loop_contract.validate_event(ev)


def test_unbound_approval_token_mints_legacy_form():
    # F-99: the unbound (approver+purpose only) form mints the bare legacy
    # token again (guard-transform minters); store verification still
    # requires a bound proof, so the bare token authorizes no store write.
    bare = approval_token("k" * 32, "alice")
    assert bare == approval_token("k" * 32, "alice", purpose="hitl-approval-token")
    assert bare == approval_token("k" * 32, "alice", payload={})
    assert bare != approval_token("k" * 32, "alice", payload={"kind": "answer"})


def test_expires_at_and_migrator_payload_contracts():
    # F-99: expires_at is bound into the token (legacy minting) instead of
    # raising; kwarg and payload spellings mint the identical token.
    assert approval_token("k" * 32, "alice", payload={"kind": "answer"}, expires_at=1) == \
        approval_token("k" * 32, "alice", payload={"kind": "answer", "expires_at": 1})
    with pytest.raises(ValueError):  # non-serialisable: ValueError, not TypeError
        approval_token("k" * 32, "alice", payload={"kind": "answer"}, expires_at=object())
    with pytest.raises(ValueError):
        migrator_token("k" * 32, "alice", payload={"ledger_digest": "d" * 64, "approver": "mallory"})
    with pytest.raises(ValueError):
        migrator_token("k" * 32, "alice", ledger_digest=object())  # type: ignore[arg-type]


def test_legacy_store_without_new_sidecars_is_refused(tmp_path):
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
    # F-70: genuine predecessor genesis carries the predecessor purpose MAC.
    from swarm.hitl_ledger_store import _GENESIS
    (tmp_path / "hitl.jsonl.genesis").write_text(
        _json.dumps({"seq": 0, "head": _GENESIS,
                     "mac": store._predecessor_genesis_mac()}, sort_keys=True) + "\n",
        encoding="utf-8")
    # F-81: restored predecessor .genesis + legacy .head is indistinguishable
    # from a never-migrated legacy store, so it fails closed (no backfill).
    from swarm.hitl_ledger_store import HitlStoreCorruptError
    with pytest.raises(HitlStoreCorruptError):
        store.records()
    assert not (tmp_path / "hitl.jsonl.init").is_file()  # not backfilled


def test_genesis_missing_legacy_head_not_backfilled(tmp_path):
    # F-69: deleting .genesis with a restored legacy head fails closed.
    import json as _json
    import secrets
    from swarm.hitl_ledger import default_ledger
    from swarm.hitl_ledger_store import HitlStoreCorruptError
    from tests.test_hitl_ledger_store import _bound_migrator_proof, _store_id

    key = secrets.token_hex(32)
    path = tmp_path / "hitl.jsonl"
    store = HitlLedgerStore(path, signing_key=key, authorized_approvers={"alice"}, migrator="alice")
    store.migrate_ledger(default_ledger(), migrator="alice",
                         migrator_proof=_bound_migrator_proof("alice", default_ledger(), store=_store_id(path)))
    recs = store.records()
    (tmp_path / "hitl.jsonl.head").write_text(
        _json.dumps({"seq": len(recs), "head": recs[-1].hash,
                     "mac": store._legacy_head_mac(len(recs), recs[-1].hash)}, sort_keys=True) + "\n",
        encoding="utf-8")
    (tmp_path / "hitl.jsonl.genesis").unlink()
    (tmp_path / "hitl.jsonl.init").unlink()
    store._external_anchor_path.unlink()
    store._generation_path.unlink()
    with pytest.raises(HitlStoreCorruptError):
        store.records()
    assert not (tmp_path / "hitl.jsonl.genesis").is_file()  # not re-minted


def test_modern_store_three_sidecar_deletion_not_legacy_backfilled(tmp_path):
    # F-57/F-65: deleting .init/.external/.gen on a modern store (current
    # genesis + current head MAC) must fail closed, not downgrade to legacy.
    import secrets as _secrets
    from swarm.hitl_ledger import default_ledger
    from swarm.hitl_ledger_store import HitlStoreCorruptError
    from tests.test_hitl_ledger_store import _bound_migrator_proof, _store_id

    key = _secrets.token_hex(32)
    path = tmp_path / "hitl.jsonl"
    store = HitlLedgerStore(path, signing_key=key, authorized_approvers={"alice"}, migrator="alice")
    store.migrate_ledger(default_ledger(), migrator="alice",
                         migrator_proof=_bound_migrator_proof("alice", default_ledger(), store=_store_id(path)))
    (tmp_path / "hitl.jsonl.init").unlink()
    store._external_anchor_path.unlink()
    store._generation_path.unlink()
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_storeless_migrator_proof_dual_verified_f99(tmp_path):
    # F-99: a store-less but ledger-bound migrator proof dual-verifies as
    # the legacy form (a proof bound to a different store still fails).
    import secrets as _secrets
    from swarm.hitl_ledger import default_ledger
    from swarm.hitl_ledger_store import ledger_content_digest

    key = _secrets.token_hex(32)
    path = tmp_path / "hitl.jsonl"
    store = HitlLedgerStore(path, signing_key=key, authorized_approvers={"alice"}, migrator="alice")
    storeless = migrator_token(key, "alice", ledger_digest=ledger_content_digest(default_ledger()))
    assert store.migrate_ledger(default_ledger(), migrator="alice", migrator_proof=storeless) > 0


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
