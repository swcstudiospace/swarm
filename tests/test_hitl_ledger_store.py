"""U34: append-only HITL ledger store — migration parity, typed clients, exactly-one answers."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.hitl_ledger import default_ledger, gate, load_ledger, open_blocking_ids, save_json
from swarm.hitl_ledger_store import (
    DeferredSubstrateTransport,
    HitlLedgerClient,
    HitlLedgerStore,
    HitlStoreCorruptError,
    AnswerRequest,
    parity_report,
)


def _store(tmp_path: Path) -> HitlLedgerStore:
    return HitlLedgerStore(tmp_path / "hitl.jsonl")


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
        store.record_answer(item_id, "answered in test", "tester", f"key-{item_id}")
    gate(store.ledger_view(), blocking_phase)  # no longer blocked
    assert not parity_report(ledger, store).equal  # views now legitimately diverge


def test_record_answer_exactly_one_under_thread_hammer(tmp_path: Path):
    path = tmp_path / "hitl.jsonl"
    # Separate store instances per thread exercise the flock path, not just the thread lock.
    results: list[object] = []
    errors: list[BaseException] = []

    def worker(i: int) -> None:
        try:
            results.append(
                HitlLedgerStore(path).record_answer("HITL-01", "answer", "approver", "shared-key")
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
    records = HitlLedgerStore(path).records()
    assert [r.kind for r in records] == ["answer"]


def test_second_distinct_key_for_answered_item_returns_winner(tmp_path: Path):
    store = _store(tmp_path)
    store.migrate_ledger(default_ledger())
    first = store.record_answer("HITL-01", "yes", "alice", "k1")
    second = store.record_answer("HITL-01", "no", "bob", "k2")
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
    decision = store.record_answer(already.id, "override attempt", "mallory", "k-override")
    assert decision.already_recorded and decision.answer == already.answer
    assert not [r for r in store.records() if r.kind == "answer"]


def test_retry_same_key_returns_same_decision_without_append(tmp_path: Path):
    store = _store(tmp_path)
    first = store.record_answer("HITL-02", "go", "alice", "retry-key")
    again = store.record_answer("HITL-02", "go", "alice", "retry-key")
    assert again.already_recorded
    assert (again.seq, again.hash) == (first.seq, first.hash)
    assert len(store.records()) == 1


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
            store.record_answer(*args)
        assert excinfo.value.code is ErrorCode.E_INPUT
    assert not [r for r in store.records() if r.kind == "answer"]


def test_tampered_record_fails_chain_verification(tmp_path: Path):
    store = _store(tmp_path)
    store.record_answer("HITL-01", "yes", "alice", "k1")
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
    # And the local typed client works without a transport.
    decision = HitlLedgerClient(store).record_answer(AnswerRequest("HITL-01", "yes", "alice", "k1"))
    assert not decision.already_recorded


def test_real_repo_ledger_migrates_with_parity(tmp_path: Path):
    root = Path(__file__).resolve().parents[1]
    json_path = root / ".planning" / "HITL_DECISIONS.json"
    ledger = load_ledger(json_path, json_path)
    store = _store(tmp_path)
    store.migrate_from_json(json_path)
    assert parity_report(ledger, store).equal


def test_answer_before_item_arrives_survives_migration(tmp_path: Path):
    store = _store(tmp_path)
    store.record_answer("HITL-01", "pre-migration answer", "alice", "early-key")
    store.migrate_ledger(default_ledger())
    view = {i.id: i for i in store.ledger_view().items}
    assert view["HITL-01"].status == "ANSWERED"
    assert view["HITL-01"].answer == "pre-migration answer"
    assert view["HITL-01"].blocking and view["HITL-01"].phase == "PH-7"
    assert open_blocking_ids(store.ledger_view(), "PH-7") == ["HITL-02"]
    assert store.get_answer("HITL-01") is not None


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
    first = store.record_answer("HITL-01", "yes", "alice", "k1")
    for args in [
        ("HITL-02", "yes", "alice", "k1"),
        ("HITL-01", "no", "alice", "k1"),
        ("HITL-01", "yes", "bob", "k1"),
    ]:
        with pytest.raises(SwarmError) as excinfo:
            store.record_answer(*args)
        assert excinfo.value.code is ErrorCode.E_INPUT
    assert store.get_answer("HITL-02") is None
    assert len(store.records()) == 1
    again = store.record_answer("HITL-01", "yes", "alice", "k1")
    assert again.already_recorded and again.seq == first.seq


def test_clean_tail_truncation_yields_valid_prefix_limitation(tmp_path: Path):
    # No external head/length anchor: a clean tail deletion is a valid shorter
    # chain (documented limitation); only a partial final line is rejected.
    store = _store(tmp_path)
    store.record_answer("HITL-01", "yes", "alice", "k1")
    store.record_answer("HITL-02", "go", "bob", "k2")
    path = tmp_path / "hitl.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    path.write_text("".join(lines[:-1]), encoding="utf-8")
    records = store.records()
    assert len(records) == 1 and records[0].item_id == "HITL-01"
    assert store.get_answer("HITL-02") is None
