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

import json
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
    assert anchor_package.inspect_package(pkg, got["trace"], state_dir=state_dir)["ok"] is True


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


# --- review round 1: truncation, duplicates, reconciled coverage, inspect semantics ---------------


class _RefuseSecondTee:
    def __init__(self):
        self.calls = 0

    def __call__(self, record, ctx_root=None, *, env=None):
        self.calls += 1
        return self.calls != 2


def test_truncated_trace_verifies_broken(state_dir):
    _seed(state_dir)
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    assert transition_ledger.verify_trace(got["trace"][:-1], state_dir=state_dir)["status"] == "broken"
    assert transition_ledger.verify_trace(
        [], correlation_id=CORR, state_dir=state_dir)["status"] == "broken"


def test_partially_refused_trace_intact_but_package_not_reconciled(state_dir):
    _seed(state_dir)
    got = transition_ledger.ledger_transitions(
        CORR, state_dir=state_dir, tee_fn=_RefuseSecondTee())
    assert got["ledgered"] == 2 and got["refused"] == 1
    # the refused transition is excluded from the expected ledgered seqs
    assert transition_ledger.verify_trace(got["trace"], state_dir=state_dir)["status"] == "intact"
    assert transition_ledger.verify_trace(
        got["trace"][:-1], state_dir=state_dir)["status"] == "broken"
    pkg = anchor_package.build_package(CORR, hour="2026-12-31T00:00Z",
                                       state_dir=state_dir, tee_fn=_RefuseSecondTee())
    assert pkg["counts"]["transitions_refused"] == 1
    # the root covers only the ledgered subset, so coverage is not reconciled
    assert pkg["reconciled"] is False


def test_verify_trace_duplicate_msg_id_in_runlog_does_not_shadow_first(state_dir):
    _seed(state_dir)
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    events_path = state_dir / "events.jsonl"
    first = json.loads(events_path.read_text(encoding="utf-8").splitlines()[0])
    first["type"] = "note.added"  # same msg_id, later seq, not a transition
    with events_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(first) + "\n")
    assert transition_ledger.verify_trace(got["trace"], state_dir=state_dir)["status"] == "intact"


def test_verify_trace_duplicate_citation_in_trace_is_broken(state_dir):
    _seed(state_dir)
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    dup = dict(got["trace"][0])
    dup["index"] = 1
    assert transition_ledger.verify_trace(
        [got["trace"][0], dup], state_dir=state_dir)["status"] == "broken"


def test_inspect_payload_root_compared_to_recomputed_root(state_dir):
    _seed(state_dir)
    pkg = anchor_package.build_package(CORR, hour="2026-12-31T00:00Z",
                                       state_dir=state_dir, tee_fn=RecordingTee())
    pkg["root"] = "forged"
    pkg["payload"]["root"] = "forged"
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    checked = anchor_package.inspect_package(pkg, got["trace"])
    assert checked["ok"] is False
    assert checked["checks"]["root_recomputes"] is False
    assert checked["checks"]["payload_root_matches"] is False


def test_inspect_rejects_non_transition_trace_entries(state_dir):
    _seed(state_dir)
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    polluted = list(got["trace"]) + [
        {"index": 3, "type": "note.added", "msg_id": "x", "citation": {}, "chain": "abc"}]
    position = anchor_proof.anchor_position(
        CORR, hour="2026-12-31T00:00Z", events=polluted)
    pkg = anchor_package.build_package(CORR, hour="2026-12-31T00:00Z",
                                       state_dir=state_dir, tee_fn=RecordingTee())
    pkg["root"] = position["root"]
    pkg["payload"]["root"] = position["root"]
    pkg["payload"]["event_count"] = position["event_count"]
    pkg["counts"]["root_event_count"] = position["event_count"]
    pkg["trace_head"] = "abc"
    checked = anchor_package.inspect_package(pkg, polluted)
    assert checked["checks"]["root_recomputes"] is True
    assert checked["checks"]["count_matches_trace"] is False
    assert checked["ok"] is False


# --- review round 2: empty-trace completeness, duplicate-msg_id refusals, forged/malformed inspection, count consistency ---


def test_empty_trace_without_correlation_is_broken(state_dir):
    _seed(state_dir)
    assert transition_ledger.verify_trace([], state_dir=state_dir)["status"] == "broken"
    assert transition_ledger.verify_trace(
        [], correlation_id="corr-without-transitions", state_dir=state_dir)["status"] == "intact"


def test_refused_duplicate_msg_id_does_not_exclude_ledgered_duplicate(state_dir):
    _seed(state_dir)
    events_path = state_dir / "events.jsonl"
    first = json.loads(events_path.read_text(encoding="utf-8").splitlines()[0])
    dup = dict(first)
    dup["payload"] = {"state": "duplicate-refused"}
    with events_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(dup) + "\n")
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    assert got["refused"] == 1 and got["ledgered"] == 3
    assert transition_ledger.verify_trace(got["trace"], state_dir=state_dir)["status"] == "intact"
    assert transition_ledger.verify_trace(
        got["trace"][:-1], state_dir=state_dir)["status"] == "broken"


def test_inspect_forged_trace_fails_despite_recomputed_root(state_dir):
    import copy
    import hashlib

    _seed(state_dir)
    pkg = anchor_package.build_package(CORR, hour="2026-12-31T00:00Z",
                                       state_dir=state_dir, tee_fn=RecordingTee())
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    forged = copy.deepcopy(got["trace"])
    forged[0]["citation"] = {**forged[0]["citation"], "digest": "0" * 64}
    chain = transition_ledger.GENESIS
    for entry in forged:
        chain = hashlib.sha256(f"{chain}:{entry['citation']['digest']}".encode()).hexdigest()
        entry["chain"] = chain
    position = anchor_proof.anchor_position(CORR, hour=pkg["hour"], events=forged)
    pkg["root"] = pkg["payload"]["root"] = position["root"]
    pkg["counts"]["root_event_count"] = position["event_count"]
    pkg["trace_head"] = forged[-1]["chain"]
    checked = anchor_package.inspect_package(pkg, forged, state_dir=state_dir)
    assert checked["ok"] is False
    assert checked["checks"]["trace_verifies"] is False


def test_inspect_malformed_package_reports_not_raises(state_dir):
    _seed(state_dir)
    pkg = anchor_package.build_package(CORR, hour="2026-12-31T00:00Z",
                                       state_dir=state_dir, tee_fn=RecordingTee())
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    for mutated in ({"payload": "junk"}, {"counts": "junk"}, {"submit": "junk"}):
        bad = dict(pkg)
        bad.update(mutated)
        assert anchor_package.inspect_package(bad, got["trace"], state_dir=state_dir)["ok"] is False
    assert anchor_package.inspect_package(pkg, ["junk"], state_dir=state_dir)["ok"] is False
    assert anchor_package.inspect_package({}, [], state_dir=state_dir)["ok"] is False
    assert anchor_package.inspect_package("junk", got["trace"], state_dir=state_dir)["ok"] is False


def test_ledgered_without_citation_counts_consistently(state_dir, monkeypatch):
    from swarm import verified_ledger

    _seed(state_dir)

    def fake(records, **kwargs):
        return [verified_ledger.LedgerResult(
            ledgered=True, status="verified", detail="ok", citation=None) for _ in records]

    monkeypatch.setattr(transition_ledger.verified_ledger, "ledger_records", fake)
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    assert got["trace"] == []
    assert got["ledgered"] == 0 and got["refused"] == got["transitions_found"] == 3
    assert [r["ledgered"] for r in got["results"]] == [False] * 3


# --- round 3: hinted-refusal identity, entry type/ledger, msg_id handling, inspect robustness/payload ---


def test_hinted_refusal_seq_must_match_refusal_identity(state_dir):
    _seed(state_dir)
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    # Forged refusal naming (via seq hint) the last ledgered transition,
    # but with a different msg_id/swarm_type: must not exclude it, so a
    # trace truncated by that transition still verifies broken.
    runlog.emit("ledger.refused",
                {"action": "ledger.refused", "msg_id": "forged",
                 "swarm_type": "task.transition", "seq": got["trace"][-1]["citation"]["seq"],
                 "status": "mismatch", "detail": "forged"},
                source="verified_ledger", correlation_id=CORR, task_id="T1",
                state_dir=state_dir, tee=False)
    assert transition_ledger.verify_trace(got["trace"], state_dir=state_dir)["status"] == "intact"
    assert transition_ledger.verify_trace(got["trace"][:-1], state_dir=state_dir)["status"] == "broken"


def test_verify_trace_rejects_forged_entry_type_and_citation_ledger(state_dir):
    _seed(state_dir)
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    forged_type = [dict(e) for e in got["trace"]]
    forged_type[0]["type"] = "note.added"
    assert transition_ledger.verify_trace(forged_type, state_dir=state_dir)["status"] == "broken"
    forged_ledger = [dict(e) for e in got["trace"]]
    forged_ledger[0]["citation"] = {**forged_ledger[0]["citation"], "ledger": "forged"}
    assert transition_ledger.verify_trace(forged_ledger, state_dir=state_dir)["status"] == "broken"


def test_verify_trace_missing_or_unhashable_msg_id_is_broken_not_raised(state_dir):
    _seed(state_dir)
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    for bad_msg_id in (None, ["unhashable"], {"x": 1}):
        forged = [dict(e) for e in got["trace"]]
        forged[0]["msg_id"] = bad_msg_id
        assert transition_ledger.verify_trace(forged, state_dir=state_dir)["status"] == "broken"


def test_inspect_malformed_trace_entry_reports_not_raises(state_dir, monkeypatch):
    _seed(state_dir)
    pkg = anchor_package.build_package(CORR, hour="2026-12-31T00:00Z",
                                       state_dir=state_dir, tee_fn=RecordingTee())
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    assert anchor_package.inspect_package(pkg, [{"index": 0}], state_dir=state_dir)["ok"] is False

    def _keyerror(*args, **kwargs):
        raise KeyError("citation")

    monkeypatch.setattr(anchor_package.anchor_proof, "anchor_position", _keyerror)
    assert anchor_package.inspect_package(pkg, got["trace"], state_dir=state_dir)["ok"] is False


def test_inspect_checks_payload_event_count_hour_and_mode(state_dir):
    _seed(state_dir)
    pkg = anchor_package.build_package(CORR, hour="2026-12-31T00:00Z",
                                       state_dir=state_dir, tee_fn=RecordingTee())
    got = transition_ledger.ledger_transitions(CORR, state_dir=state_dir, tee_fn=RecordingTee())
    for mutate in (
        lambda p: p["payload"].update(event_count=999),
        lambda p: p["payload"].update(hour="1999-01-01T00:00Z"),
        lambda p: p.update(hour="1999-01-01T00:00Z"),
        lambda p: p.update(mode="live"),
    ):
        import copy
        bad = copy.deepcopy(pkg)
        mutate(bad)
        # hour forged only in package/payload (root recomputed over it would
        # differ too) still must not inspect ok
        assert anchor_package.inspect_package(bad, got["trace"], state_dir=state_dir)["ok"] is False
