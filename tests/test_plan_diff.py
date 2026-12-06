"""Tests for swarm.plan_diff.diff_compiled_vs_actual (X9 plan compilation)."""

from swarm.plan_diff import diff_compiled_vs_actual


def _record():
    return {
        "compiler": "swarm.graph_compiler",
        "compiler_version": "1",
        "origin": "gsd",
        "graph_id": "plan:abc123",
        "nodes": ["a", "b", "c", "d"],
        "waves": [["a", "b"], ["c"], ["d"]],
        "digest": "deadbeef",
    }


def _row(task_id, state, step=None, updated_at=0, **extra):
    notes = dict(extra.pop("notes_json", {}))
    if step is not None:
        notes["gsd_step"] = step
    row = {
        "task_id": task_id,
        "correlation_id": "corr-1",
        "state": state,
        "rework_loops": 0,
        "depends_on": [],
        "notes_json": notes,
        "created_at": 0,
        "updated_at": updated_at,
    }
    row.update(extra)
    return row


def test_divergent_fixture_produces_expected_diff():
    record = _record()
    rows = [
        # Wave-0 node completing late.
        _row("T-a", "DONE", step="a", updated_at=30),
        # Bound but never DONE -> skipped.
        _row("T-b", "IN_PROGRESS", step="b", updated_at=5),
        # No row at all for "c" -> skipped.
        # Reworked DONE unit (stash convention from taskstore.transition).
        _row(
            "T-d",
            "DONE",
            step="d",
            updated_at=10,
            rework_loops=1,
            notes_json={"rework_evidence": [{"result": {"ok": False}}]},
        ),
        # No compiled node -> added mid-run.
        _row("T-x", "DONE", updated_at=20),
    ]

    diff = diff_compiled_vs_actual(record, rows)

    assert diff["graph_id"] == "plan:abc123"
    assert diff["digest"] == "deadbeef"
    assert diff["added_mid_run"] == ["T-x"]
    assert diff["skipped"] == ["b", "c"]
    assert diff["looped_back"] == ["T-d"]
    assert diff["wave_changes"] == [
        {
            "first_completed": "d",
            "then_completed": "a",
            "first_wave": 2,
            "then_wave": 0,
        }
    ]


def test_clean_run_diffs_empty():
    record = _record()
    rows = [
        _row("T-a", "DONE", step="a", updated_at=1),
        _row("T-b", "DONE", step="b", updated_at=2),
        _row("T-c", "DONE", step="c", updated_at=3),
        _row("T-d", "APPROVED", step="d", updated_at=4),
    ]

    diff = diff_compiled_vs_actual(record, rows)

    assert diff["added_mid_run"] == []
    assert diff["skipped"] == []
    assert diff["looped_back"] == []
    assert diff["wave_changes"] == []


def test_history_only_rework_counts_as_looped_not_skipped():
    record = _record()
    rows = [
        _row("T-a", "DONE", step="a", updated_at=1),
        _row("T-b", "DONE", step="b", updated_at=2),
        _row("T-c", "DONE", step="c", updated_at=3),
        _row(
            "T-d",
            "IN_PROGRESS",
            step="d",
            updated_at=4,
            history=[
                {"from_state": "IN_PROGRESS", "to_state": "DONE", "ts": 3.5},
                {"from_state": "DONE", "to_state": "CHANGES_REQUESTED", "ts": 3.6},
            ],
        ),
    ]

    diff = diff_compiled_vs_actual(record, rows)

    # It reached DONE once, so it is not skipped; the DONE-then-reopen
    # history marks it looped back.
    assert diff["skipped"] == []
    assert diff["looped_back"] == ["T-d"]
    assert diff["added_mid_run"] == []


def test_task_id_fallback_binding_and_unbound_step_binding():
    record = _record()
    rows = [
        # No gsd_step, but the task id names a compiled node.
        _row("a", "DONE", updated_at=1),
        _row("T-b", "DONE", step="b", updated_at=2),
        _row("T-c", "DONE", step="c", updated_at=3),
        # gsd_step naming an unknown step: no compiled node -> added.
        _row("T-y", "DONE", step="zzz", updated_at=4),
        _row("T-d", "DONE", step="d", updated_at=5),
    ]

    diff = diff_compiled_vs_actual(record, rows)

    assert diff["added_mid_run"] == ["T-y"]
    assert diff["skipped"] == []
    assert diff["looped_back"] == []
    assert diff["wave_changes"] == []
