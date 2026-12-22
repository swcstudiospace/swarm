"""U34: append-only HITL ledger store — migration parity, typed clients, exactly-one answers."""
from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.hitl_ledger import HitlItem, HitlLedger, default_ledger, gate, load_ledger, open_blocking_ids, save_json
from swarm.hitl_ledger_store import (
    DeferredSubstrateTransport,
    HitlLedgerClient,
    HitlLedgerStore,
    HitlStoreCorruptError,
    AnswerRequest,
    approval_token,
    parity_report,
)


_KEY = "runtime-signing-key-9f27c1a8b4d64e01"
_APPROVERS = {"alice", "bob", "tester", "approver", "mallory"}


def _proof(name: str) -> str:
    return approval_token(_KEY, name)


def test_proof_matches_lone_surrogate_fails_closed():
    from swarm.hitl_ledger_store import _proof_matches
    assert _proof_matches("\ud800", _proof("alice")) is False
    assert _proof_matches(_proof("alice"), _proof("alice")) is True


def test_pure_read_of_missing_store_creates_nothing(tmp_path: Path):
    path = tmp_path / "missing" / "hitl.jsonl"
    store = HitlLedgerStore(path, signing_key=_KEY, authorized_approvers=_APPROVERS)
    with pytest.raises(SwarmError):
        store.records()
    assert not path.exists() and not (tmp_path / "missing").exists()


def _store(tmp_path: Path) -> HitlLedgerStore:
    return HitlLedgerStore(
        tmp_path / "hitl.jsonl", signing_key=_KEY,
        authorized_approvers=_APPROVERS, migrator="alice", migrator_proof=_proof("alice"),
    )


def test_migration_parity_with_file_ledger(tmp_path: Path):
    ledger = default_ledger()
    json_path = tmp_path / "HITL_DECISIONS.json"
    save_json(ledger, json_path)
    store = _store(tmp_path)
    written = store.migrate_from_json(json_path)
    assert written == len(ledger.items) + 1  # one item record each + one gates record
    report = parity_report(ledger, store)
    assert report.equal
    assert report.differing_phases == ()
    for phase in ledger.phase_blockers:
        assert open_blocking_ids(store.ledger_view(), phase) == open_blocking_ids(ledger, phase)
    # Idempotent: a second migration appends nothing.
    assert store.migrate_from_json(json_path) == 0
    assert len(store.records()) == written


def test_gate_view_parity_blocks_then_unblocks(tmp_path: Path):
    store = _store(tmp_path)
    ledger = default_ledger()
    store.migrate_ledger(ledger)
    blocking_phase = next(p for p in ledger.phase_blockers if open_blocking_ids(ledger, p))
    with pytest.raises(SwarmError):
        gate(store.ledger_view(), blocking_phase)
    for item_id in open_blocking_ids(ledger, blocking_phase):
        store.record_answer(item_id, "answered in test", "tester", f"key-{item_id}",
                            approver_proof=_proof("tester"))
    gate(store.ledger_view(), blocking_phase)  # no longer blocked
    assert not parity_report(ledger, store).equal  # views now legitimately diverge


def test_record_answer_exactly_one_under_thread_hammer(tmp_path: Path):
    path = tmp_path / "hitl.jsonl"
    _store(tmp_path).migrate_ledger(default_ledger())
    # Separate store instances per thread exercise the flock path, not just the thread lock.
    results: list[object] = []
    errors: list[BaseException] = []

    def worker(i: int) -> None:
        try:
            results.append(
                HitlLedgerStore(path, signing_key=_KEY, authorized_approvers=_APPROVERS).record_answer(
                    "HITL-01", "answer", "approver", "shared-key", approver_proof=_proof("approver"))
            )
        except BaseException as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    winners = {(d.seq, d.hash, d.answer, d.approver) for d in results}  # type: ignore[attr-defined]
    assert len(winners) == 1
    assert sum(1 for d in results if not d.already_recorded) == 1  # type: ignore[attr-defined]
    records = _store(tmp_path).records()
    assert [r.kind for r in records if r.kind == "answer"] == ["answer"]


def test_second_distinct_key_for_answered_item_returns_winner(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    first = store.record_answer("HITL-01", "yes", "alice", "k1", approver_proof=_proof("alice"))
    second = store.record_answer("HITL-01", "no", "bob", "k2", approver_proof=_proof("bob"))
    assert second.already_recorded
    assert (second.seq, second.hash, second.answer, second.approver) == (
        first.seq, first.hash, first.answer, first.approver,
    )
    assert [r.kind for r in store.records() if r.kind == "answer"] == ["answer"]
    view = {i.id: i for i in store.ledger_view().items}
    assert view["HITL-01"].status == "ANSWERED" and view["HITL-01"].answer == "yes"


def test_answer_for_migrated_answered_item_returns_snapshot_winner(tmp_path: Path):
    store = _store(tmp_path)
    ledger = default_ledger()
    store.migrate_ledger(ledger)
    already = next(i for i in ledger.items if i.status == "ANSWERED")
    with pytest.raises(SwarmError) as excinfo:  # differing payload conflicts, not silent winner
        store.record_answer(already.id, "override attempt", "alice", "k-override",
                            approver_proof=_proof("alice"))
    assert excinfo.value.code is ErrorCode.E_POLICY
    decision = store.record_answer(already.id, already.answer, "alice", "k-same",
                                   approver_proof=_proof("alice"))
    assert decision.already_recorded and decision.answer == already.answer
    assert not [r for r in store.records() if r.kind == "answer"]


def test_retry_same_key_returns_same_decision_without_append(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    n0 = len(store.records())
    first = store.record_answer("HITL-02", "go", "alice", "retry-key", approver_proof=_proof("alice"))
    again = store.record_answer("HITL-02", "go", "alice", "retry-key", approver_proof=_proof("alice"))
    assert again.already_recorded
    assert (again.seq, again.hash) == (first.seq, first.hash)
    assert len(store.records()) == n0 + 1


def test_invalid_input_is_typed_e_input(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    for args in [
        ("HITL-01", "  ", "alice", "k"),
        ("HITL-01", "yes", "", "k"),
        ("HITL-01", "yes", "alice", ""),
        ("HITL-99", "yes", "alice", "k"),
    ]:
        with pytest.raises(SwarmError) as excinfo:
            store.record_answer(*args, approver_proof=_proof(args[2]))
        assert excinfo.value.code is ErrorCode.E_INPUT
    assert not [r for r in store.records() if r.kind == "answer"]


def test_tampered_record_fails_chain_verification(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "yes", "alice", "k1", approver_proof=_proof("alice"))
    path = tmp_path / "hitl.jsonl"
    path.write_text(path.read_text(encoding="utf-8").replace('"yes"', '"tampered"'), encoding="utf-8")
    with pytest.raises(HitlStoreCorruptError) as excinfo:
        store.records()
    assert excinfo.value.code is ErrorCode.E_CONTRACT


def test_deferred_substrate_transport_raises_and_writes_nothing(tmp_path: Path):
    store = _store(tmp_path)
    client = HitlLedgerClient(store, transport=DeferredSubstrateTransport())
    with pytest.raises(SwarmError) as excinfo:
        client.record_answer(AnswerRequest("HITL-01", "yes", "alice", "k1"))
    assert excinfo.value.code is ErrorCode.E_DEP
    assert "deferred" in str(excinfo.value).lower()
    assert store.records() == ()
    store.migrate_ledger(default_ledger())
    # And the local typed client works without a transport.
    decision = HitlLedgerClient(store).record_answer(
        AnswerRequest("HITL-01", "yes", "alice", "k1", approver_proof=_proof("alice")))
    assert not decision.already_recorded


def test_real_repo_ledger_migrates_with_parity(tmp_path: Path):
    root = Path(__file__).resolve().parents[1]
    json_path = root / ".planning" / "HITL_DECISIONS.json"
    ledger = load_ledger(json_path, json_path)
    store = _store(tmp_path)
    store.migrate_from_json(json_path)
    assert parity_report(ledger, store).equal


def test_unknown_item_rejected_until_migrated_then_answer_survives(tmp_path: Path):
    store = _store(tmp_path)
    with pytest.raises(SwarmError) as excinfo:  # no pre-approval of future items
        store.record_answer("HITL-01", "pre-migration answer", "alice", "early-key",
                            approver_proof=_proof("alice"))
    assert excinfo.value.code is ErrorCode.E_INPUT
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "pre-migration answer", "alice", "early-key",
                        approver_proof=_proof("alice"))
    view = {i.id: i for i in store.ledger_view().items}
    assert view["HITL-01"].status == "ANSWERED"
    assert view["HITL-01"].answer == "pre-migration answer"
    assert view["HITL-01"].blocking and view["HITL-01"].phase == "PH-7"
    assert open_blocking_ids(store.ledger_view(), "PH-7") == ["HITL-02"]
    decision = store.get_answer("HITL-01")
    assert decision is not None and decision.answer == view["HITL-01"].answer


def test_answer_with_migration_key_is_rejected(tmp_path: Path):
    store = _store(tmp_path)
    for key in ("migrate:item:HITL-01", "migrate:phase_blockers"):
        with pytest.raises(SwarmError) as excinfo:
            store.record_answer("HITL-01", "yes", "alice", key)
        assert excinfo.value.code is ErrorCode.E_INPUT
    ledger = default_ledger()
    assert store.migrate_ledger(ledger) == len(ledger.items) + 1
    for key in ("migrate:item:HITL-01", "migrate:phase_blockers"):
        with pytest.raises(SwarmError) as excinfo:
            store.record_answer("HITL-01", "yes", "alice", key)
        assert excinfo.value.code is ErrorCode.E_INPUT
    assert not [r for r in store.records() if r.kind == "answer"]
    assert parity_report(ledger, store).equal


def test_same_key_different_item_or_payload_is_rejected(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    n0 = len(store.records())
    first = store.record_answer("HITL-01", "yes", "alice", "k1", approver_proof=_proof("alice"))
    for args in [
        ("HITL-02", "yes", "alice", "k1"),
        ("HITL-01", "no", "alice", "k1"),
        ("HITL-01", "yes", "bob", "k1"),
    ]:
        with pytest.raises(SwarmError) as excinfo:
            store.record_answer(*args, approver_proof=_proof(args[2]))
        assert excinfo.value.code is ErrorCode.E_INPUT
    assert store.get_answer("HITL-02") is None
    assert len(store.records()) == n0 + 1
    again = store.record_answer("HITL-01", "yes", "alice", "k1", approver_proof=_proof("alice"))
    assert again.already_recorded and again.seq == first.seq


def test_clean_tail_truncation_is_detected_by_head_anchor(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "yes", "alice", "k1", approver_proof=_proof("alice"))
    store.record_answer("HITL-02", "go", "bob", "k2", approver_proof=_proof("bob"))
    path = tmp_path / "hitl.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    path.write_text("".join(lines[:-1]), encoding="utf-8")
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_unauthorized_approver_is_rejected(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    with pytest.raises(SwarmError) as excinfo:
        store.record_answer("HITL-01", "yes", "mallory-unlisted", "k1")
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert store.get_answer("HITL-01") is None


def test_rewrite_with_public_unkeyed_hash_is_rejected(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "no", "alice", "k1", approver_proof=_proof("alice"))
    path = tmp_path / "hitl.jsonl"
    objs = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
    for obj in objs:
        if obj["kind"] == "answer":
            obj["answer"] = "yes"
        payload = {k: v for k, v in obj.items() if k != "hash"}
        canon = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        obj["hash"] = hashlib.sha256(canon.encode("utf-8")).hexdigest()
        for nxt in objs[objs.index(obj) + 1:]:
            nxt["prev_hash"] = obj["hash"]
    path.write_text("".join(json.dumps(o, sort_keys=True, separators=(",", ":")) + "\n" for o in objs),
                    encoding="utf-8")
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_crafted_migration_is_superseded_by_legitimate_migration(tmp_path: Path):
    store = _store(tmp_path)
    forged = HitlLedger(items=[HitlItem(id="HITL-01", phase="PH-7", header="x", question="q",
                                        why="w", options=[], default="", blocking=True,
                                        status="ANSWERED", answer="forged yes")], phase_blockers={})
    store.migrate_ledger(forged)
    assert store.get_answer("HITL-01") is not None
    ledger = default_ledger()
    assert store.migrate_ledger(ledger) > 0
    view = {i.id: i for i in store.ledger_view().items}
    assert view["HITL-01"].status == "OPEN"
    assert store.get_answer("HITL-01") is None
    assert open_blocking_ids(store.ledger_view(), "PH-7") == ["HITL-01", "HITL-02"]


def test_unauthorized_approver_cannot_probe_winner_or_replay(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "yes", "alice", "k1")
    for args in [("HITL-01", "yes", "mallory-unlisted", "k1"), ("HITL-01", "no", "mallory-unlisted", "k2")]:
        with pytest.raises(SwarmError) as excinfo:
            store.record_answer(*args)
        assert excinfo.value.code is ErrorCode.E_POLICY


def test_unauthorized_migrator_rejected_and_appends_nothing(tmp_path: Path):
    store = HitlLedgerStore(tmp_path / "hitl.jsonl", signing_key=_KEY, authorized_approvers=_APPROVERS)
    for kwargs in [{}, {"migrator": "mallory-unlisted"}]:
        with pytest.raises(SwarmError) as excinfo:
            store.migrate_ledger(default_ledger(), **kwargs)
        assert excinfo.value.code is ErrorCode.E_POLICY
    assert store.records() == ()


def test_weak_signing_keys_rejected(tmp_path: Path):
    for key in ("test", "secret", "dev-insecure-key", "short", " " * 16, "\t\n" + " " * 16,
                "test-signing-key-0123456789abcdef", "test-signing-key-anything-else-123456"):
        store = HitlLedgerStore(tmp_path / "weakh.jsonl", signing_key=key, authorized_approvers=_APPROVERS)
        with pytest.raises(SwarmError) as excinfo:
            store.records()
        assert excinfo.value.code is ErrorCode.E_DEP


def test_truncation_with_rewritten_unsigned_anchor_rejected(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    path = tmp_path / "hitl.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    path.write_text("".join(lines[:-1]), encoding="utf-8")
    tail = json.loads(lines[-2])
    (tmp_path / "hitl.jsonl.head").write_text(
        json.dumps({"seq": len(lines) - 1, "head": tail["hash"]}) + "\n", encoding="utf-8")
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_parity_ignores_item_and_empty_phase_ordering(tmp_path: Path):
    ledger = default_ledger()
    store = _store(tmp_path)
    store.migrate_ledger(ledger)
    reordered = HitlLedger(items=list(reversed(ledger.items)), phase_blockers={})
    assert parity_report(reordered, store).items_equal


def _canon(payload) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _append_crafted(tmp_path: Path, payload: dict) -> HitlLedgerStore:
    import hmac as _hmac

    store = _store(tmp_path)
    records = store.records()
    body = {"seq": len(records) + 1, "prev_hash": records[-1].hash if records else "0" * 64, **payload}
    obj = {**body, "hash": _hmac.new(_KEY.encode(), _canon(body), hashlib.sha256).hexdigest()}
    path = tmp_path / "hitl.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(_canon(obj).decode() + "\n")
    mac = _hmac.new(_KEY.encode(), _canon({"seq": obj["seq"], "head": obj["hash"]}), hashlib.sha256).hexdigest()
    (tmp_path / "hitl.jsonl.head").write_text(
        json.dumps({"seq": obj["seq"], "head": obj["hash"], "mac": mac}, sort_keys=True) + "\n", encoding="utf-8")
    return store


def test_crafted_mac_valid_records_rejected_on_read(tmp_path: Path):
    cases = [
        {"kind": "answer", "idempotency_key": "cx1", "item_id": "HITL-99", "answer": "x", "approver": "alice"},
        {"kind": "answer", "idempotency_key": "cx2", "item_id": "HITL-01", "answer": "x", "approver": "mallory-unlisted"},
        {"kind": "answer", "idempotency_key": "migrate:item:HITL-01:00", "item_id": "HITL-01", "answer": "x", "approver": "alice"},
    ]
    for i, payload in enumerate(cases):
        sub = tmp_path / f"case{i}"
        sub.mkdir()
        _store(sub).migrate_ledger(default_ledger())
        crafted = _append_crafted(sub, payload)
        with pytest.raises(HitlStoreCorruptError):
            crafted.records()
    sub = tmp_path / "case-item"
    sub.mkdir()
    _store(sub).migrate_ledger(default_ledger())
    item = {"id": "HITL-99", "phase": "PH-7", "header": "h", "question": "q", "why": "w",
            "options": [], "default": "", "blocking": "false", "status": 123, "answer": None}
    digest = hashlib.sha256(_canon(item)).hexdigest()[:16]
    crafted = _append_crafted(sub, {"kind": "item", "idempotency_key": f"migrate:item:HITL-99:{digest}",
                                    "item_id": "HITL-99", "item": item})
    with pytest.raises(HitlStoreCorruptError):
        crafted.records()


def test_validate_before_write_leaves_no_trace(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    path = tmp_path / "hitl.jsonl"
    before = path.read_bytes()
    with store._locked(exclusive=True) as fh:
        records = store._read_locked(fh)
        with pytest.raises(HitlStoreCorruptError):
            store._append_locked(fh, records, {"kind": "answer", "idempotency_key": "bad-1",
                                               "item_id": "HITL-01", "answer": "", "approver": "alice"})
    assert path.read_bytes() == before


def test_rollback_to_genesis_is_detected(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    path = tmp_path / "hitl.jsonl"
    anchor = tmp_path / "hitl.jsonl.head"
    genesis = tmp_path / "hitl.jsonl.genesis"
    path.write_bytes(b"")
    anchor.unlink()
    with pytest.raises(HitlStoreCorruptError):
        store.records()
    genesis.unlink()  # deleting both sidecars must not read as a fresh store either
    with pytest.raises(HitlStoreCorruptError):
        store.records()
    anchor.write_text(json.dumps({"seq": 0, "head": "0" * 64, "mac": "0" * 64}) + "\n", encoding="utf-8")
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_migrate_invalid_ledger_is_noop_e_input(tmp_path: Path):
    store = _store(tmp_path)
    good = HitlItem(id="HITL-01", phase="PH-7", header="h", question="q", why="w", options=[],
                    default="", blocking=True, status="OPEN", answer=None)
    bad = HitlItem(id="HITL-02", phase="PH-7", header="h", question="q", why="w", options=[],
                   default="", blocking=True, status="ANSWERED", answer=None)
    with pytest.raises(SwarmError) as excinfo:
        store.migrate_ledger(HitlLedger(items=[good, bad], phase_blockers={"PH-7": ["HITL-01"]}))
    assert excinfo.value.code is ErrorCode.E_INPUT
    assert store.records() == ()
    assert (tmp_path / "hitl.jsonl").read_bytes() == b""
    sub = tmp_path / "gates"
    sub.mkdir()
    fresh = _store(sub)
    with pytest.raises(SwarmError) as excinfo:
        fresh.migrate_ledger(HitlLedger(items=[good], phase_blockers={"PH-7": [123]}))  # type: ignore[list-item]
    assert excinfo.value.code is ErrorCode.E_INPUT
    assert fresh.records() == ()


def test_lone_surrogates_are_typed_errors(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    with pytest.raises(SwarmError) as excinfo:
        store.record_answer("HITL-01", "bad\ud800answer", "alice", "k-surrogate")
    assert excinfo.value.code is ErrorCode.E_INPUT
    assert not [r for r in store.records() if r.kind == "answer"]
    sub = tmp_path / "migratecase"
    sub.mkdir()
    fresh = _store(sub)
    item = HitlItem(id="HITL-01", phase="PH-7", header="h", question="bad\ud800question", why="w",
                    options=[], default="", blocking=True, status="OPEN", answer=None)
    with pytest.raises(SwarmError) as excinfo:
        fresh.migrate_ledger(HitlLedger(items=[item], phase_blockers={}))
    assert excinfo.value.code is ErrorCode.E_INPUT
    assert fresh.records() == ()
    obj = {"seq": 1, "prev_hash": "0" * 64, "hash": "0" * 64, "kind": "answer",
           "idempotency_key": "x", "item_id": "HITL-01", "answer": "bad\ud800", "approver": "alice"}
    (tmp_path / "hitl.jsonl").write_text(json.dumps(obj, ensure_ascii=True) + "\n", encoding="utf-8")
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_answer_and_migration_require_credential_proof(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    with pytest.raises(SwarmError) as excinfo:  # knowing the name "alice" is not a credential
        store.record_answer("HITL-01", "yes", "alice", "kp")
    assert excinfo.value.code is ErrorCode.E_POLICY
    with pytest.raises(SwarmError) as excinfo:
        store.record_answer("HITL-01", "yes", "alice", "kp", approver_proof="0" * 64)
    assert excinfo.value.code is ErrorCode.E_POLICY
    unproven = HitlLedgerStore(tmp_path / "hitl2.jsonl", signing_key=_KEY,
                               authorized_approvers=_APPROVERS, migrator="alice")
    with pytest.raises(SwarmError) as excinfo:
        unproven.migrate_ledger(default_ledger())
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert unproven.records() == ()
    assert store.get_answer("HITL-01") is None


def test_anchor_failure_rolls_back_append(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    path = tmp_path / "hitl.jsonl"
    before = path.read_bytes()
    original = store._write_anchor_locked

    def fail(record):
        raise OSError("simulated anchor ENOSPC")

    monkeypatch.setattr(store, "_write_anchor_locked", fail)
    with pytest.raises(OSError):
        store.record_answer("HITL-01", "yes", "alice", "ka", approver_proof=_proof("alice"))
    monkeypatch.setattr(store, "_write_anchor_locked", original)
    assert path.read_bytes() == before  # failed append truncated back, store not bricked
    assert not (tmp_path / "hitl.jsonl.pending").exists()  # anchor provably matches: no stale marker
    decision = store.record_answer("HITL-01", "yes", "alice", "ka", approver_proof=_proof("alice"))
    assert not decision.already_recorded
    assert store.get_answer("HITL-01") is not None


def _plant_pending(store: HitlLedgerStore, tmp_path: Path, last, start: int) -> Path:
    pending = tmp_path / "hitl.jsonl.pending"
    pending.write_text(json.dumps({
        "seq": last.seq, "head": last.hash, "prev_hash": last.prev_hash, "start": start,
        "mac": store._pending_mac(last.seq, last.hash, last.prev_hash, start),
    }, sort_keys=True) + "\n", encoding="utf-8")
    return pending


def test_pending_marker_cannot_roll_back_committed_record(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "no", "alice", "k-pend", approver_proof=_proof("alice"))
    path = tmp_path / "hitl.jsonl"
    last = store.records()[-1]
    data = path.read_bytes()
    start = len(data) - len(data.splitlines(keepends=True)[-1])
    pending = _plant_pending(store, tmp_path, last, start)
    anchor_before = (tmp_path / "hitl.jsonl.head").read_bytes()
    path.write_bytes(data[:start])  # committed record truncated away; anchor still at it
    with pytest.raises(HitlStoreCorruptError):
        store.records()  # pure read must surface desync, not roll the anchor back
    assert path.read_bytes() == data[:start]
    assert (tmp_path / "hitl.jsonl.head").read_bytes() == anchor_before
    assert pending.is_file()


def test_pending_with_restored_prev_anchor_cannot_roll_back_committed_record(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "no", "alice", "k-pend-rb", approver_proof=_proof("alice"))
    path = tmp_path / "hitl.jsonl"
    recs = store.records()
    last, prev = recs[-1], recs[-2]
    data = path.read_bytes()
    start = len(data) - len(data.splitlines(keepends=True)[-1])
    pending = _plant_pending(store, tmp_path, last, start)
    store._write_head_locked(prev.seq, prev.hash)  # attacker restores pre-append anchor
    path.write_bytes(data[:start])  # ...and truncates the committed record away
    with pytest.raises(HitlStoreCorruptError):
        store.records()  # restored .pending+.head must not legitimize the rollback
    assert path.read_bytes() == data[:start]  # bytes preserved for repair, nothing rewritten
    assert pending.is_file()


def test_legacy_genesis_not_upgraded_on_rolled_back_empty_chain_write(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    genesis = tmp_path / "hitl.jsonl.genesis"
    legacy_bytes = (json.dumps({"seq": 0, "head": "0" * 64, "mac": store._legacy_genesis_mac()},
                               sort_keys=True) + "\n").encode()
    genesis.write_bytes(legacy_bytes)
    (tmp_path / "hitl.jsonl").write_bytes(b"")
    (tmp_path / "hitl.jsonl.head").write_bytes(legacy_bytes)
    with pytest.raises(HitlStoreCorruptError):
        store.record_answer("HITL-01", "yes", "alice", "k-launder", approver_proof=_proof("alice"))
    assert genesis.read_bytes() == legacy_bytes  # write path did not launder/upgrade the marker


def test_pure_read_with_lagging_anchor_writes_nothing(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "yes", "alice", "k-read", approver_proof=_proof("alice"))
    path = tmp_path / "hitl.jsonl"
    recs = store.records()
    last, prev = recs[-1], recs[-2]
    data = path.read_bytes()
    start = len(data) - len(data.splitlines(keepends=True)[-1])
    _plant_pending(store, tmp_path, last, start)
    store._write_head_locked(prev.seq, prev.hash)  # crash between record fsync and anchor commit
    sidecars = {n: (tmp_path / n).read_bytes()
                for n in ("hitl.jsonl", "hitl.jsonl.head", "hitl.jsonl.genesis", "hitl.jsonl.pending")}
    with pytest.raises(HitlStoreCorruptError):
        store.records()  # lagging pre-append anchor is indistinguishable from rollback: fail closed
    assert {n: (tmp_path / n).read_bytes() for n in sidecars} == sidecars  # read mutated nothing


def test_legacy_genesis_marker_cannot_be_copied_to_head_and_upgrades_on_write(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    genesis = tmp_path / "hitl.jsonl.genesis"
    legacy = {"seq": 0, "head": "0" * 64, "mac": store._legacy_genesis_mac()}
    genesis.write_text(json.dumps(legacy, sort_keys=True) + "\n", encoding="utf-8")
    (tmp_path / "hitl.jsonl").write_bytes(b"")  # rollback to empty + genesis copied to head
    (tmp_path / "hitl.jsonl.head").write_text(genesis.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(HitlStoreCorruptError):
        store.records()
    sub = tmp_path / "upgrade"
    sub.mkdir()
    store2 = _store(sub)
    store2.migrate_ledger(default_ledger())
    genesis2 = sub / "hitl.jsonl.genesis"
    genesis2.write_text(json.dumps(legacy, sort_keys=True) + "\n", encoding="utf-8")
    store2.record_answer("HITL-01", "yes", "alice", "k-up", approver_proof=_proof("alice"))
    assert json.loads(genesis2.read_text(encoding="utf-8"))["mac"] == store2._genesis_mac()
    assert store2.get_answer("HITL-01") is not None


def test_legacy_genesis_pure_read_matches_write_without_mutating_on_lock(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    genesis = tmp_path / "hitl.jsonl.genesis"
    legacy = {"seq": 0, "head": "0" * 64, "mac": store._legacy_genesis_mac()}
    genesis.write_text(json.dumps(legacy, sort_keys=True) + "\n", encoding="utf-8")
    before = genesis.read_bytes()
    assert store.records()  # pure read accepts legacy on a non-empty chain
    assert genesis.read_bytes() == before  # ...without mutating it
    store.record_answer("HITL-01", "yes", "alice", "k-legacy-write", approver_proof=_proof("alice"))
    assert json.loads(genesis.read_text(encoding="utf-8"))["mac"] == store._genesis_mac()  # append upgrades


def test_pending_recovery_read_path_validates_genesis(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "yes", "alice", "k-pend-gen", approver_proof=_proof("alice"))
    recs = store.records()
    last, prev = recs[-1], recs[-2]
    data = (tmp_path / "hitl.jsonl").read_bytes()
    start = len(data) - len(data.splitlines(keepends=True)[-1])
    _plant_pending(store, tmp_path, last, start)
    store._write_head_locked(prev.seq, prev.hash)
    genesis = tmp_path / "hitl.jsonl.genesis"
    obj = json.loads(genesis.read_text(encoding="utf-8"))
    obj["mac"] = "0" * 64
    genesis.write_text(json.dumps(obj, sort_keys=True) + "\n", encoding="utf-8")
    with pytest.raises(HitlStoreCorruptError):
        store.records()  # in-memory pending resolution must still check genesis/anchor
