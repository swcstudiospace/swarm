"""X9Write: DONE -> gsd.state record -> projection, end to end.

X9 PLAN compilation, §9.2 emit half: ``gsd_bind.on_unit_done`` emits the
feed-shaped transition via runlog (type ``gsd.state``, source
``A05@gsd_bind``); ``bind()``'s steps summary is the projection of unit
states onto plan steps, and ``PhaseStateStore`` is the SQLite projection.
This drives the whole path on a self-contained six-step PLAN fixture
(numbered `## N.` sections, the shape real .planning PLAN.md files use)
and asserts the
records carry the right node_id/step + loop phase, the projection reflects
the units' DONE states, and a bad phase is a typed refusal that emits
nothing. Tests-only: the path below is complete in landed code, so no
production fix is included.
"""

from __future__ import annotations


from swarm import gsd_bind, runlog
from swarm.phase_state_store import PhaseStateStore

# Self-contained fixture mirroring the shape of a real .planning PLAN.md
# (title + six numbered `## N.` sections). The repo's own
# `.planning/PHASE-PLAN.md` is git-ignored and absent on CI, so the test
# carries its shape instead of reading the file.
FIXTURE_PLAN = """# Phase Fixture (six numbered steps)

## 1. First step

## 2. Second step

## 3. Third step

## 4. Fourth step

## 5. Fifth step

## 6. Sixth step
"""
EXPECTED_STEPS = ["1", "2", "3", "4", "5", "6"]
LOOP_PHASE = "execute"
CORR = "corr-writeback-1"


def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    monkeypatch.delenv("SUBSTRATE_URL", raising=False)


def _task(tid, state="IN_PROGRESS"):
    return {"task_id": tid, "title": f"unit {tid}", "state": state, "correlation_id": CORR, "notes_json": {}}


def test_done_to_record_to_projection_end_to_end(monkeypatch, tmp_path):
    """Bind units to a real PLAN.md, drive them DONE, prove records + projection."""
    _isolate(monkeypatch, tmp_path)
    plan = tmp_path / "PLAN.md"
    plan.write_text(FIXTURE_PLAN, encoding="utf-8")
    assert gsd_bind.parse_steps(plan.read_text(encoding="utf-8")) == EXPECTED_STEPS

    tasks = [_task(f"T-{step}") for step in EXPECTED_STEPS]
    sidecar = {step: [f"T-{step}"] for step in EXPECTED_STEPS}
    bound = gsd_bind.bind(plan, tasks, sidecar=sidecar)
    assert bound["units"] == [f"T-{step}" for step in EXPECTED_STEPS]
    for task, step in zip(tasks, EXPECTED_STEPS):
        assert task["notes_json"]["gsd_step"] == step
        assert bound["steps"][step]["status"] == "in-progress"

    for task in tasks:
        task["state"] = "DONE"
        result = gsd_bind.on_unit_done(task, phase=LOOP_PHASE, root=tmp_path)
        assert result["type"] == "emitted"

    events = runlog.read_events(event_type="gsd.state")
    assert len(events) == len(EXPECTED_STEPS)
    by_node = {rec["payload"]["node_id"]: rec for rec in events}
    assert set(by_node) == set(EXPECTED_STEPS)
    for step in EXPECTED_STEPS:
        rec = by_node[step]
        assert rec["type"] == "gsd.state"
        assert rec["source"] == "A05@gsd_bind"
        assert rec["task_id"] == f"T-{step}"
        assert rec["correlation_id"] == CORR
        payload = rec["payload"]
        assert payload["node_id"] == step
        assert payload["step_id"] == step
        assert payload["phaseId"] == step
        assert payload["phase"] == LOOP_PHASE
        assert (payload["from"], payload["to"]) == ("IN_PROGRESS", "DONE")
        assert payload["planning_session_id"] == CORR

    # The projection follows the units: re-binding DONE units reads done.
    again = gsd_bind.bind(plan, tasks)
    for step in EXPECTED_STEPS:
        summary = again["steps"][step]
        assert summary["status"] == "done"
        assert (summary["done"], summary["total"]) == (1, 1)
        assert summary["states"] == {f"T-{step}": "DONE"}

    # The SQLite projection persists the same per-step unit states.
    store = PhaseStateStore(tmp_path / "tasks.db")
    for step in EXPECTED_STEPS:
        store.put_phase_state(
            {
                "phase_id": step,
                "stage": "executing",
                "verdict": "unverified",
                "correlation_id": CORR,
                "evidence": {"units": {f"T-{step}": "DONE"}},
            }
        )
    rows = {row["phase_id"]: row for row in store.list_phase_states()}
    assert set(rows) == set(EXPECTED_STEPS)
    for step in EXPECTED_STEPS:
        assert rows[step]["evidence"]["units"] == {f"T-{step}": "DONE"}
    assert store.get_phase_state("1")["evidence"]["units"] == {"T-1": "DONE"}


def test_bad_phase_is_typed_refusal_and_emits_nothing(monkeypatch, tmp_path):
    """A non-loop phase refuses with a typed reason; the runlog stays empty."""
    _isolate(monkeypatch, tmp_path)
    task = _task("T-9", state="DONE")
    task["notes_json"]["gsd_step"] = "1"
    result = gsd_bind.on_unit_done(task, phase="frobnicate", root=tmp_path)
    assert result["type"] == "refused"
    assert result["reason"]["code"] == "invalid-event"
    assert result["reason"]["field"] == "phase"
    assert runlog.read_events(event_type="gsd.state") == []


def test_unbound_unit_is_typed_refusal_and_emits_nothing(monkeypatch, tmp_path):
    """A unit with no gsd_step binding refuses on node_id; nothing is emitted."""
    _isolate(monkeypatch, tmp_path)
    result = gsd_bind.on_unit_done(_task("T-orphan", state="DONE"), phase=LOOP_PHASE, root=tmp_path)
    assert result["type"] == "refused"
    assert result["reason"]["code"] == "invalid-event"
    assert result["reason"]["field"] == "node_id"
    assert runlog.read_events(event_type="gsd.state") == []
