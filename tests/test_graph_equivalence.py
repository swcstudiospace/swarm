"""U40: mechanical equivalence and graph-seeded dry-run evidence for Ultrathink graph intake.

(1) Equivalence: a small fixture graph summary (the ``graphId`` / ``nodes``
(id, kind, title, steps, ``depends_on``) / ``waves`` shape that
``scripts/orch_from_graph.py`` accepts) is converted to an orch_plan custom
plan, and the result is compared with a hand-written brief-form expectation
of the same work. The comparison asserts on the three shape fields only --
``(capability, agent, depends_on-sorted)`` as a multiset, plus ``waves``
when present -- because downstream gates, leases and handovers read those
fields. Other converted-plan fields (``id`` / ``node_id`` / ``kind``,
``title``, ``acceptance``, ``risk_class``, ``gates``, ``graph_id``,
``summary_sha256``) may legitimately differ from a brief-form plan and are
not compared here.

(1b) Gate synthesis: ``orch_plan.load_custom`` now synthesizes a gate task
for each gate kind the converted tasks declare -- here ``gate-quality``
(A08, ``gate.quality``, for the one medium A05 task) and ``gate-review``
(A09, ``gate.review``, for every review-gated task). The brief-form
expectation below therefore includes those two synthesized rows, with
``depends_on`` naming the gated task ids in the unprefixed form
``load_custom`` emits, and the graph-seeded run expects 5 graph tasks + 2
synthesized gate tasks, all DONE.

(2) Graph-seeded run: the SAME fixture graph -> ``orch_from_graph`` ->
``orch_plan --pattern custom`` in a tmp SWARM_DIR -> ``swarm_run --dry-run``
must leave every task DONE. That proves an uplifted graph runs as a pool
with no A01 re-decomposition: no pattern plan is involved (the pattern is
``custom`` and no ``plan.decompose`` / A01 task is created). The throwaway
``SWARM_SIGNING_KEY`` is the one conftest's ephemeral-signing-key fixture
puts in the environment and ``run_script`` propagates to children (the same
arrangement ``tests/test_selfhost.py`` relies on via ``swarm_selfhost.py``).
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
from collections import Counter
from pathlib import Path

from conftest import ROOT, run_script

GRAPH_ID = "ut-mv00tcgl-d8215d3e"


def _fixture_graph() -> dict:
    """3-4 node graph, kept small: one understand root, two parallel
    generate nodes owned by different agents, and one critique node that
    orch_from_graph always splits into review + security tasks."""
    return {
        "graphId": GRAPH_ID,
        "root": "Graph equivalence fixture brief",
        "nodes": [
            {"id": "n1", "kind": "understand", "title": "Pin the contract",
             "depends_on": [], "steps": ["Write the spec for the fixture change"]},
            {"id": "n2", "kind": "generate", "title": "Backend change",
             "depends_on": ["n1"], "steps": ["Edit src/api.py"]},
            {"id": "n3", "kind": "generate", "title": "Docs change",
             "depends_on": ["n1"], "steps": ["Edit docs/GUIDE.md"]},
            {"id": "n4", "kind": "critique", "title": "Review the change",
             "depends_on": ["n2", "n3"], "steps": ["Review the implementation and threat-model it"]},
        ],
        "waves": [
            {"wave": 1, "parallel": False, "ids": ["n1"]},
            {"wave": 2, "parallel": True, "ids": ["n2", "n3"]},
            {"wave": 3, "parallel": False, "ids": ["n4"]},
        ],
    }


# Hand-written brief-form expectation of the same task set: what a brief
# describing the fixture's work would be decomposed into, written out by
# hand here rather than derived from orch_from_graph's output. The critique
# node appears as its two explicit review/security tasks, so a downstream
# task's depends_on names those tasks, not the node. The last two rows are
# the gate tasks orch_plan.load_custom synthesizes for declared gates:
# gate.quality for the medium (A05) task only, gate.review for every
# review-gated task, depends_on in the unprefixed form load_custom emits.
BRIEF_FORM_TASKS = [
    {"capability": "req.spec", "agent": "A02", "depends_on": []},
    {"capability": "code.backend", "agent": "A05", "depends_on": ["n1"]},
    {"capability": "docs.bundle", "agent": "A15", "depends_on": ["n1"]},
    {"capability": "review.code", "agent": "A09", "depends_on": ["n2", "n3"]},
    {"capability": "sec.threatmodel", "agent": "A10", "depends_on": ["n2", "n3"]},
    {"capability": "gate.quality", "agent": "A08", "depends_on": ["n2"]},
    {"capability": "gate.review", "agent": "A09",
     "depends_on": ["n1", "n2", "n3", "n4-a09", "n4-a10"]},
]
EXPECTED_WAVES = [
    {"wave": 1, "parallel": False, "ids": ["n1"]},
    {"wave": 2, "parallel": True, "ids": ["n2", "n3"]},
    {"wave": 3, "parallel": False, "ids": ["n4"]},
]
# 5 graph tasks + gate-quality / gate-review synthesized by load_custom.
EXPECTED_TASK_IDS = {"G-n1", "G-n2", "G-n3", "G-n4-a09", "G-n4-a10",
                     "G-gate-quality", "G-gate-review"}


def _shape(tasks: list[dict]) -> Counter:
    return Counter(
        (task["capability"], task["agent"], tuple(sorted(task["depends_on"])))
        for task in tasks
    )


def _convert(tmp_path: Path) -> tuple[dict, Path]:
    summary = tmp_path / "summary.json"
    summary.write_text(json.dumps(_fixture_graph()), encoding="utf-8")
    plan_path = tmp_path / "plan.json"
    proc = run_script(
        "orch_from_graph.py", "--summary", str(summary), "--out", str(plan_path), "--json",
        env={"SWARM_DIR": str(tmp_path / "graph-events")},
    )
    assert proc.returncode == 0, proc.stdout[-1500:] + proc.stderr[-1500:]
    assert json.loads(proc.stdout)["status"] == "ok"
    return json.loads(plan_path.read_text(encoding="utf-8")), plan_path


def _load_custom_rows(plan_path: Path) -> list[tuple]:
    spec = importlib.util.spec_from_file_location("_equiv_orch_plan", ROOT / "scripts" / "orch_plan.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.load_custom(plan_path)


def test_graph_plan_matches_brief_form_task_shape(tmp_path):
    plan, plan_path = _convert(tmp_path)

    # Shape of the rows orch_plan actually emits for this custom plan
    # (converted graph tasks + synthesized gate tasks), compared on the
    # three mechanical fields only: capability, agent, sorted depends_on.
    rows = _load_custom_rows(plan_path)
    actual = Counter(
        (row[1], row[2], tuple(sorted(row[4]))) for row in rows
    )
    assert actual == _shape(BRIEF_FORM_TASKS)
    # Waves are part of the shape only when the graph summary carries them.
    assert plan["waves"] == EXPECTED_WAVES


def test_graph_seeded_custom_plan_dry_runs_all_done(tmp_path):
    _plan, plan_path = _convert(tmp_path)

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    env = {"SWARM_DIR": str(tmp_path / "swarm")}

    planned = run_script(
        "orch_plan.py", "--repo", str(repo), "--pattern", "custom", "--plan", str(plan_path),
        "--graph-id", GRAPH_ID, "--prefix", "G", "--json",
        env=env,
    )
    assert planned.returncode == 0, planned.stdout[-1500:] + planned.stderr[-1500:]
    body = json.loads(planned.stdout)
    assert body["status"] == "ok" and body["pattern"] == "custom"
    correlation_id = body["correlation_id"]

    # The graph's tasks plus the two synthesized gate tasks, verbatim: no
    # re-decomposition into a pattern plan.
    assert {task["task_id"] for task in body["tasks"]} == EXPECTED_TASK_IDS
    assert {task["agent_id"] for task in body["tasks"]} == {"A02", "A05", "A15", "A09", "A10", "A08"}
    assert all(task["capability"] != "plan.decompose" for task in body["tasks"])
    by_id = {task["task_id"]: task for task in body["tasks"]}
    assert by_id["G-gate-quality"]["capability"] == "gate.quality"
    assert by_id["G-gate-quality"]["agent_id"] == "A08"
    assert sorted(by_id["G-gate-quality"]["depends_on"]) == ["G-n2"]
    assert by_id["G-gate-review"]["capability"] == "gate.review"
    assert by_id["G-gate-review"]["agent_id"] == "A09"
    assert sorted(by_id["G-gate-review"]["depends_on"]) == [
        "G-n1", "G-n2", "G-n3", "G-n4-a09", "G-n4-a10"]

    run = run_script(
        "swarm_run.py", "--dry-run", "--repo", str(repo),
        "--correlation-id", correlation_id, "--json",
        env=env,
    )
    assert run.returncode == 0, run.stdout[-1500:] + run.stderr[-1500:]
    run_body = json.loads(run.stdout)
    assert run_body["complete"] is True
    assert run_body["counts"] == {"DONE": len(EXPECTED_TASK_IDS)}

    status = run_script(
        "orch_status.py", "--repo", str(repo),
        "--correlation-id", correlation_id, "--json",
        env=env,
    )
    assert status.returncode == 0, status.stdout[-1500:] + status.stderr[-1500:]
    tasks = json.loads(status.stdout)["tasks"]
    assert {task["task_id"] for task in tasks} == EXPECTED_TASK_IDS
    assert all(task["state"] == "DONE" for task in tasks), tasks

