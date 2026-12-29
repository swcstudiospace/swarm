"""Graph intake (U38): validate_graph/schedule_waves and orch_plan custom-plan wiring."""
import json
from pathlib import Path

import pytest

from conftest import ROOT, run_script
from swarm.errors import SwarmError
from swarm.graph_intake import schedule_waves, validate_graph
from swarm.taskstore import TaskStore


def _task(tid, deps=()):
    return {"id": tid, "depends_on": list(deps)}


DIAMOND = [_task("a"), _task("b", ["a"]), _task("c", ["a"]), _task("d", ["b", "c"])]


def _assert_typed(tasks, fragment):
    with pytest.raises(SwarmError) as info:
        validate_graph(tasks)
    assert info.value.code.value == "E-INPUT"
    assert fragment in str(info.value)
    # schedule_waves must refuse rather than return partial waves.
    with pytest.raises(SwarmError) as info2:
        schedule_waves(tasks)
    assert fragment in str(info2.value)


def test_duplicate_id_refused():
    _assert_typed([_task("a"), _task("a")], "graph-duplicate-id: a")


def test_dangling_ref_refused():
    _assert_typed([_task("a", ["missing"])], "graph-dangling-ref: a depends on missing missing")


def test_self_loop_refused():
    _assert_typed([_task("a", ["a"])], "graph-self-loop: a")


def test_cycle_refused_with_actual_path():
    _assert_typed([_task("a", ["b"]), _task("b", ["a"])], "graph-cycle: a -> b -> a")


def test_valid_diamond_waves_order_stable():
    assert schedule_waves(DIAMOND) == [["a"], ["b", "c"], ["d"]]
    validate_graph(DIAMOND)  # no raise


def test_long_dependency_chain_validates_without_recursion():
    # Iterative DFS: no per-level Python frames, so no RecursionError.
    tasks = [_task(f"t{i}", [f"t{i - 1}"] if i else []) for i in range(3000)]
    validate_graph(tasks)


def _custom_plan(tmp_path: Path, tasks: list[dict]) -> Path:
    plan = tmp_path / "plan.json"
    full = [{"capability": "code.backend", "agent": "A05", "title": t["id"], **t} for t in tasks]
    plan.write_text(json.dumps({"tasks": full}), encoding="utf-8")
    return plan


def _orch_plan(tmp_path: Path, plan: Path):
    return run_script("orch_plan.py", "--plan", str(plan), "--prefix", "G", "--repo", str(tmp_path),
                      "--json", env={"SWARM_DIR": str(tmp_path / ".swarm")})


def test_orch_plan_cycle_refused_and_no_tasks_written(tmp_path):
    plan = _custom_plan(tmp_path, [_task("a", ["b"]), _task("b", ["a"])])
    done = _orch_plan(tmp_path, plan)
    assert done.returncode != 0, done.stdout + done.stderr
    assert "graph-cycle: a -> b -> a" in done.stdout + done.stderr
    db = tmp_path / ".swarm" / "tasks.db"
    if db.exists():
        with TaskStore(path=db, read_only=True) as store:
            assert store.list() == []
    plans_dir = tmp_path / ".swarm" / "plans"
    assert not plans_dir.exists() or list(plans_dir.glob("*.json")) == []


@pytest.mark.parametrize("tasks,fragment", [
    ([_task("a", ["missing"])], "graph-dangling-ref: a depends on missing missing"),
    ([_task("a"), _task("a")], "graph-duplicate-id: a"),
    ([_task("a", ["a"])], "graph-self-loop: a"),
])
def test_load_custom_refuses_invalid_graphs(tmp_path, tasks, fragment):
    import importlib.util
    spec = importlib.util.spec_from_file_location("orch_plan_graph_test", ROOT / "scripts" / "orch_plan.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    plan = _custom_plan(tmp_path, tasks)
    with pytest.raises(SwarmError) as info:
        mod.load_custom(plan)
    assert info.value.code.value == "E-INPUT"
    assert fragment in str(info.value)


def test_load_custom_synthesizes_gate_rows_for_a_medium_task(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("orch_plan_gate_test", ROOT / "scripts" / "orch_plan.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"tasks": [
        {"id": "work", "capability": "code.backend", "agent": "A05", "title": "work",
         "depends_on": [], "gates": ["review", "quality"], "risk_class": "medium"},
    ]}), encoding="utf-8")
    rows = mod.load_custom(plan)
    # Fixed synthesis order (quality before review) regardless of the gates list order.
    assert [r[0] for r in rows] == ["work", "gate-quality", "gate-review"]
    by_id = {r[0]: r for r in rows}
    quality = by_id["gate-quality"]
    assert quality[1:3] == ("gate.quality", "A08")
    assert quality[3] == "quality gate (synthesized for custom plan)"
    assert quality[4] == ["work"]
    assert quality[5] == {"gate": "quality", "for": ["work"]}
    assert quality[6] is None and quality[7] == []
    review = by_id["gate-review"]
    assert review[1:3] == ("gate.review", "A09")
    assert review[4] == ["work"]
    assert review[5] == {"gate": "review", "for": ["work"]}
    assert review[6] is None and review[7] == []


def test_orch_plan_custom_plan_json_contains_waves(tmp_path):
    plan = _custom_plan(tmp_path, DIAMOND)
    done = _orch_plan(tmp_path, plan)
    assert done.returncode == 0, done.stdout + done.stderr
    body = json.loads(done.stdout)
    assert body["waves"] == [["a"], ["b", "c"], ["d"]]
    plan_json = json.loads(Path(body["plan_file"]).read_text(encoding="utf-8"))
    assert plan_json["waves"] == [["a"], ["b", "c"], ["d"]]
    # graph_node stamps the raw graph/task id without disturbing the plan.
    by_suffix = {t["task_id"].removeprefix("G-"): t for t in plan_json["tasks"]}
    assert by_suffix["a"]["notes"]["graph_node"] == "a"
    assert by_suffix["d"]["notes"]["graph_node"] == "d"
