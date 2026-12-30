"""SPE-47426/47427/47428 (P-SPE-20 Phase 6): transition ledgering,
dry-run anchor package, submit boundary.

The laws under test: only transition records are ledgered by this path,
and only downstream of verification (a tampered transition is refused
and never enters the trace); the trace chain proves each verified
transition traces to its ledger record and detects tamper, gaps and
reordering; the anchor package's counts reconcile and its root
recomputes; the submit step is recorded unexecuted under SPE-45268 and
no signing surface exists in the package module.
"""

from __future__ import annotations

import os
import sys

import pytest

from swarm import anchor_package, anchor_proof, runlog, substrate_client, transition_ledger
from swarm import substrate_tee as tee_mod

CORR = "corr-p6-anchor"


class RecordingTee:
    def __init__(self, answer=True):
        self.answer = answer
        self.calls: list[dict] = []

    def __call__(self, record, ctx_root=None, *, env=None):
        self.calls.append(record)
        return self.answer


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


def _emit(state_dir, event_type, payload=None):
    return runlog.emit(event_type, payload or {"status": "done"}, source="A01@test",
                       correlation_id=CORR, task_id="T1", state_dir=state_dir, tee=False)


def _seed(state_dir):
    _emit(state_dir, "task.transition", {"state": "proposed"})
    _emit(state_dir, "note.added", {"text": "not a transition"})
    second = _emit(state_dir, "swarm.task.transitioned", {"from": "proposed", "to": "active"})
    _emit(state_dir, "loop.transition", {"to": "landed"})
    return second


# --- SPE-47426: transition ledgering + trace chain -------------------------------------------------------


def test_transitions_ledgered_and_traced(state_dir):
    second = _seed(state_dir)
    tee = RecordingTee()
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=tee)
    assert got["transitions_found"] == 3  # the note record is out of scope
    assert got["ledgered"] == 3 and got["refused"] == 0
    assert len(tee.calls) == 3
    entry = transition_ledger.trace_for_transition(second["msg_id"], got["trace"])
    assert entry is not None and entry["citation"]["msg_id"] == second["msg_id"]
    assert transition_ledger.verify_trace(got["trace"], state_dir=state_dir)["status"] == "intact"


def test_tampered_transition_is_refused_and_untraced(state_dir):
    _seed(state_dir)
    held = runlog.read_events(correlation_id=CORR, state_dir=state_dir)
    held[0]["payload"] = {"state": "forged"}
    # ledger_transitions reads the runlog's own copies, so simulate the
    # caller-side tamper path through verified_ledger's contract instead:
    from swarm import verified_ledger
    tee = RecordingTee()
    got = verified_ledger.ledger_record(held[0], state_dir=state_dir, tee_fn=tee)
    assert got.ledgered is False and got.status == "mismatch" and tee.calls == []


def test_trace_detects_tamper_and_reordering(state_dir):
    _seed(state_dir)
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    broken = [dict(e) for e in got["trace"]]
    broken[1]["chain"] = "0" * 64
    assert transition_ledger.verify_trace(broken, state_dir=state_dir)["status"] == "broken"
    reordered = [got["trace"][1], got["trace"][0], got["trace"][2]]
    assert transition_ledger.verify_trace(reordered, state_dir=state_dir)["status"] == "broken"


def test_tee_refusal_is_reported_not_ledgered(state_dir):
    _seed(state_dir)
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee(answer=False))
    assert got["ledgered"] == 0 and got["trace"] == []
    assert all(r["ledgered"] is False for r in got["results"])


# --- SPE-47427: dry-run anchor package -------------------------------------------------------------------


def test_anchor_package_reconciles_and_inspects(state_dir):
    _seed(state_dir)
    pkg = anchor_package.build_package(CORR, hour="2026-12-31T00:00Z",
                                       state_dir=state_dir, tee_fn=RecordingTee())
    assert pkg["mode"] == "dry-run" and pkg["root"].startswith(anchor_proof.DRY_RUN_ROOT_PREFIX)
    assert pkg["reconciled"] is True
    assert pkg["counts"] == {"transitions_found": 3, "transitions_ledgered": 3,
                             "transitions_refused": 0, "root_event_count": 3}
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    assert anchor_package.inspect_package(pkg, got["trace"])["ok"] is True


def test_anchor_package_is_deterministic(state_dir):
    _seed(state_dir)
    a = anchor_package.build_package(CORR, hour="2026-12-31T00:00Z", state_dir=state_dir, tee_fn=RecordingTee())
    b = anchor_package.build_package(CORR, hour="2026-12-31T00:00Z", state_dir=state_dir, tee_fn=RecordingTee())
    assert a["root"] == b["root"]


# --- SPE-47428: submit boundary --------------------------------------------------------------------------


def test_submit_boundary_recorded_not_crossed(state_dir):
    _seed(state_dir)
    pkg = anchor_package.build_package(CORR, hour="2026-12-31T00:00Z",
                                       state_dir=state_dir, tee_fn=RecordingTee())
    assert pkg["submit"]["executed"] is False
    assert pkg["submit"]["gate"] == "SPE-45268"
    assert "NOT performed" in pkg["submit"]["statement"]


def test_no_signing_surface_in_package_module():
    import swarm.anchor_package as mod
    src = open(mod.__file__, encoding="utf-8").read().lower()
    for forbidden in ("sign(", "keypair", "solders", "web3", "private_key", "submit_transaction"):
        assert forbidden not in src, forbidden
