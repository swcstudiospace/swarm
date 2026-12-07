"""SW-10 scorecard: the five Graph Engineering metrics computed from
workspace evidence, plus the F5 train-format closeout hash.

Fixture workspaces are built on the real TaskStore (tasks, verdicts,
transitions in a real tasks.db) plus hand-written plan snapshots and
an SW-5 foreign surface, so every metric is asserted against numbers
computed by hand from the fixture.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from swarm.scorecard import closeout_hash, compute_scorecard, read_workspace
from swarm.taskstore import TaskStore

CORR = "corr-scorecard-1"


def _task(store: TaskStore, task_id: str) -> None:
    store.create(
        task_id=task_id,
        correlation_id=CORR,
        capability="code.backend",
        agent_id="A-test",
        title=task_id,
        depends_on=[],
        acceptance=[],
        notes={"gates": []},
    )


def _drive(store: TaskStore, task_id: str, *states: str) -> None:
    for state in ("VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS", *states):
        store.transition(task_id, state, actor="t", reason="fixture")


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".swarm" / "plans").mkdir(parents=True)
    (root / ".swarm" / "foreign").mkdir(parents=True)
    store = TaskStore(path=root / ".swarm" / "tasks.db")
    # 4 tasks: 3 DONE (one looped), 1 IN_PROGRESS.
    _task(store, "T-done-clean")
    _task(store, "T-done-looped")
    _task(store, "T-done-plain")
    _task(store, "T-open")
    for tid in ("T-done-clean", "T-done-looped", "T-done-plain"):
        _drive(store, tid, "IN_REVIEW", "APPROVED", "DONE")
    _drive(store, "T-open")
    conn = sqlite3.connect(root / ".swarm" / "tasks.db")
    try:
        conn.execute("UPDATE tasks SET rework_loops = 2 WHERE task_id = 'T-done-looped'")
        # Verdicts: T-done-clean passes first try; T-done-looped fails
        # then passes (first verdict counts); T-open passes.
        verdicts = [
            ("T-done-clean", "quality", "pass", 100.0),
            ("T-done-looped", "quality", "fail", 100.0),
            ("T-done-looped", "quality", "pass", 200.0),
            ("T-open", "review", "pass", 100.0),
        ]
        conn.executemany(
            "INSERT INTO verdicts (task_id, gate, verdict, agent_id, findings, ts) VALUES (?, ?, ?, 'A-g', '[]', ?)",
            verdicts,
        )
        # Notes: one task with workbook steps, one with a sandbox binding.
        conn.execute(
            "UPDATE tasks SET notes = ? WHERE task_id = 'T-done-clean'",
            (json.dumps({"workbook_steps": {"s1": {"state": "done"}}}),),
        )
        conn.execute(
            "UPDATE tasks SET notes = ? WHERE task_id = 'T-done-looped'",
            (json.dumps({"sandbox_binding": {"child_graph_id": "realm:session:x"}}),),
        )
        conn.commit()
    finally:
        conn.close()
    # Plan snapshot: predicted 100s; the correlation's actual span is
    # derived from its transition timestamps below — pin them instead
    # of trusting wall time: rewrite ts to a 150s span.
    conn = sqlite3.connect(root / ".swarm" / "tasks.db")
    try:
        rows = conn.execute("SELECT id FROM transitions ORDER BY id").fetchall()
        base = 1_000_000.0
        for i, (row_id,) in enumerate(rows):
            ts = base + (150.0 if i == len(rows) - 1 else 0.0)
            conn.execute("UPDATE transitions SET ts = ? WHERE id = ?", (ts, row_id))
        conn.commit()
    finally:
        conn.close()
    plan = {"correlation_id": CORR, "pattern": "feature", "tasks": [],
            "cost": {"status": "cost-model", "predicted_makespan_s": 100}}
    (root / ".swarm" / "plans" / f"{CORR}.json").write_text(json.dumps(plan), encoding="utf-8")
    # Foreign surface: two results, one ok.
    (root / ".swarm" / "foreign" / "d1.result.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    (root / ".swarm" / "foreign" / "d2.result.json").write_text(json.dumps({"ok": False}), encoding="utf-8")
    # One child loop-back event.
    (root / ".swarm" / "events.jsonl").write_text(
        json.dumps({"type": "note", "kind": "graph.child_loopback"}) + "\n", encoding="utf-8"
    )
    return root


def test_all_five_metrics_from_evidence(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    doc = compute_scorecard([("proj", root)], milestone="M1", generated_at="2026-12-07T00:00:00Z")
    (row,) = doc["projects"]
    metrics = row["metrics"]
    # Makespan: predicted 100, actual span 150 -> relative error 0.5.
    assert metrics["makespan_prediction_error"] == {
        "value": 0.5, "n": 1, "kind": "median_relative_error",
    }
    # Loop-back: 1 of 3 DONE tasks looped; 1 child loop-back event.
    assert metrics["loop_back_rate"]["value"] == pytest.approx(1 / 3, abs=1e-4)
    assert metrics["loop_back_rate"]["n"] == 3
    assert metrics["loop_back_rate"]["child_loopback_events"] == 1
    # First pass: (clean, quality) pass; (looped, quality) fail-first;
    # (open, review) pass -> 2/3.
    assert metrics["first_pass_gate_rate"]["value"] == pytest.approx(2 / 3, abs=1e-4)
    assert metrics["first_pass_gate_rate"]["n"] == 3
    # Foreign: 1 ok of 2.
    assert metrics["foreign_node_success_rate"] == {"value": 0.5, "n": 2, "succeeded": 1}
    # Trace: no phase_state, pstack never persisted -> full = 0; swarm
    # layer covers all 4 tasks (each has transitions); workbook 1/4;
    # realm 1/4; ultrathink 0.
    trace = metrics["trace_completeness"]
    assert trace["value"] == 0.0
    assert trace["n"] == 4
    assert trace["layer_coverage"] == {
        "ultrathink": 0.0, "swarm": 1.0, "workbook": 0.25, "realm": 0.25, "pstack": 0.0,
    }
    assert row["evidence"]["tasks"] == 4
    assert row["evidence"]["plan_cost_records"] == 1


def test_missing_evidence_is_null_with_reason(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    (root / ".swarm").mkdir(parents=True)
    doc = compute_scorecard([("empty", root)], milestone="M1", generated_at="t")
    metrics = doc["projects"][0]["metrics"]
    for metric in metrics.values():
        assert metric["value"] is None
        assert metric["reason"]
    ev = read_workspace("empty", root)
    assert ev["tasks"] == []


def test_closeout_hash_is_deterministic_and_field_sensitive() -> None:
    h1 = closeout_hash("swarm", "FSM Program", "tree-abc", "ci-def")
    h2 = closeout_hash("swarm", "FSM Program", "tree-abc", "ci-def")
    assert h1 == h2 and len(h1) == 64
    assert closeout_hash("swarm", "FSM Program", "tree-xyz", "ci-def") != h1
    assert closeout_hash("realm", "FSM Program", "tree-abc", "ci-def") != h1
    assert closeout_hash("swarm", "Other", "tree-abc", "ci-def") != h1
    assert closeout_hash("swarm", "FSM Program", "tree-abc", "ci-zzz") != h1
