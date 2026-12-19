"""E18 scorecard v2: the five programme metrics computed from workspace
evidence, publication of the scorecard as a programme record, and the
graph-generated closeout.

Fixture workspaces are built on the real TaskStore plus hand-written
plan records and runlog lines, so every measured metric is asserted
against numbers computed by hand from the fixture. The two metrics the
spec declares unmeasurable in this programme — routing accuracy
(not-yet-instrumented) and pack usefulness (blocked by E8) — are
asserted to be reported exactly that way, never as numbers.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from swarm.graph_compiler import compile_graph
from swarm.scorecard import closeout_hash
from swarm.scorecard_v2 import (
    compute_scorecard_v2,
    generate_closeout,
    publish_scorecard,
    write_closeout,
)
from swarm.taskstore import TaskStore

CORR = "corr-scorecard-v2-1"


def _drive(store: TaskStore, task_id: str) -> None:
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
    for state in ("VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS", "IN_REVIEW", "APPROVED", "DONE"):
        store.transition(task_id, state, actor="t", reason="fixture")


def _set_span(db: Path, task_id: str, start: float, end: float) -> None:
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT id FROM transitions WHERE task_id = ? ORDER BY id", (task_id,)
        ).fetchall()
        for i, (row_id,) in enumerate(rows):
            ts = end if i == len(rows) - 1 else start
            conn.execute("UPDATE transitions SET ts = ? WHERE id = ?", (ts, row_id))
        conn.commit()
    finally:
        conn.close()


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".swarm" / "plans").mkdir(parents=True)
    store = TaskStore(path=root / ".swarm" / "tasks.db")
    for tid in ("T-a", "T-b", "T-c"):
        _drive(store, tid)
    db = root / ".swarm" / "tasks.db"
    # Spans: T-a 100s, T-b 100s, T-c 50s; correlation envelope 100s.
    _set_span(db, "T-a", 1000.0, 1100.0)
    _set_span(db, "T-b", 1000.0, 1100.0)
    _set_span(db, "T-c", 1000.0, 1050.0)
    # One persisted E13 dispatch ticket on T-a.
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "UPDATE tasks SET notes = ? WHERE task_id = 'T-a'",
            (
                json.dumps(
                    {
                        "dispatch_ticket": {
                            "ticket_id": "ticket-1",
                            "task_id": "T-a",
                            "claim_state": "tools-released",
                        }
                    }
                ),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    # Plan record: 4 nodes layered [2, 2] by depends_on.
    plan = {
        "correlation_id": CORR,
        "pattern": "feature",
        "tasks": [
            {"id": "n1", "depends_on": []},
            {"id": "n2", "depends_on": []},
            {"id": "n3", "depends_on": ["n1"]},
            {"id": "n4", "depends_on": ["n1", "n2"]},
        ],
        "cost": {"status": "cost-model", "predicted_makespan_s": 100},
    }
    (root / ".swarm" / "plans" / f"{CORR}.json").write_text(json.dumps(plan), encoding="utf-8")
    # Runlog: 2 issued, 1 released, 1 refused E13 pre-flight records.
    lines = [
        {"type": "workbook.ticket.issued", "source": "workbook_dispatch"},
        {"type": "workbook.ticket.issued", "source": "workbook_dispatch"},
        {"type": "workbook.tools.released", "source": "workbook_dispatch"},
        {"type": "workbook.dispatch.refused", "source": "workbook_dispatch"},
    ]
    (root / ".swarm" / "events.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )
    return root


def test_v2_metrics_from_evidence(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    doc = compute_scorecard_v2([("proj", root)], milestone="M1", generated_at="2026-12-19T00:00:00Z")
    assert doc["version"] == 2
    (row,) = doc["projects"]
    metrics = row["metrics"]
    # Decomposition: widths [2, 2] (n3 and n4 both depend only on
    # wave-0 nodes) -> mean 2.0 over 2 waves, 4 nodes.
    decomp = metrics["decomposition"]
    assert decomp["status"] == "measured"
    assert decomp["value"] == 2.0
    assert decomp["n"] == 2
    assert decomp["plans"] == 1
    assert decomp["nodes"] == 4
    assert decomp["max_wave_width"] == 2
    # Parallelism: (100 + 100 + 50) / (100 * 3) = 0.8333, one correlation.
    par = metrics["parallelism_efficiency"]
    assert par["status"] == "measured"
    assert par["value"] == pytest.approx(250 / 300, abs=1e-4)
    assert par["n"] == 1
    # Pre-flight catch: 1 refusal over 4 pre-flight decisions; 1 ticket stored.
    pre = metrics["preflight_catch_rate"]
    assert pre["status"] == "measured"
    assert pre["value"] == 0.25
    assert pre["n"] == 4
    assert pre["issued"] == 2
    assert pre["released"] == 1
    assert pre["refused"] == 1
    assert pre["tickets_in_store"] == 1
    assert row["evidence"]["tickets_in_store"] == 1


def test_v2_unmeasurable_metrics_are_honest(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    doc = compute_scorecard_v2([("proj", root)], milestone="M1", generated_at="t")
    metrics = doc["projects"][0]["metrics"]
    routing = metrics["routing_accuracy"]
    assert routing["value"] is None
    assert routing["status"] == "not-yet-instrumented"
    assert "SWU-5" in routing["reason"]
    pack = metrics["pack_usefulness"]
    assert pack["value"] is None
    assert pack["status"] == "blocked-by-E8"
    assert pack["blocked_by"] == "E8"
    assert "SPE-46136" in pack["reason"]


def test_v2_missing_evidence_is_null_with_reason(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    (root / ".swarm").mkdir(parents=True)
    doc = compute_scorecard_v2([("empty", root)], milestone="M1", generated_at="t")
    metrics = doc["projects"][0]["metrics"]
    for name in ("decomposition", "parallelism_efficiency", "preflight_catch_rate"):
        assert metrics[name]["value"] is None
        assert metrics[name]["status"] == "no-evidence"
        assert metrics[name]["reason"]
    # The spec-honesty statuses do not depend on evidence being present.
    assert metrics["routing_accuracy"]["status"] == "not-yet-instrumented"
    assert metrics["pack_usefulness"]["status"] == "blocked-by-E8"


def test_v2_decomposition_uses_dag_depth_when_present(tmp_path: Path) -> None:
    root = tmp_path / "depths"
    (root / ".swarm" / "plans").mkdir(parents=True)
    plan = {
        "correlation_id": "corr-depths",
        "tasks": [
            {"id": "a", "dag_depth": 0},
            {"id": "b", "dag_depth": 0},
            {"id": "c", "dag_depth": 1},
        ],
    }
    (root / ".swarm" / "plans" / "corr-depths.json").write_text(json.dumps(plan), encoding="utf-8")
    doc = compute_scorecard_v2([("depths", root)], milestone="M1", generated_at="t")
    decomp = doc["projects"][0]["metrics"]["decomposition"]
    # Widths [2, 1] -> mean 1.5.
    assert decomp["value"] == 1.5
    assert decomp["n"] == 2
    assert decomp["nodes"] == 3


def test_publish_scorecard_writes_the_programme_record(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    doc = compute_scorecard_v2([("proj", root)], milestone="M1", generated_at="t")
    out = tmp_path / "published"
    result = publish_scorecard(doc, out)
    published = json.loads(Path(result["json_path"]).read_text(encoding="utf-8"))
    assert published == doc
    md = Path(result["markdown_path"]).read_text(encoding="utf-8")
    assert "routing_accuracy" in md
    assert "not-yet-instrumented" in md
    assert "blocked-by-E8" in md
    assert len(result["digest"]) == 64
    # Re-publishing the same document yields the same digest.
    assert publish_scorecard(doc, out)["digest"] == result["digest"]


def test_closeout_generated_from_graph_and_scorecard(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    doc = compute_scorecard_v2([("proj", root)], milestone="M1", generated_at="t")
    graph = compile_graph(
        [
            {"id": "A", "depends_on": []},
            {"id": "B", "depends_on": []},
            {"id": "C", "depends_on": ["A"]},
        ],
        origin="e18-test",
    )
    closeout = generate_closeout(
        programme="P-SPE-20",
        milestone="M1",
        graph=graph,
        scorecard=doc,
        tree_hash="tree-abc",
        ci_verdict_hash="ci-def",
        generated_at="t",
    )
    assert closeout["graph"]["nodes"] == 3
    assert closeout["graph"]["waves"] == 2
    assert closeout["graph"]["wave_widths"] == [2, 1]
    assert closeout["graph"]["digest"] == graph["digest"]
    (row,) = closeout["projects"]
    assert row["closeout_hash"] == closeout_hash("proj", "M1", "tree-abc", "ci-def")
    # Honesty section: exactly the two unmeasured metrics, with reasons.
    honesty = {(h["metric"], h["status"]) for h in closeout["honesty"]}
    assert honesty == {
        ("routing_accuracy", "not-yet-instrumented"),
        ("pack_usefulness", "blocked-by-E8"),
    }
    out = tmp_path / "closeout"
    result = write_closeout(closeout, out)
    written = json.loads(Path(result["json_path"]).read_text(encoding="utf-8"))
    assert written == closeout
    md = Path(result["markdown_path"]).read_text(encoding="utf-8")
    assert "Honesty" in md
    assert "blocked-by-E8" in md
    assert len(result["digest"]) == 64
