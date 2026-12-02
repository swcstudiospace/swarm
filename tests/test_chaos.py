"""Phase 9 chaos (U35-U37): repeatable fault-injection tests at existing seams, unit scale.

Each test is small and deterministic (fixed timestamps / FakeClock, tmp dirs, no network):

1. Worker killed mid-task: `scripts/swarm_run.recover_stranded` (the `notes.running` /
   `notes.running_deadline` mark a dispatch leaves, swarm_run `_execute_one`) fails the stranded
   task; the retry ladder (`dispatchable`) and a store-level CLAIMED transition prove another
   holder may claim it. The substrate `LeaseBridge` needs a network transport, so the store-level
   claim is the seam used here.
2. Lease expiry during handover emit: `swarm.handover.write_handover` (idempotent atomic write:
   temp file + `os.link`, duplicate detection on the content key). A FakeClock advanced past a
   notional 900 s lease between two emits of the same document must not create a second bundle.
3. Disk full during build: seam is `scripts/swarm_build.run` (Phase 5 build policy:
   `swarm.build_policy.measure_build_output` / `ceiling_decision`), whose only write on the
   non-evict path is the `build.report` run-log emit. That write is monkeypatched to raise
   ENOSPC; the failure must surface as a typed taxonomy error and leave the Task Store readable.
4. Duplicate delivery: `swarm.results.apply_result` ingest replay key (`notes.ingest_keys`).
5. Scheduler restart: reopening `TaskStore` on the same file (a new instance is the restart seam;
   the scheduler itself only reads durable rows via `ready` / `dispatchable`).
"""
from __future__ import annotations

import errno
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CORR = "C-chaos"


def _swarm_run():
    spec = importlib.util.spec_from_file_location("swarm_run_chaos_under_test", ROOT / "scripts" / "swarm_run.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _store(tmp_path: Path):
    from swarm.taskstore import TaskStore

    return TaskStore(tmp_path / "tasks.db")


def _drive(store: Any, tid: str, *states: str, corr: str = CORR, **create_kw: Any) -> str:
    create_kw.setdefault("notes", {"gates": []})
    store.create(task_id=tid, correlation_id=corr, capability="code.backend", **create_kw)
    for state in states:
        store.transition(tid, state)
    return tid


def _in_progress(store: Any, tid: str, corr: str = CORR) -> str:
    return _drive(store, tid, "VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS", corr=corr)


# ---- 1. worker killed mid-task, lease (running deadline) expired ---------------------------------------------


def test_chaos_worker_killed_mid_task_lease_expiry(tmp_path):
    """Expired running_deadline -> recover_stranded FAILs once; dispatchable retries; a new claim succeeds."""
    sr = _swarm_run()
    store = _store(tmp_path)
    tid = _in_progress(store, "T-chaos-killed")
    now = 2_000_000.0
    # The mark _execute_one leaves: started long ago, deadline already past (worker killed, never cleared).
    store.set_notes(tid, running=now - 120.0, running_deadline=now - 1.0)
    events: list[tuple[str, dict]] = []

    recovered = sr.recover_stranded(store, CORR, now=now, emit=lambda t, p, **_: events.append((t, p)))

    assert recovered == [tid]
    assert events == [("task.stranded", {"task_id": tid, "running": now - 120.0, "running_deadline": now - 1.0})]
    row = store.get(tid)
    assert row["state"] == "FAILED"
    assert row["notes_json"].get("running") is None and row["notes_json"].get("running_deadline") is None
    # No duplicate recovery / no re-execution of the failure on a second pass.
    assert sr.recover_stranded(store, CORR, now=now) == []
    assert [h["to_state"] for h in store.history(tid)].count("FAILED") == 1

    # Recoverable: the FAILED retry ladder makes it dispatchable again (attempt 1 of 3) ...
    ready = sr.dispatchable(store, CORR, lambda *a, **k: None)
    assert [t["task_id"] for t in ready] == [tid]
    assert store.get(tid)["state"] == "RETRY"
    # ... and another holder may claim the node (store-level claim seam).
    claimed = store.transition(tid, "CLAIMED", actor="A05")
    assert claimed["state"] == "CLAIMED" and claimed["attempt"] == 2
    store.close()


# ---- 2. lease expires during handover emit -------------------------------------------------------------------


def test_chaos_lease_expires_during_handover_emit(tmp_path, monkeypatch):
    """Same handover emitted twice with a (notional 900 s) lease expiring between: one bundle, stable digest."""
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    from swarm.clock import FakeClock
    from swarm.handover import list_handovers, read_handover, write_handover

    clock = FakeClock()
    doc = {
        "correlation_id": CORR, "task_id": "T-chaos-handover", "from_agent": "A05", "to_agent": "A08",
        "goal": "Continue the chaos work", "completed": ["Wrote the first slice"],
        "remaining": ["Verify the handover survived lease expiry"],
        "decisions": [{"decision": "Idempotent emit", "rationale": "Retries must not duplicate"}],
        "artifacts": [{"kind": "file", "uri": "tests/test_chaos.py",
                       "digest": "sha256:" + "1".rjust(64, "a"), "producer": "A05"}],
        "open_questions": [], "blockers": [], "constraints": ["Unit scale only"],
        "verification": {"status": "partial", "confidence": 0.6, "checks": ["chaos: handover"]},
    }
    first = write_handover(doc, root=tmp_path, clock=clock, emit=False)
    clock.advance(901.0)  # past the notional lease TTL: the holder is gone before the retry emits
    second = write_handover(doc, root=tmp_path, clock=clock, emit=False)

    assert first["duplicate"] is False and second["duplicate"] is True
    assert second["handover_id"] == first["handover_id"] and second["digest"] == first["digest"]
    stored = list_handovers("T-chaos-handover", root=tmp_path, correlation_id=CORR)
    assert len(stored) == 1  # exactly one stored bundle, no duplicate seq
    folder = tmp_path / ".swarm" / "handovers" / CORR
    assert [p.name for p in folder.iterdir() if not p.name.startswith(".")] == [stored[0].path.name]
    assert not [p for p in folder.iterdir() if p.name.endswith(".tmp")]  # no torn/partial publish left visible
    assert read_handover(stored[0].path, root=tmp_path)["digest"] == first["digest"]


# ---- 3. disk full during build -------------------------------------------------------------------------------


def test_chaos_disk_full_during_build(tmp_path, monkeypatch):
    """ENOSPC on the build.report write: typed (E-DEP) failure, no partial artifact, store still consistent."""
    from swarm.errors import ErrorCode, classify

    spec = importlib.util.spec_from_file_location("swarm_build_chaos_under_test", ROOT / "scripts" / "swarm_build.py")
    build = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(build)

    store = _store(tmp_path)
    tid = _in_progress(store, "T-chaos-build")
    store.close()

    wt = tmp_path / "wt"
    (wt / "target").mkdir(parents=True)
    (wt / "target" / "out.bin").write_bytes(b"x" * 64)
    (wt / "src.rs").write_bytes(b"fn main() {}")

    def disk_full(*a: Any, **k: Any) -> Any:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(build, "runlog_emit", disk_full)
    args = SimpleNamespace(ceiling_gib=None, evict=False, worktree=[str(wt)], shared_cache=None)
    ctx = SimpleNamespace(dry_run=False, root=tmp_path, agent_id="A11", correlation_id=CORR, task_id=tid)
    with pytest.raises(OSError) as excinfo:
        build.run(args, ctx)
    assert excinfo.value.errno == errno.ENOSPC
    # AgentScript.main maps a non-SwarmError through swarm.errors.classify: this is the typed clean failure.
    assert classify(excinfo.value) is ErrorCode.E_DEP

    # The store still opens and reads consistently afterwards; nothing was partially recorded.
    reopened = _store(tmp_path)
    try:
        assert reopened.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        row = reopened.get(tid)
        assert row["state"] == "IN_PROGRESS" and row["outputs"] == []
        assert reopened.conn.execute("SELECT COUNT(*) FROM artifacts WHERE task_id=?", (tid,)).fetchone()[0] == 0
    finally:
        reopened.close()
    assert (wt / "src.rs").read_bytes() == b"fn main() {}"  # source untouched by the failed build report


# ---- 4. duplicate delivery / idempotent intake ---------------------------------------------------------------


def test_chaos_duplicate_delivery_idempotent_intake(tmp_path):
    """The same compliant IN_REVIEW result applied twice (ingest replay): one artifact row, one effect."""
    from swarm import results

    store = _store(tmp_path)
    tid = _in_progress(store, "T-chaos-dupe")
    events: list[tuple[str, dict]] = []
    emit = lambda t, p, **_: events.append((t, p))  # noqa: E731
    result = {"task_id": tid, "state": "IN_REVIEW",
              "outputs": [{"kind": "code.backend", "uri": "file://chaos", "version": "1", "digest": ""}]}

    first = results.apply_result(store, store.get(tid), agent_id="A05", result=result, meta={}, emit=emit, mode="ingest")
    assert first == "IN_REVIEW"
    # Another writer cycles the task back (the only way IN_REVIEW is again a legal move); the replay must
    # still not re-apply: the ingest key, not the state machine, is what stops the second delivery.
    store.transition(tid, "CHANGES_REQUESTED")
    store.transition(tid, "IN_PROGRESS")
    history_before = store.history(tid)

    second = results.apply_result(store, store.get(tid), agent_id="A05", result=dict(result), meta={}, emit=emit, mode="ingest")

    assert second == first == "IN_REVIEW"  # the first reply, replayed
    assert store.get(tid)["state"] == "IN_PROGRESS"  # no second transition / no re-execution
    assert store.history(tid) == history_before
    rows = [r[0] for r in store.conn.execute("SELECT uri FROM artifacts WHERE task_id=? ORDER BY id", (tid,))]
    assert rows == ["file://chaos"]  # exactly one artifact row
    assert len(store.get(tid)["notes_json"].get("ingest_keys", [])) == 1
    assert [p for t, p in events if t == "task.result.deduplicated"] == [
        {"task_id": tid, "mode": "ingest", "attempt": 1,
         "digest": store.get(tid)["notes_json"]["ingest_keys"][0]["digest"], "reply": "IN_REVIEW"}]
    store.close()


# ---- 5. scheduler restart with in-flight leases --------------------------------------------------------------


def test_chaos_scheduler_restart_inflight_leases(tmp_path):
    """Reopen the store (scheduler restart): DONE is never dispatchable again, in-flight reconciles from rows."""
    sr = _swarm_run()
    store = _store(tmp_path)
    done = _drive(store, "T-chaos-done", "VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS", "IN_REVIEW",
                  "APPROVED", "DONE")
    inflight = _in_progress(store, "T-chaos-inflight")
    store.set_notes(inflight, running=1_900_000.0, running_deadline=4_000_000.0)  # live lease mark, not expired
    before = {t["task_id"]: (t["state"], t["attempt"]) for t in store.list(correlation_id=CORR)}
    done_history = store.history(done)
    store.close()

    reopened = _store(tmp_path)  # new instance, same dir: the restart
    try:
        after = {t["task_id"]: (t["state"], t["attempt"]) for t in reopened.list(correlation_id=CORR)}
        assert after == before == {done: ("DONE", 1), inflight: ("IN_PROGRESS", 1)}
        assert reopened.history(done) == done_history  # durable audit rows survive the restart
        # DONE is terminal: neither ready() nor the dispatchable ladder offers it again (no re-execution).
        assert reopened.ready(CORR) == []
        assert sr.dispatchable(reopened, CORR, lambda *a, **k: None) == []
        assert reopened.get(done)["state"] == "DONE"
        # In-flight reconciles as still-held (running mark intact), not as stranded or re-dispatched.
        row = reopened.get(inflight)
        assert row["notes_json"]["running"] == 1_900_000.0 and row["notes_json"]["running_deadline"] == 4_000_000.0
        assert sr.recover_stranded(reopened, CORR, now=2_000_000.0) == []
        assert reopened.get(inflight)["state"] == "IN_PROGRESS"
    finally:
        reopened.close()
