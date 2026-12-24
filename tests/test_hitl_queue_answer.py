"""U16: answering a HITL queue item through the append-only ledger client.

Authorized answer appends exactly one ledger record and unblocks the gate
view (store view + synced JSON companion); unauthorized approvers are refused
typed ``E-POLICY`` with no append and one refusal-audit line; a duplicate
answer returns the recorded winner and appends nothing.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.hitl_ledger import HitlItem, HitlLedger, gate, load_ledger, open_blocking_ids, save_json
from swarm.hitl_ledger_store import (
    HitlLedgerClient,
    HitlLedgerStore,
    answer_approval_token,
    ledger_content_digest,
    migrate_approval_token,
)
from swarm.hitl_queue_answer import answer_queue_item, queue_idempotency_key, refusals_path

_KEY = "u16-queue-signing-key-0123456789"
_APPROVERS = {"alice", "bob"}


def _seed(tmp_path: Path) -> tuple[HitlLedgerStore, Path]:
    ledger = HitlLedger(
        items=[
            HitlItem(id="HITL-01", phase="PH-7", header="Gate", question="Proceed?",
                     why="", options=[], default="yes", blocking=True),
            HitlItem(id="HITL-02", phase="PH-7", header="Other", question="Also?",
                     why="", options=[], default="no", blocking=False),
        ],
        phase_blockers={"PH-7": ["HITL-01"]},
    )
    json_path = tmp_path / "HITL_DECISIONS.json"
    save_json(ledger, json_path)
    store_path = tmp_path / "hitl.jsonl"
    store = HitlLedgerStore(
        store_path, signing_key=_KEY, authorized_approvers=_APPROVERS, migrator="alice",
        migrator_proof=migrate_approval_token(
            _KEY, "alice",
            ledger_digest=f"{ledger_content_digest(ledger)}:{store_path.resolve()}"),
    )
    return store, json_path



def _migrator_proof(store: HitlLedgerStore, json_path: Path, who: str) -> str:
    ledger = load_ledger(json_path, json_path)
    return migrate_approval_token(
        _KEY, who,
        ledger_digest=f"{ledger_content_digest(ledger)}:{store.path.resolve()}")


def _answer_proof(store: HitlLedgerStore, who: str, answer: str) -> str:
    return answer_approval_token(
        _KEY, who, item_id="HITL-01", answer=answer,
        idempotency_key=queue_idempotency_key("HITL-01"),
        store_id=str(store.path.resolve()))

def _answers(store: HitlLedgerStore) -> list:
    return [r for r in store.records() if r.kind == "answer"]


def test_authorized_answer_appends_once_and_unblocks_gate(tmp_path: Path):
    store, json_path = _seed(tmp_path)
    client = HitlLedgerClient(store)
    with pytest.raises(SwarmError):
        gate(load_ledger(json_path, json_path), "PH-7")

    decision = answer_queue_item(client, "HITL-01", "yes, proceed", "alice", seed_json=json_path,
                                 approver_proof=_answer_proof(store, "alice", "yes, proceed"),
                                 migrator_proof=_migrator_proof(store, json_path, "alice"))

    assert not decision.already_recorded
    assert decision.idempotency_key == "queue-answer:HITL-01" == queue_idempotency_key("HITL-01")
    assert len(_answers(store)) == 1
    # Gate view unblocked in the store and in the JSON companion the queue GET reads.
    gate(store.ledger_view(), "PH-7")
    synced = json.loads(json_path.read_text(encoding="utf-8"))
    item = next(i for i in synced["items"] if i["id"] == "HITL-01")
    assert item["status"] == "ANSWERED" and item["answer"] == "yes, proceed"
    assert open_blocking_ids(store.ledger_view()) == []


def test_unauthorized_approver_refused_no_append_and_audited(tmp_path: Path):
    store, json_path = _seed(tmp_path)
    client = HitlLedgerClient(store)
    # Pre-migrate with an authorized migrator; the unauthorized call is then
    # refused by the store's allowlist (migration migrator check and/or the
    # answer approver check — both E-POLICY, both audited here).
    store.migrate_from_json(json_path, migrator="alice", migrator_proof=_migrator_proof(store, json_path, "alice"))
    before = len(store.records())

    with pytest.raises(SwarmError) as excinfo:
        answer_queue_item(client, "HITL-01", "yes", "mallory", seed_json=json_path,
                          approver_proof=_answer_proof(store, "mallory", "yes"),
                          migrator_proof=_migrator_proof(store, json_path, "mallory"))

    assert excinfo.value.code is ErrorCode.E_POLICY
    assert len(store.records()) == before
    assert _answers(store) == []
    lines = refusals_path(tmp_path / "hitl.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    refusal = json.loads(lines[0])
    assert refusal["item_id"] == "HITL-01" and refusal["approver"] == "mallory"
    assert refusal["error"] == "E-POLICY"


def test_duplicate_answer_returns_winner_without_appending(tmp_path: Path):
    store, json_path = _seed(tmp_path)
    client = HitlLedgerClient(store)
    first = answer_queue_item(client, "HITL-01", "yes", "alice", seed_json=json_path,
                              approver_proof=_answer_proof(store, "alice", "yes"),
                              migrator_proof=_migrator_proof(store, json_path, "alice"))
    before = len(store.records())

    again = answer_queue_item(client, "HITL-01", "yes", "alice", seed_json=json_path,
                              approver_proof=_answer_proof(store, "alice", "yes"),
                              migrator_proof=_migrator_proof(store, json_path, "alice"))

    assert again.already_recorded and (again.seq, again.hash) == (first.seq, first.hash)
    assert len(store.records()) == before
    assert len(_answers(store)) == 1

    # A differing retry under the same item-derived key is a typed conflict
    # (store checks key ownership before the item-winner rule): no append.
    with pytest.raises(SwarmError) as excinfo:
        answer_queue_item(client, "HITL-01", "no", "bob", seed_json=json_path,
                          approver_proof=_answer_proof(store, "bob", "no"),
                          migrator_proof=_migrator_proof(store, json_path, "bob"))
    assert excinfo.value.code is ErrorCode.E_INPUT
    assert len(store.records()) == before
    assert len(_answers(store)) == 1


def test_unauthorized_duplicate_is_refused_not_a_winner_leak(tmp_path: Path):
    store, json_path = _seed(tmp_path)
    client = HitlLedgerClient(store)
    answer_queue_item(client, "HITL-01", "yes", "alice", seed_json=json_path,
                      approver_proof=_answer_proof(store, "alice", "yes"),
                      migrator_proof=_migrator_proof(store, json_path, "alice"))
    before = len(store.records())

    with pytest.raises(SwarmError) as excinfo:
        answer_queue_item(client, "HITL-01", "yes", "mallory", seed_json=json_path,
                          approver_proof=_answer_proof(store, "mallory", "yes"),
                          migrator_proof=_migrator_proof(store, json_path, "mallory"))

    assert excinfo.value.code is ErrorCode.E_POLICY
    assert len(store.records()) == before
