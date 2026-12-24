"""U34: append-only HITL ledger store — migration parity, typed clients, exactly-one answers."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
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
    migrator_token,
    parity_report,
    _APPROVER_PURPOSE,
    _MIGRATOR_PURPOSE,
    _ledger_content_digest,
    _record_hash,
)


# Ephemeral per-run key: never a shipped/public deterministic value (F-3).
_KEY = secrets.token_hex(32)
_APPROVERS = {"alice", "bob", "tester", "approver", "mallory"}


def _proof(name: str) -> str:
    # Bare static value for _TestStore translation / raw-store rejection tests
    # only; the public approval_token no longer mints bare tokens (F-49).
    return _record_hash({"approver": name.strip(), "purpose": _APPROVER_PURPOSE},
                        _KEY.strip().lower().encode())


def _migrator_proof(name: str) -> str:
    return _record_hash({"approver": name.strip(), "purpose": _MIGRATOR_PURPOSE},
                        _KEY.strip().lower().encode())


def _bound_proof(name: str, item_id: str, answer: str, key: str, store: str | None = None) -> str:
    payload: dict = {
        "kind": "answer", "idempotency_key": key, "item_id": item_id,
        "answer": answer}
    return approval_token(_KEY, name, payload=payload, store=store)


def _bound_migrator_proof(name: str, ledger, store: str | None = None) -> str:
    payload = (_ledger_content_digest(ledger) if store is None
               else {"store": store, "ledger_digest": _ledger_content_digest(ledger)})
    return migrator_token(_KEY, name, payload=payload)


def _store_id(path: Path) -> str:
    return str(path.resolve())


def _present_migrator_credential() -> str:
    # Explicit construction-time presentation for _TestStore (F-13): the only
    # bare migrator token _bound_migrator may translate. Calls that present
    # nothing (raw store, or a _TestStore whose presentation is cleared in a
    # rejection test) get no minted proof.
    return _migrator_proof("alice")


class _TestStore(HitlLedgerStore):
    """Authorized test caller: explicitly presents alice's credential (F-2, F-13).

    The bare migrator token is presented once, explicitly, at construction
    (``_present_migrator_credential``); _bound_migrator translates only that
    explicitly presented bare token (or an explicit bare token passed to the
    call) to the payload-bound proof for this exact call. A missing proof is
    never minted from nothing: without the construction-time presentation,
    migrate calls pass None through and the store rejects them, so proof
    enforcement on these paths is exercised rather than bypassed. Any other
    explicitly wrong proof is passed through untouched for rejection tests.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # F-18: no construction-time presented credential. A migrate call that
        # presents nothing transmits no fallback proof (its migrator_proof=None
        # default below is the per-call presentation); explicit None is rejected.

    def record_answer(self, item_id, answer, approver, idempotency_key, *, approver_proof=None):  # type: ignore[override]
        try:
            static = _proof(approver) if isinstance(approver, str) else None
        except Exception:  # noqa: BLE001 - let the store raise its typed error
            static = None
        if static is not None and approver_proof == static:
            try:
                approver_proof = _bound_proof(approver.strip(), item_id.strip(),
                                              answer.strip(), idempotency_key.strip(),
                                              store=_store_id(self.path))
            except Exception:  # noqa: BLE001 - let the store raise its typed error
                approver_proof = None
        return super().record_answer(item_id, answer, approver, idempotency_key,
                                     approver_proof=approver_proof)

    def _bound_migrator(self, ledger, migrator, approver, migrator_proof):
        effective = (migrator or approver or self._explicit_migrator or "alice").strip()
        # F-13: never mint a proof for a call that presented none. Only an
        # explicitly presented bare token (per-call, or the construction-time
        # presentation from _present_migrator_credential) is translated.
        presented = migrator_proof
        try:
            static = _migrator_proof(effective)
        except Exception:  # noqa: BLE001
            static = None
        if static is not None and presented == static:
            try:
                return _bound_migrator_proof(effective, ledger, store=_store_id(self.path))
            except Exception:  # noqa: BLE001 - let the store raise its typed error
                return None
        return presented

    def migrate_ledger(self, ledger, migrator=None, *, approver=None, migrator_proof=_migrator_proof("alice")):  # type: ignore[override]
        return super().migrate_ledger(ledger, migrator, approver=approver,
                                      migrator_proof=self._bound_migrator(ledger, migrator, approver, migrator_proof))

    def migrate_from_json(self, json_path, migrator=None, *, approver=None, migrator_proof=_migrator_proof("alice")):  # type: ignore[override]
        return super().migrate_from_json(json_path, migrator, approver=approver,
                                         migrator_proof=self._bound_migrator(load_ledger(json_path, json_path), migrator, approver, migrator_proof))


def _store(tmp_path: Path) -> HitlLedgerStore:
    return _TestStore(
        tmp_path / "hitl.jsonl", signing_key=_KEY,
        authorized_approvers=_APPROVERS, migrator="alice",
    )


def test_migration_parity_with_file_ledger(tmp_path: Path):
    ledger = default_ledger()
    json_path = tmp_path / "HITL_DECISIONS.json"
    save_json(ledger, json_path)
    # F-51: raw store with an explicit bound proof (no _TestStore translation).
    store = HitlLedgerStore(
        tmp_path / "hitl.jsonl", signing_key=_KEY,
        authorized_approvers=_APPROVERS, migrator="alice")
    proof = _bound_migrator_proof("alice", ledger, store=_store_id(tmp_path / "hitl.jsonl"))
    written = store.migrate_from_json(json_path, migrator="alice", migrator_proof=proof)
    assert written == len(ledger.items) + 1  # one item record each + one gates record
    report = parity_report(ledger, store)
    assert report.equal
    assert report.differing_phases == ()
    for phase in ledger.phase_blockers:
        assert open_blocking_ids(store.ledger_view(), phase) == open_blocking_ids(ledger, phase)
    # Idempotent: a second migration appends nothing.
    assert store.migrate_from_json(json_path, migrator="alice", migrator_proof=proof) == 0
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
                    "HITL-01", "answer", "approver", "shared-key",
                    approver_proof=_bound_proof("approver", "HITL-01", "answer", "shared-key",
                                                store=_store_id(path)))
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
    store.record_answer("HITL-01", "yes", "alice", "k1", approver_proof=_proof("alice"))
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
                "test-signing-key-0123456789abcdef", "test-signing-key-anything-else-123456",
                "runtime-signing-key-9f27c1a8b4d64e01", "runtime-signing-key-anything-else-123456",
                "TEST-SIGNING-KEY-0123456789ABCDEF", "  TeSt-SiGnInG-KeY-0123456789abcdef  ",
                "DEV-INSECURE-KEY-anything-else-123", "RUNTIME-SIGNING-KEY-9F27C1A8B4D64E01",
                hashlib.sha256(b"hitl-ledger-test-ephemeral-key").hexdigest().upper(),
                "  HITL-LEDGER-TEST-EPHEMERAL-KEY  "):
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
    mac = store._head_mac(obj["seq"], obj["hash"])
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
    digest = hashlib.sha256(_canon(item)).hexdigest()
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
    decision = store.record_answer("HITL-01", "yes", "alice", "ka", approver_proof=_proof("alice"))
    assert not decision.already_recorded
    assert store.get_answer("HITL-01") is not None


def test_bound_migrator_proof_alone_does_not_authorize_migrate(tmp_path: Path):
    store = HitlLedgerStore(tmp_path / "hitl.jsonl", signing_key=_KEY,
                            authorized_approvers=_APPROVERS, migrator="alice",
                            migrator_proof=_migrator_proof("alice"))  # bound proof is not a credential
    with pytest.raises(SwarmError) as excinfo:
        store.migrate_ledger(default_ledger())
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert store.records() == ()
    assert store.migrate_ledger(default_ledger(), migrator_proof=_bound_migrator_proof(
        "alice", default_ledger(), store=_store_id(tmp_path / "hitl.jsonl"))) > 0


def test_approver_and_migrator_tokens_are_domain_separated(tmp_path: Path):
    assert _proof("alice") != _migrator_proof("alice")
    store = HitlLedgerStore(tmp_path / "hitl.jsonl", signing_key=_KEY,
                            authorized_approvers=_APPROVERS, migrator="alice")
    with pytest.raises(SwarmError) as excinfo:  # approver token is not a migrator credential
        store.migrate_ledger(default_ledger(), migrator="alice", migrator_proof=_proof("alice"))
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert store.migrate_ledger(default_ledger(), migrator="alice",
                                migrator_proof=_bound_migrator_proof(
                                    "alice", default_ledger(), store=_store_id(tmp_path / "hitl.jsonl"))) > 0
    with pytest.raises(SwarmError) as excinfo:  # migrator token is not an approver credential
        store.record_answer("HITL-01", "yes", "alice", "k-dom",
                            approver_proof=_migrator_proof("alice"))
    assert excinfo.value.code is ErrorCode.E_POLICY


def test_torn_pending_forged_unsigned_anchor_does_not_legitimise(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "no", "alice", "k-forge", approver_proof=_proof("alice"))
    records = store.records()
    forged = {"seq": len(records) - 1, "head": records[-2].hash}  # no MAC: shape-only anchor
    (tmp_path / "hitl.jsonl.head").write_text(json.dumps(forged) + "\n", encoding="utf-8")
    (tmp_path / "hitl.jsonl.pending").write_bytes(b'{"seq": torn')
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_symlinked_data_file_is_refused_and_victim_untouched(tmp_path: Path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me", encoding="utf-8")
    (tmp_path / "hitl.jsonl").symlink_to(victim)
    with pytest.raises(HitlStoreCorruptError):
        _store(tmp_path).records()
    assert victim.read_text(encoding="utf-8") == "keep me" or victim.read_text(encoding="utf-8") == "keep me\n"


def test_torn_pending_genesis_rollback_does_not_rewrite_external_anchor(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "no", "alice", "k-rb", approver_proof=_proof("alice"))
    ext_before = store._read_external_anchor_locked()
    assert ext_before is not None and ext_before["seq"] > 0
    (tmp_path / "hitl.jsonl").write_bytes(b"")
    store._atomic_write_json_locked(store._anchor_path,
        {"seq": 0, "head": "0" * 64, "mac": store._head_mac(0, "0" * 64)})
    (tmp_path / "hitl.jsonl.pending").write_bytes(b'{"seq": torn')
    with pytest.raises(HitlStoreCorruptError):
        store.records()
    assert store._read_external_anchor_locked() == ext_before


def test_formerly_shipped_test_key_digest_rejected(tmp_path: Path):
    key = hashlib.sha256(b"hitl-ledger-test-ephemeral-key").hexdigest()
    store = HitlLedgerStore(tmp_path / "hitl.jsonl", signing_key=key, authorized_approvers=_APPROVERS)
    with pytest.raises(SwarmError) as excinfo:
        store.records()
    assert excinfo.value.code is ErrorCode.E_DEP


def test_deleting_jsonl_and_sidecars_but_init_is_rollback_not_fresh(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    for suffix in ("", ".head", ".genesis", ".pending"):
        (tmp_path / f"hitl.jsonl{suffix}").unlink(missing_ok=True)
    assert (tmp_path / "hitl.jsonl.init").is_file()
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_preexisting_empty_file_bootstraps(tmp_path: Path):
    (tmp_path / "hitl.jsonl").touch()
    store = _store(tmp_path)
    assert store.records() == ()
    store.migrate_ledger(default_ledger())
    assert len(store.records()) > 0


def test_torn_pending_marker_does_not_brick_intact_chain(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    (tmp_path / "hitl.jsonl.pending").write_bytes(b'{"seq": torn')
    assert len(store.records()) > 0
    assert not (tmp_path / "hitl.jsonl.pending").exists()


def test_lone_surrogate_proof_is_typed_e_policy(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    with pytest.raises(SwarmError) as excinfo:
        store.record_answer("HITL-01", "yes", "alice", "kp", approver_proof="bad\ud800proof")
    assert excinfo.value.code is ErrorCode.E_POLICY
    with pytest.raises(SwarmError) as excinfo:
        HitlLedgerStore(tmp_path / "h2.jsonl", signing_key=_KEY,
                        authorized_approvers=_APPROVERS).migrate_ledger(
                            default_ledger(), migrator="alice", migrator_proof="bad\ud800proof")
    assert excinfo.value.code is ErrorCode.E_POLICY


def test_unlink_data_file_during_append_preserves_record(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    path = tmp_path / "hitl.jsonl"
    original = store._write_anchor_locked

    def unlinking(record):
        path.unlink(missing_ok=True)
        return original(record)

    monkeypatch.setattr(store, "_write_anchor_locked", unlinking)
    decision = store.record_answer("HITL-01", "yes", "alice", "k-unlink", approver_proof=_proof("alice"))
    monkeypatch.setattr(store, "_write_anchor_locked", original)
    assert path.is_file()
    assert store.get_answer("HITL-01") is not None and store.get_answer("HITL-01").seq == decision.seq  # type: ignore[union-attr]


def test_stale_pending_marker_after_advance_is_cleared(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "yes", "alice", "k1", approver_proof=_proof("alice"))
    path = tmp_path / "hitl.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    recs = store.records()
    ans = recs[-1]
    start = sum(len(x) for x in lines[: ans.seq - 1])
    stale = {"seq": ans.seq, "head": ans.hash, "prev_hash": ans.prev_hash, "start": start,
             "mac": store._pending_mac(ans.seq, ans.hash, ans.prev_hash, start)}
    store.record_answer("HITL-02", "go", "alice", "k2", approver_proof=_proof("alice"))
    (tmp_path / "hitl.jsonl.pending").write_text(json.dumps(stale, sort_keys=True) + "\n", encoding="utf-8")
    assert len(store.records()) == len(recs) + 1
    assert not (tmp_path / "hitl.jsonl.pending").exists()


def test_deleting_all_sidecars_including_init_is_detected(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "no", "alice", "kdel", approver_proof=_proof("alice"))
    for p in tmp_path.glob("hitl.jsonl*"):
        p.unlink()
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_restored_genesis_sidecars_with_emptied_jsonl_is_detected(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "no", "alice", "kgen", approver_proof=_proof("alice"))
    path = tmp_path / "hitl.jsonl"
    path.write_bytes(b"")
    store._atomic_write_json_locked(store._anchor_path,
        {"seq": 0, "head": "0" * 64, "mac": store._head_mac(0, "0" * 64)})
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_predictable_tmp_symlink_not_followed(tmp_path: Path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me", encoding="utf-8")
    (tmp_path / f".hitl.jsonl.head.tmp.{os.getpid()}").symlink_to(victim)
    _store(tmp_path).migrate_ledger(default_ledger())
    assert victim.read_text(encoding="utf-8") == "keep me"


def test_lagging_external_anchor_without_pending_is_detected_not_repaired(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    ext = store._external_anchor_path
    lagging = ext.read_bytes()
    store.record_answer("HITL-01", "yes", "alice", "k-lag", approver_proof=_proof("alice"))
    ext.write_bytes(lagging)  # plain-read lag must fail closed, never silently advance
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_lagging_external_anchor_with_valid_pending_is_repaired(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    ext = store._external_anchor_path
    lagging = ext.read_bytes()
    store.record_answer("HITL-01", "yes", "alice", "k-lag2", approver_proof=_proof("alice"))
    recs = store.records()
    ans = recs[-1]
    lines = (tmp_path / "hitl.jsonl").read_bytes().splitlines(keepends=True)
    start = sum(len(x) for x in lines[: ans.seq - 1])
    # Crash landed the record + a valid intent marker, but not the external mirror.
    store._atomic_write_json_locked(store._pending_path, {
        "seq": ans.seq, "head": ans.hash, "prev_hash": ans.prev_hash, "start": start,
        "mac": store._pending_mac(ans.seq, ans.hash, ans.prev_hash, start)})
    ext.write_bytes(lagging)
    # F-96: head at the pending record + lagging predecessor external is the
    # routine crash window between the head and external writes; recovery
    # lands the MAC-valid pending record and advances both anchors.
    assert len(store.records()) == ans.seq
    assert store._read_external_anchor_locked()["seq"] == ans.seq
    assert not (tmp_path / "hitl.jsonl.pending").exists()


def test_deleted_external_anchor_fails_closed(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "yes", "alice", "k-extdel", approver_proof=_proof("alice"))
    store._external_anchor_path.unlink()
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_empty_store_with_genesis_sidecars_and_deleted_external_fails_closed(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "no", "alice", "k-f11", approver_proof=_proof("alice"))
    path = tmp_path / "hitl.jsonl"
    path.write_bytes(b"corrupt-bytes-not-json\n")
    store._atomic_write_json_locked(store._anchor_path,
        {"seq": 0, "head": "0" * 64, "mac": store._head_mac(0, "0" * 64)})
    store._atomic_write_json_locked(store._init_path,
        {"seq": 0, "head": "0" * 64, "mac": store._init_mac(0, "0" * 64)})
    store._external_anchor_path.unlink()
    (tmp_path / "hitl.jsonl.pending").write_bytes(b'{"seq": torn')
    with pytest.raises(HitlStoreCorruptError):
        store.records()
    assert path.read_bytes() == b"corrupt-bytes-not-json\n"  # never truncated to a fresh chain


def test_raw_store_rejects_missing_and_bare_static_proofs(tmp_path: Path):
    # F-5: the raw store (no _TestStore translation) must reject a missing
    # proof and a legacy bare static token on both paths, appending nothing.
    path = tmp_path / "hitl.jsonl"
    raw = HitlLedgerStore(path, signing_key=_KEY, authorized_approvers=_APPROVERS)
    ledger = default_ledger()
    for proof in (None, _migrator_proof("alice")):
        with pytest.raises(SwarmError) as excinfo:
            raw.migrate_ledger(ledger, migrator="alice", migrator_proof=proof)
        assert excinfo.value.code is ErrorCode.E_POLICY
    assert raw.records() == ()
    proof = _bound_migrator_proof("alice", ledger, store=_store_id(path))
    raw.migrate_ledger(ledger, migrator="alice", migrator_proof=proof)
    n0 = len(raw.records())
    for bad in (None, _proof("alice")):
        with pytest.raises(SwarmError) as excinfo:
            raw.record_answer("HITL-01", "yes", "alice", "raw-k", approver_proof=bad)
        assert excinfo.value.code is ErrorCode.E_POLICY
    assert len(raw.records()) == n0
    # Control: the payload-bound proof is accepted by the raw store.
    good = _bound_proof("alice", "HITL-01", "yes", "raw-k", store=_store_id(path))
    assert not raw.record_answer("HITL-01", "yes", "alice", "raw-k", approver_proof=good).already_recorded


def test_pending_marker_from_missing_generation_incarnation_is_not_legitimised(tmp_path: Path):
    # F-4: a marker minted when generation was missing (gen="") must not
    # verify after the .gen marker is deleted, even at the same path/inodes.
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    lagging = (tmp_path / "hitl.jsonl.head").read_bytes()
    store.record_answer("HITL-01", "yes", "alice", "k-gen", approver_proof=_proof("alice"))
    recs = store.records()
    ans = recs[-1]
    lines = (tmp_path / "hitl.jsonl").read_bytes().splitlines(keepends=True)
    start = sum(len(x) for x in lines[: ans.seq - 1])
    parent_dev, parent_ino = store._parent_identity()
    fst = (tmp_path / "hitl.jsonl").stat()
    coerced = _record_hash(
        {"purpose": "hitl-pending", "store": _store_id(tmp_path / "hitl.jsonl"),
         "seq": ans.seq, "head": ans.hash, "prev_hash": ans.prev_hash, "start": start,
         "parent_dev": parent_dev, "parent_ino": parent_ino,
         "file_dev": fst.st_dev, "file_ino": fst.st_ino, "gen": ""},
        _KEY.strip().lower().encode())
    (tmp_path / "hitl.jsonl.pending").write_text(
        json.dumps({"seq": ans.seq, "head": ans.hash, "prev_hash": ans.prev_hash,
                    "start": start, "mac": coerced}, sort_keys=True) + "\n", encoding="utf-8")
    (tmp_path / "hitl.jsonl.head").write_bytes(lagging)  # anchor one-behind, as after a crash
    store._generation_path.unlink()
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_static_and_replayed_and_expired_proofs_are_rejected(tmp_path: Path):
    plain = HitlLedgerStore(tmp_path / "hitl.jsonl", signing_key=_KEY, authorized_approvers=_APPROVERS)
    plain.migrate_ledger(default_ledger(), migrator="alice",
                         migrator_proof=_bound_migrator_proof(
                             "alice", default_ledger(), store=_store_id(tmp_path / "hitl.jsonl")))
    with pytest.raises(SwarmError) as excinfo:  # bare static token no longer accepted
        plain.record_answer("HITL-01", "yes", "alice", "k-static", approver_proof=_proof("alice"))
    assert excinfo.value.code is ErrorCode.E_POLICY
    observed = _bound_proof("alice", "HITL-01", "yes", "k-obs",
                            store=_store_id(tmp_path / "hitl.jsonl"))
    with pytest.raises(SwarmError) as excinfo:  # replay for a different answer
        plain.record_answer("HITL-01", "no", "alice", "k-obs", approver_proof=observed)
    assert excinfo.value.code is ErrorCode.E_POLICY
    with pytest.raises(SwarmError) as excinfo:  # replay for a different item
        plain.record_answer("HITL-02", "yes", "alice", "k-obs", approver_proof=observed)
    assert excinfo.value.code is ErrorCode.E_POLICY
    expired = approval_token(_KEY, "alice", payload={
        "kind": "answer", "idempotency_key": "k-exp", "item_id": "HITL-01",
        "answer": "yes"},
        store=_store_id(tmp_path / "hitl.jsonl"), expires_at=1)
    with pytest.raises(SwarmError) as excinfo:
        plain.record_answer("HITL-01", "yes", "alice", "k-exp", approver_proof=expired)
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert plain.get_answer("HITL-01") is None
    # The correctly bound proof still works.
    plain.record_answer("HITL-01", "yes", "alice", "k-obs", approver_proof=observed)
    assert plain.get_answer("HITL-01") is not None


def test_migrator_proof_is_bound_to_ledger_content(tmp_path: Path):
    plain = HitlLedgerStore(tmp_path / "hitl.jsonl", signing_key=_KEY, authorized_approvers=_APPROVERS)
    forged = HitlLedger(items=[HitlItem(id="HITL-01", phase="PH-7", header="x", question="q",
                                        why="w", options=[], default="", blocking=True,
                                        status="ANSWERED", answer="forged yes")], phase_blockers={})
    with pytest.raises(SwarmError) as excinfo:  # bare static migrator token
        plain.migrate_ledger(forged, migrator="alice", migrator_proof=_migrator_proof("alice"))
    assert excinfo.value.code is ErrorCode.E_POLICY
    with pytest.raises(SwarmError) as excinfo:  # bound to a different ledger's content
        plain.migrate_ledger(forged, migrator="alice",
                             migrator_proof=_bound_migrator_proof(
                                 "alice", default_ledger(), store=_store_id(tmp_path / "hitl.jsonl")))
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert plain.records() == ()
    assert plain.migrate_ledger(forged, migrator="alice",
                                migrator_proof=_bound_migrator_proof(
                                    "alice", forged, store=_store_id(tmp_path / "hitl.jsonl"))) > 0


def test_external_anchor_failure_rolls_back_append(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    original = store._write_external_anchor_locked

    def fail(seq, head):
        raise OSError("simulated external anchor failure")

    monkeypatch.setattr(store, "_write_external_anchor_locked", fail)
    with pytest.raises(OSError):
        store.record_answer("HITL-01", "yes", "alice", "k-extfail", approver_proof=_proof("alice"))
    monkeypatch.setattr(store, "_write_external_anchor_locked", original)
    assert not [r for r in store.records() if r.kind == "answer"]  # rolled back, not bricked


def test_atomic_write_fsyncs_target_dir(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    seen: list[object] = []
    monkeypatch.setattr(store, "_fsync_dir_locked", lambda d=None: seen.append(d))
    target = tmp_path / "elsewhere" / "anchor.json"
    target.parent.mkdir()
    store._atomic_write_json_locked(target, {"seq": 0})
    assert seen == [target.parent]  # not the store dir


def test_corrupt_chain_recovery_parses_at_most_anchor_prefix(tmp_path: Path, monkeypatch):
    import swarm.hitl_ledger_store as mod

    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    path = tmp_path / "hitl.jsonl"
    path.write_bytes(b"X" + path.read_bytes()[1:])  # corrupt first record
    (tmp_path / "hitl.jsonl.pending").write_bytes(b'{"seq": torn')
    calls = 0
    real_parse = mod._parse

    def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(mod, "_parse", counting)
    with pytest.raises(HitlStoreCorruptError):
        store.records()
    assert calls <= 3  # full parse + anchor prefix, not one per line boundary (O(n^2))


def test_preexisting_file_permissions_tightened_to_0600(tmp_path: Path):
    path = tmp_path / "hitl.jsonl"
    path.touch()
    path.chmod(0o644)
    store = _store(tmp_path)
    store.records()
    assert path.stat().st_mode & 0o777 == 0o600
    store.migrate_ledger(default_ledger())
    assert path.stat().st_mode & 0o777 == 0o600


def test_permissions_tightened_before_flock(tmp_path: Path, monkeypatch):
    import swarm.hitl_ledger_store as mod

    path = tmp_path / "hitl.jsonl"
    path.touch()
    path.chmod(0o644)
    modes_at_flock: list[int] = []
    real_flock = mod.fcntl.flock

    def recording_flock(fd, op):
        modes_at_flock.append(os.fstat(fd).st_mode & 0o777)
        return real_flock(fd, op)

    monkeypatch.setattr(mod.fcntl, "flock", recording_flock)
    _store(tmp_path).records()
    assert modes_at_flock and all(m == 0o600 for m in modes_at_flock)


def test_raw_ephemeral_seed_key_rejected(tmp_path: Path):
    store = HitlLedgerStore(tmp_path / "hitl.jsonl",
                            signing_key="hitl-ledger-test-ephemeral-key",
                            authorized_approvers=_APPROVERS)
    with pytest.raises(SwarmError) as excinfo:
        store.records()
    assert excinfo.value.code is ErrorCode.E_DEP


def test_first_append_anchor_failure_rolls_back_to_genesis(tmp_path: Path, monkeypatch):
    sub = tmp_path / "first"
    sub.mkdir()
    store = _store(sub)
    original = store._write_external_anchor_locked

    def fail_first(seq, head):
        if seq == 1:
            raise OSError("simulated external anchor failure on first append")
        return original(seq, head)

    monkeypatch.setattr(store, "_write_external_anchor_locked", fail_first)
    with pytest.raises(OSError):
        store.migrate_ledger(default_ledger())
    monkeypatch.setattr(store, "_write_external_anchor_locked", original)
    assert store.records() == ()  # rolled back to genesis, not bricked on init desync
    assert store.migrate_ledger(default_ledger()) > 0
    assert len(store.records()) > 0


def test_torn_pending_transplanted_sibling_record_not_legitimised(tmp_path: Path):
    victim_dir, sibling_dir = tmp_path / "victim", tmp_path / "sibling"
    victim_dir.mkdir(), sibling_dir.mkdir()
    victim, sibling = _store(victim_dir), _store(sibling_dir)
    victim.migrate_ledger(default_ledger())
    sibling.migrate_ledger(default_ledger())
    sibling.record_answer("HITL-01", "sibling answer", "alice", "sib-key",
                          approver_proof=_proof("alice"))
    sib_lines = (sibling_dir / "hitl.jsonl").read_bytes().splitlines(keepends=True)
    sib_rec = sibling.records()[-1]
    anchors_before = {
        p: p.read_bytes() for p in (
            victim_dir / "hitl.jsonl.head", victim_dir / "hitl.jsonl.init",
            victim._external_anchor_path)
    }
    start = (victim_dir / "hitl.jsonl").stat().st_size
    with (victim_dir / "hitl.jsonl").open("ab") as fh:
        fh.write(sib_lines[-1])
    (victim_dir / "hitl.jsonl.pending").write_bytes(b'{"seq": torn')
    with pytest.raises(HitlStoreCorruptError):
        victim.records()
    assert all(p.read_bytes() == b for p, b in anchors_before.items())
    # A valid pending marker copied verbatim from the sibling is not bound to
    # this store either and must not legitimise the transplant.
    sibling._atomic_write_json_locked(sibling._pending_path, {
        "seq": sib_rec.seq, "head": sib_rec.hash, "prev_hash": sib_rec.prev_hash, "start": start,
        "mac": sibling._pending_mac(sib_rec.seq, sib_rec.hash, sib_rec.prev_hash, start)})
    (victim_dir / "hitl.jsonl.pending").write_bytes((sibling_dir / "hitl.jsonl.pending").read_bytes())
    with pytest.raises(HitlStoreCorruptError):
        victim.records()
    assert all(p.read_bytes() == b for p, b in anchors_before.items())


def test_stale_external_anchor_blocks_bootstrap_after_parent_recreated(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "yes", "alice", "k-stale", approver_proof=_proof("alice"))
    ext_path = store._external_anchor_path
    obj = json.loads(ext_path.read_text(encoding="utf-8"))
    assert obj["seq"] > 0
    # Simulate a recreated parent directory: MAC-valid anchor, now-stale parent identity.
    obj["parent_ino"] += 1
    payload = {k: obj[k] for k in ("store", "parent_dev", "parent_ino", "seq", "head")}
    obj["mac"] = store._external_mac(payload)
    ext_path.write_text(json.dumps(obj, sort_keys=True) + "\n", encoding="utf-8")
    for p in tmp_path.glob("hitl.jsonl*"):
        p.unlink()
    with pytest.raises(HitlStoreCorruptError):
        store.records()
    assert json.loads(ext_path.read_text(encoding="utf-8"))["seq"] == obj["seq"]  # not overwritten


def test_proofs_are_bound_to_store_identity(tmp_path: Path):
    a_dir, b_dir = tmp_path / "a", tmp_path / "b"
    a_dir.mkdir(), b_dir.mkdir()
    a_path, b_path = a_dir / "hitl.jsonl", b_dir / "hitl.jsonl"
    store_a = HitlLedgerStore(a_path, signing_key=_KEY, authorized_approvers=_APPROVERS)
    store_b = HitlLedgerStore(b_path, signing_key=_KEY, authorized_approvers=_APPROVERS)
    ledger = default_ledger()
    # Migrator proof issued for store A must not migrate store B (same ledger, same key).
    proof_a = _bound_migrator_proof("alice", ledger, store=_store_id(a_path))
    with pytest.raises(SwarmError) as excinfo:
        store_b.migrate_ledger(ledger, migrator="alice", migrator_proof=proof_a)
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert store_b.records() == ()
    assert store_a.migrate_ledger(ledger, migrator="alice", migrator_proof=proof_a) > 0
    assert store_b.migrate_ledger(ledger, migrator="alice",
                                  migrator_proof=_bound_migrator_proof(
                                      "alice", ledger, store=_store_id(b_path))) > 0
    # Answer proof issued for store A must not answer on store B (same payload, same key).
    answer_proof_a = _bound_proof("alice", "HITL-01", "yes", "k-xstore", store=_store_id(a_path))
    with pytest.raises(SwarmError) as excinfo:
        store_b.record_answer("HITL-01", "yes", "alice", "k-xstore", approver_proof=answer_proof_a)
    assert excinfo.value.code is ErrorCode.E_POLICY
    assert store_b.get_answer("HITL-01") is None
    store_a.record_answer("HITL-01", "yes", "alice", "k-xstore", approver_proof=answer_proof_a)
    assert store_a.get_answer("HITL-01") is not None


def test_whitespace_padded_key_is_same_key_as_unpadded(tmp_path: Path):
    path = tmp_path / "hitl.jsonl"
    padded = HitlLedgerStore(path, signing_key=f"  {_KEY}\t", authorized_approvers=_APPROVERS)
    assert padded._key() == _KEY.encode()
    plain = HitlLedgerStore(path, signing_key=_KEY, authorized_approvers=_APPROVERS)
    assert plain._key() == padded._key()


def test_mixed_case_key_is_strip_only_not_lowered(tmp_path: Path):
    # F-71: predecessor record/anchor MACs used the strip-only key.
    path = tmp_path / "hitl.jsonl"
    mixed = "AbC9dEf0123456789AbC9dEf0123456789"
    store = HitlLedgerStore(path, signing_key=f"  {mixed}  ", authorized_approvers=_APPROVERS)
    assert store._key() == mixed.encode()
    assert store._key() != HitlLedgerStore(
        path, signing_key=mixed.lower(), authorized_approvers=_APPROVERS)._key()


def test_content_digest_is_full_sha256(tmp_path: Path):
    from swarm.hitl_ledger_store import _content_digest
    assert len(_content_digest({"a": 1})) == 64
    assert len(_ledger_content_digest(default_ledger())) == 64


def test_head_and_init_macs_are_purpose_bound_not_store_bound(tmp_path: Path):
    # F-72: purpose-separated but relocation-safe (no store-path binding).
    import shutil
    a_dir, b_dir = tmp_path / "ha", tmp_path / "hb"
    a_dir.mkdir(), b_dir.mkdir()
    store_a, store_b = _store(a_dir), _store(b_dir)
    head = "0" * 64
    assert store_a._head_mac(0, head) == store_b._head_mac(0, head)
    assert store_a._init_mac(0, head) == store_b._init_mac(0, head)
    assert store_a._head_mac(0, head) != store_a._init_mac(0, head)
    store_a.records()
    moved = tmp_path / "moved"
    shutil.move(str(a_dir), str(moved))
    assert HitlLedgerStore(moved / "hitl.jsonl", signing_key=_KEY,
                           authorized_approvers=_APPROVERS).records() == ()


def test_seq0_stale_external_anchor_blocks_bootstrap(tmp_path: Path):
    store = _store(tmp_path)
    store.records()  # bootstrap: external anchor at seq 0
    ext_path = store._external_anchor_path
    obj = json.loads(ext_path.read_text(encoding="utf-8"))
    assert obj["seq"] == 0
    obj["parent_ino"] += 1
    payload = {k: obj[k] for k in ("store", "parent_dev", "parent_ino", "seq", "head")}
    obj["mac"] = store._external_mac(payload)
    ext_path.write_text(json.dumps(obj, sort_keys=True) + "\n", encoding="utf-8")
    for p in tmp_path.glob("hitl.jsonl*"):
        p.unlink()
    with pytest.raises(HitlStoreCorruptError):
        store.records()
    assert json.loads(ext_path.read_text(encoding="utf-8"))["seq"] == 0  # not overwritten


def test_full_file_transplant_from_sibling_store_rejected(tmp_path: Path):
    # F-27: record hash + attestation must be store-bound, so a verbatim copy
    # of a sibling store's JSONL+sidecars (even with B's external anchor
    # pointing at the transplanted head) fails verification in B.
    a_dir, b_dir = tmp_path / "ta", tmp_path / "tb"
    a_dir.mkdir(), b_dir.mkdir()
    store_a, store_b = _store(a_dir), _store(b_dir)
    store_b.records()  # bootstrap B (its own external anchor + sidecars)
    store_a.migrate_ledger(default_ledger())
    store_a.record_answer("HITL-01", "yes", "alice", "k-transplant", approver_proof=_proof("alice"))
    recs_a = store_a.records()
    for suffix in ("", ".head", ".init", ".genesis"):
        (b_dir / f"hitl.jsonl{suffix}").write_bytes((a_dir / f"hitl.jsonl{suffix}").read_bytes())
    with store_b._locked(exclusive=True):
        store_b._write_external_anchor_locked(len(recs_a), recs_a[-1].hash)
    with pytest.raises(HitlStoreCorruptError):
        store_b.records()


def test_divergent_valid_pending_does_not_let_chain_pass_silently(tmp_path: Path):
    # F-24: a MAC-valid pending claiming a different record than the landed
    # chain must fail closed, not be cleared as a harmless stale marker.
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "yes", "alice", "k-div", approver_proof=_proof("alice"))
    recs = store.records()
    last = recs[-1]
    store._atomic_write_json_locked(store._pending_path, {
        "seq": last.seq, "head": "f" * 64, "prev_hash": last.prev_hash, "start": 0,
        "mac": store._pending_mac(last.seq, "f" * 64, last.prev_hash, 0)})
    with pytest.raises(HitlStoreCorruptError):
        store.records()
    assert (tmp_path / "hitl.jsonl.pending").is_file()  # not silently cleared


def test_mixed_case_padded_key_proofs_verify_end_to_end(tmp_path: Path):
    # F-40: tokens minted with the same mixed-case/padded key given to the store must verify.
    key = "  AbC9dEf0MixedCaseKey0123456789  "
    path = tmp_path / "hitl.jsonl"
    store = HitlLedgerStore(path, signing_key=key, authorized_approvers=_APPROVERS)
    ledger = default_ledger()
    migrator_payload = {"store": _store_id(path), "ledger_digest": _ledger_content_digest(ledger)}
    assert store.migrate_ledger(
        ledger, migrator="alice",
        migrator_proof=migrator_token(key, "alice", payload=migrator_payload)) > 0
    answer_payload = {"kind": "answer", "idempotency_key": "k-mixed", "item_id": "HITL-01",
                      "answer": "yes"}
    # str and bytes spellings of the same padded/mixed-case key mint identical proofs.
    assert approval_token(key, "alice", payload=answer_payload, store=_store_id(path)) == \
        approval_token(key.encode(), "alice", payload=answer_payload, store=_store_id(path))
    decision = store.record_answer(
        "HITL-01", "yes", "alice", "k-mixed",
        approver_proof=approval_token(key, "alice", payload=answer_payload, store=_store_id(path)))
    assert not decision.already_recorded
    assert store.get_answer("HITL-01") is not None


def test_replayed_pending_from_previous_incarnation_not_legitimised(tmp_path: Path):
    # F-41: a pending marker + record captured in a prior incarnation at the same
    # path must not be re-anchored after reset + identical re-migration.
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "yes", "alice", "k-replay", approver_proof=_proof("alice"))
    path = tmp_path / "hitl.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    ans = store.records()[-1]
    start = sum(len(x) for x in lines[: ans.seq - 1])
    store._atomic_write_json_locked(store._pending_path, {
        "seq": ans.seq, "head": ans.hash, "prev_hash": ans.prev_hash, "start": start,
        "mac": store._pending_mac(ans.seq, ans.hash, ans.prev_hash, start)})
    captured_line = lines[-1]
    captured_pending = (tmp_path / "hitl.jsonl.pending").read_bytes()
    ext_path = store._external_anchor_path
    for p in tmp_path.glob("hitl.jsonl*"):
        p.unlink()
    ext_path.unlink(missing_ok=True)
    fresh = _store(tmp_path)
    fresh.migrate_ledger(default_ledger())
    anchors_before = {
        p: p.read_bytes() for p in (
            tmp_path / "hitl.jsonl.head", tmp_path / "hitl.jsonl.init", fresh._external_anchor_path)
    }
    with path.open("ab") as fh:
        fh.write(captured_line)
    (tmp_path / "hitl.jsonl.pending").write_bytes(captured_pending)
    with pytest.raises(HitlStoreCorruptError):
        fresh.records()
    assert all(p.read_bytes() == b for p, b in anchors_before.items())


def test_surviving_generation_is_prior_incarnation_evidence_f8(tmp_path: Path):
    # F-8/F-91: wipe everything except .gen (in-place truncate keeps the
    # inode). A MAC-valid gen-only empty store completes its interrupted
    # bootstrap under the surviving generation, but that completion must
    # not legitimise a captured pending marker/record from the prior
    # incarnation: planting them still fails closed.
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "yes", "alice", "k-f8", approver_proof=_proof("alice"))
    path = tmp_path / "hitl.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    ans = store.records()[-1]
    start = sum(len(x) for x in lines[: ans.seq - 1])
    store._atomic_write_json_locked(store._pending_path, {
        "seq": ans.seq, "head": ans.hash, "prev_hash": ans.prev_hash, "start": start,
        "mac": store._pending_mac(ans.seq, ans.hash, ans.prev_hash, start)})
    captured_line = lines[-1]
    captured_pending = (tmp_path / "hitl.jsonl.pending").read_bytes()
    inode_before = path.stat().st_ino
    path.write_bytes(b"")
    assert path.stat().st_ino == inode_before
    for suffix in (".head", ".genesis", ".init", ".pending"):
        (tmp_path / f"hitl.jsonl{suffix}").unlink(missing_ok=True)
    store._external_anchor_path.unlink(missing_ok=True)
    assert (tmp_path / "hitl.jsonl.gen").is_file()
    assert store.records() == ()  # F-91: gen-only completion, no records erasable beyond the already-wiped file
    with path.open("ab") as fh:
        fh.write(captured_line)
    (tmp_path / "hitl.jsonl.pending").write_bytes(captured_pending)
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_genesis_head_without_external_anchor_fails_closed_f9(tmp_path: Path):
    # F-9: emptied JSONL + MAC-valid genesis .head, .init/.genesis removed,
    # external anchor deleted: no genesis-head tolerance, must fail closed.
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "no", "alice", "k-f9", approver_proof=_proof("alice"))
    (tmp_path / "hitl.jsonl").write_bytes(b"")
    store._atomic_write_json_locked(store._anchor_path,
        {"seq": 0, "head": "0" * 64, "mac": store._head_mac(0, "0" * 64)})
    (tmp_path / "hitl.jsonl.init").unlink(missing_ok=True)
    (tmp_path / "hitl.jsonl.genesis").unlink(missing_ok=True)
    # F-98: also delete .gen so the survivors are not a bootstrap prefix
    # (gen+head alone is now completed as an interrupted bootstrap).
    store._generation_path.unlink(missing_ok=True)
    store._external_anchor_path.unlink()
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_round3_reserved_payload_storeless_and_sidecar_deletion_refused(tmp_path: Path):
    # F-99: reserved payload keys are accepted legacy minting input (explicit
    # kwargs win); the unbound form mints the bare legacy token.
    for reserved in ("store", "expires_at", "payload_digest", "approver", "purpose"):
        assert isinstance(approval_token(_KEY, "alice", payload={reserved: "x"}), str)
    assert approval_token(_KEY, "alice", payload={"store": "s"}) == \
        approval_token(_KEY, "alice", store="s")
    path = tmp_path / "hitl.jsonl"
    raw = HitlLedgerStore(path, signing_key=_KEY, authorized_approvers=_APPROVERS)
    ledger = default_ledger()
    # F-99: store-less bound migrator/answer tokens dual-verify as legacy.
    assert raw.migrate_ledger(ledger, migrator="alice",
                              migrator_proof=_bound_migrator_proof("alice", ledger)) > 0
    raw.record_answer("HITL-01", "yes", "alice", "k-storeless",
                      approver_proof=_bound_proof("alice", "HITL-01", "yes", "k-storeless"))
    # F-36: deleting both .init/.external on a modern store fails closed.
    raw.record_answer("HITL-01", "yes", "alice", "k-sidecar",
                      approver_proof=_bound_proof("alice", "HITL-01", "yes", "k-sidecar", store=_store_id(path)))
    (tmp_path / "hitl.jsonl.init").unlink()
    raw._external_anchor_path.unlink()
    with pytest.raises(HitlStoreCorruptError):
        raw.records()


def test_empty_chain_seq0_head_only_heal_fails_closed_f89(tmp_path: Path):
    # F-89: truncate to empty, restore a captured seq-0 .head, delete
    # .init/.external/.gen (genesis survives): absent sidecars fail closed
    # instead of being healed as a fresh empty store.
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "no", "alice", "k-f89", approver_proof=_proof("alice"))
    (tmp_path / "hitl.jsonl").write_bytes(b"")
    store._atomic_write_json_locked(store._anchor_path,
        {"seq": 0, "head": "0" * 64, "mac": store._head_mac(0, "0" * 64)})
    (tmp_path / "hitl.jsonl.init").unlink()
    store._external_anchor_path.unlink()
    store._generation_path.unlink()
    assert (tmp_path / "hitl.jsonl.genesis").is_file()
    with pytest.raises(HitlStoreCorruptError):
        store.records()


def test_legacy_pending_marker_fails_closed_f90(tmp_path: Path):
    # F-90: a purpose-only legacy pending MAC (legacy strip key, no gen or
    # anchor binding) must not recover on a modern store.
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    store.record_answer("HITL-01", "yes", "alice", "k-f90", approver_proof=_proof("alice"))
    ans = store.records()[-1]
    lines = (tmp_path / "hitl.jsonl").read_bytes().splitlines(keepends=True)
    start = sum(len(x) for x in lines[: ans.seq - 1])
    legacy_mac = _record_hash(
        {"purpose": "hitl-pending", "seq": ans.seq, "head": ans.hash,
         "prev_hash": ans.prev_hash, "start": start},
        store._legacy_strip_key() or store._key())
    (tmp_path / "hitl.jsonl.pending").write_text(json.dumps(
        {"seq": ans.seq, "head": ans.hash, "prev_hash": ans.prev_hash,
         "start": start, "mac": legacy_mac}, sort_keys=True) + "\n", encoding="utf-8")
    with pytest.raises(HitlStoreCorruptError):
        store.records()
    assert (tmp_path / "hitl.jsonl.pending").is_file()


def test_gen_only_interrupted_bootstrap_completes_f91(tmp_path: Path):
    # F-91: crash after the .gen write, before .head: the next open
    # completes the bootstrap under the surviving generation.
    store = _store(tmp_path)
    assert store.records() == ()  # completed bootstrap
    for suffix in (".head", ".genesis", ".init"):
        (tmp_path / f"hitl.jsonl{suffix}").unlink()
    store._external_anchor_path.unlink()
    assert store._generation_id()
    assert _store(tmp_path).records() == ()
    assert (tmp_path / "hitl.jsonl.head").is_file()
    assert (tmp_path / "hitl.jsonl.init").is_file()
    assert store._external_anchor_path.is_file()


def test_landed_pending_both_anchors_at_predecessor_recovers_f96(tmp_path: Path):
    # Crash after the record append but before _write_anchor_locked: head
    # and external anchors still at the predecessor, valid pending marker.
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    lag_head = (tmp_path / "hitl.jsonl.head").read_bytes()
    lag_ext = store._external_anchor_path.read_bytes()
    store.record_answer("HITL-01", "yes", "alice", "k-f96", approver_proof=_proof("alice"))
    ans = store.records()[-1]
    lines = (tmp_path / "hitl.jsonl").read_bytes().splitlines(keepends=True)
    start = sum(len(x) for x in lines[: ans.seq - 1])
    store._atomic_write_json_locked(store._pending_path, {
        "seq": ans.seq, "head": ans.hash, "prev_hash": ans.prev_hash, "start": start,
        "mac": store._pending_mac(ans.seq, ans.hash, ans.prev_hash, start)})
    (tmp_path / "hitl.jsonl.head").write_bytes(lag_head)
    store._external_anchor_path.write_bytes(lag_ext)
    assert len(store.records()) == ans.seq
    assert not (tmp_path / "hitl.jsonl.pending").exists()
    assert json.loads((tmp_path / "hitl.jsonl.head").read_text(encoding="utf-8"))["seq"] == ans.seq


def test_interrupted_bootstrap_prefixes_complete_f98(tmp_path: Path):
    # Crash after each bootstrap sidecar write: the surviving prefix
    # (gen[, head[, genesis[, init]]]) on an empty file completes.
    cases = [
        (".genesis", ".init", ".external"),  # crash after .head
        (".init", ".external"),  # crash after .genesis
        (".external",),  # crash after .init
    ]
    # suffix deletions are applied to a completed bootstrap, leaving the
    # prefix written before a crash at that point; ".external" appears in
    # the store path attr, handled by suffix below.
    for i, drop in enumerate(cases):
        sub = tmp_path / f"case{i}"
        sub.mkdir()
        st = _store(sub)
        assert st.records() == ()
        for suffix in drop:
            if suffix == ".external":
                st._external_anchor_path.unlink()
            else:
                (sub / f"hitl.jsonl{suffix}").unlink()
        assert _store(sub).records() == ()
        assert st._external_anchor_path.is_file()
