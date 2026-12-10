"""Phase 4 plumbing (SPE-47418): ledgering of verified events only.

The law under test: a record reaches the ledger path (the tee) strictly
downstream of verification — the exact record the runlog holds, its
citation verified. A tampered copy, a record absent from the ledger, a
record with no msg_id, or an unverifiable citation is refused, labelled,
and never teed; a verified record the tee declines is reported as not
ledgered, never as ledgered.
"""

from __future__ import annotations

import os
import sys

import pytest

from swarm import ledger_gates, runlog, substrate_client, verified_ledger
from swarm import substrate_tee as tee_mod

CORR = "corr-p4-ledger"


class RecordingTee:
    """substrate_tee.tee stand-in: records what it was handed, answers as configured."""

    def __init__(self, answer=True):
        self.answer = answer
        self.calls: list[dict] = []

    def __call__(self, record, ctx_root=None, *, env=None):
        self.calls.append(record)
        return self.answer


# Other test modules reload every `swarm*` module (see test_swarm_memory); pin the ones imported here.
_PINNED = {k: v for k, v in sys.modules.items() if k == "swarm" or k.startswith("swarm.")}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    for k, v in _PINNED.items():
        monkeypatch.setitem(sys.modules, k, v)
    for k in [k for k in os.environ if k.startswith(("SUBSTRATE_", "SWARM_"))]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    substrate_client.reset()
    tee_mod.reset()
    yield
    substrate_client.reset()
    tee_mod.reset()


@pytest.fixture()
def state_dir(tmp_path):
    return tmp_path / "state"


def _emit(state_dir, payload=None, event_type="task.transition"):
    return runlog.emit(event_type, payload or {"status": "done"}, source="A01@test",
                       correlation_id=CORR, task_id="T1", state_dir=state_dir, tee=False)


def _held(state_dir):
    return runlog.read_events(state_dir=state_dir)


def _refusals(state_dir):
    return [r for r in _held(state_dir) if r["type"] == "ledger.refused"]


# --- the verified path ---------------------------------------------------------------------------------------


def test_verified_record_is_ledgered_through_the_tee(state_dir):
    _emit(state_dir)
    second = _emit(state_dir, {"status": "verified-me"})
    tee = RecordingTee()
    got = verified_ledger.ledger_record(second, state_dir=state_dir, tee_fn=tee)
    assert got.ledgered and got.teed and got.status == "verified"
    assert got.citation is not None
    assert got.citation["seq"] == 1 and got.citation["msg_id"] == second["msg_id"]
    assert got.citation["digest"] == ledger_gates.record_digest(second)
    assert tee.calls == [second]  # the ledger's own record went out, exactly once
    assert _refusals(state_dir) == []


# --- the refusals: nothing unverified is ledgered ------------------------------------------------------------


def test_tampered_record_is_refused_and_not_ledgered(state_dir):
    record = _emit(state_dir)
    tampered = dict(record)
    tampered["payload"] = {"status": "forged"}
    tee = RecordingTee()
    got = verified_ledger.ledger_record(tampered, state_dir=state_dir, tee_fn=tee)
    assert got.ledgered is False and got.status == "mismatch"
    assert tee.calls == []
    (refusal,) = _refusals(state_dir)
    assert refusal["payload"]["status"] == "mismatch"
    assert refusal["payload"]["msg_id"] == record["msg_id"]


def test_record_absent_from_the_ledger_is_refused(state_dir):
    _emit(state_dir)
    ghost = {"type": "task.transition", "source": "A01@test", "correlation_id": CORR, "task_id": "T1",
             "payload": {"status": "done"}, "msg_id": "never-emitted", "ts": "2026-12-11T00:00:00Z"}
    tee = RecordingTee()
    got = verified_ledger.ledger_record(ghost, state_dir=state_dir, tee_fn=tee)
    assert got.ledgered is False and got.status == "unverifiable"
    assert tee.calls == []


def test_record_without_msg_id_is_unattributed_and_refused(state_dir):
    tee = RecordingTee()
    got = verified_ledger.ledger_record({"type": "task.transition", "payload": {}}, state_dir=state_dir, tee_fn=tee)
    assert got.ledgered is False and got.status == "unattributed"
    assert tee.calls == []


def test_unverifiable_citation_is_refused_even_for_a_held_record(state_dir):
    record = _emit(state_dir)
    tee = RecordingTee()
    got = verified_ledger.ledger_record(record, state_dir=state_dir,
                                        verifier=ledger_gates.UnverifiedLedger(), tee_fn=tee)
    assert got.ledgered is False and got.status == "unverifiable"
    assert tee.calls == []


def test_verified_but_tee_declines_is_reported_not_ledgered(state_dir):
    record = _emit(state_dir)
    tee = RecordingTee(answer=False)
    got = verified_ledger.ledger_record(record, state_dir=state_dir, tee_fn=tee)
    assert got.status == "verified" and got.teed is False and got.ledgered is False
    (refusal,) = _refusals(state_dir)
    assert refusal["payload"]["status"] == "verified"  # the refusal record names the verified-but-local outcome


def test_default_tee_with_substrate_off_does_not_ledger(state_dir):
    record = _emit(state_dir)
    got = verified_ledger.ledger_record(record, state_dir=state_dir)  # real tee; substrate is off in this env
    assert got.status == "verified" and got.ledgered is False


# --- batches ---------------------------------------------------------------------------------------------------


def test_batch_ledgers_each_record_on_its_own_evidence(state_dir):
    first = _emit(state_dir)
    second = _emit(state_dir, {"status": "two"})
    tampered = dict(second)
    tampered["payload"] = {"status": "forged"}
    tee = RecordingTee()
    results = verified_ledger.ledger_records([first, tampered], state_dir=state_dir, tee_fn=tee)
    assert [r.ledgered for r in results] == [True, False]
    assert [r.status for r in results] == ["verified", "mismatch"]
    assert tee.calls == [first]
