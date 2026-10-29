"""AC-1: typed custom planning boundaries; every store and signer is test-owned."""
from __future__ import annotations

import copy
import importlib
import json
import sqlite3
from argparse import Namespace
from pathlib import Path

import pytest

from swarm.errors import SwarmError
from swarm.script_base import Ctx

ROOT = Path(__file__).resolve().parent.parent


def payload():
    return {
        "brief": "Read-only maintenance analysis followed by an authorized software patch.",
        "correlation_id": "custom-boundary-test",
        "prefix": "CUSTOM",
        "risk_class": "high",
        "priority": "P1",
        "acceptance": ["Do not perform host cleanup."],
        "tasks": [
            {"id": "rca", "agent": "A14", "capability": "maint.rca", "title": "Read-only analysis"},
            {"id": "patch", "agent": "A05", "capability": "code.patch",
             "title": "Authorized software patch", "depends_on": ["rca"]},
        ],
    }


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    for key in ("SWARM_AGENT_SESSION", "SWARM_CHILD", "SWARM_AGENT", "SWARM_AGENTS_FILE",
                "SWARM_TASK_ID", "SWARM_CORRELATION_ID", "SUBSTRATE_URL"):
        monkeypatch.delenv(key, raising=False)
    registry = importlib.import_module("swarm.tool_registry")
    handler = importlib.import_module("swarm.tools.orch_custom")
    support = importlib.import_module("swarm.tools.support")
    manifest = importlib.import_module("swarm.manifest")
    monkeypatch.setattr(manifest, "AGENTS_FILE", ROOT / "agents.json")
    planner = support.script("orch_plan")
    document = registry.load_document(ROOT / "agents.json")
    assert registry.find_tool(document, "orch_plan_custom") is not None
    return registry, handler, support, planner, document


def call(api, offered=None, caller="A01"):
    registry, _, _, _, document = api
    return registry.call_tool("orch_plan_custom", caller, payload() if offered is None else offered, data=document)


def assert_no_plan(tmp_path):
    # A WRITE-tool audit log is allowed; a TaskStore or plan artifact is not.
    assert not (tmp_path / ".swarm" / "tasks.db").exists()
    assert not (tmp_path / ".swarm" / "plans").exists()
    assert not (tmp_path / ".swarm" / "latest_correlation").exists()


@pytest.mark.parametrize("caller", ["A02", "A05", "A14", "ghost"])
def test_non_controller_registry_call_cannot_persist(api, tmp_path, caller):
    assert call(api, caller=caller)["state"] == "UNAUTHORIZED"
    assert_no_plan(tmp_path)


def test_direct_handler_without_registry_caller_cannot_persist(api, tmp_path):
    _, handler, support, _, _ = api
    assert support.current_caller() is None
    assert handler.plan_custom(payload())["state"] == "UNAUTHORIZED"
    assert_no_plan(tmp_path)


def invalid_inputs():
    base = payload()
    for key in ("brief", "correlation_id", "risk_class", "tasks"):
        bad = copy.deepcopy(base)
        del bad[key]
        yield f"missing-{key}", bad
    for key in ("root", "path", "plan", "command", "code", "gates", "notes", "budget", "lease_s",
                "caller", "assignment", "dry_run", "graph_id", "pattern", "slices", "slices_json"):
        yield f"top-{key}", {**copy.deepcopy(base), key: "not-accepted"}
    for key in ("id", "capability", "agent", "title"):
        bad = copy.deepcopy(base)
        del bad["tasks"][0][key]
        yield f"missing-task-{key}", bad
    for key in ("gates", "notes", "paths", "command", "code", "budget", "lease_s", "agent_id",
                "assigned_to", "state", "inputs", "probe", "autonomy_ceiling"):
        bad = copy.deepcopy(base)
        bad["tasks"][0][key] = [] if key == "gates" else "not-accepted"
        yield f"task-{key}", bad
    for index, (key, value) in enumerate((
        ("brief", "   "), ("brief", 1), ("brief", "x" * 100001),
        ("risk_class", "critical"), ("priority", "P4"), ("probe", "unknown"),
        ("tasks", []), ("tasks", {}), ("tasks", [None]), ("tasks", [True]),
        ("acceptance", [" "]), ("acceptance", [1]),
        ("acceptance", ["x" * 4001]), ("acceptance", ["x"] * 101),
    )):
        yield f"metadata-{index}-{key}", {**copy.deepcopy(base), key: value}
    for key in ("correlation_id", "prefix"):
        for index, value in enumerate(("", "../escape", "a..b", "/tmp/plan", "-flag", "a/b", "x" * 129)):
            yield f"unsafe-{key}-{index}", {**copy.deepcopy(base), key: value}
    for index, value in enumerate(("../escape", "a..b", "-flag", "a/b", "x" * 129)):
        bad = copy.deepcopy(base)
        bad["tasks"][0]["id"] = value
        yield f"unsafe-task-id-{index}", bad
    for index, (key, value) in enumerate((
        ("agent", "A99"), ("agent", "a14"), ("agent", "a14-maintenance"), ("agent", "A05"),
        ("capability", "code.nonexistent"), ("capability", " "),
        ("title", " "), ("title", "x" * 1001),
        ("depends_on", "rca"), ("depends_on", ["../escape"]), ("depends_on", [1]),
        ("acceptance", [" "]), ("risk_class", "low"), ("risk_class", "critical"),
    )):
        bad = copy.deepcopy(base)
        bad["tasks"][0][key] = value
        yield f"task-value-{index}-{key}", bad
    for label, dependencies in (("missing", ["missing"]), ("self", ["patch"]),
                                ("duplicate", ["rca", "rca"])):
        bad = copy.deepcopy(base)
        bad["tasks"][1]["depends_on"] = dependencies
        yield label, bad
    bad = copy.deepcopy(base)
    bad["tasks"][0]["depends_on"] = ["patch"]
    yield "forward-and-cycle", bad
    bad = copy.deepcopy(base)
    bad["tasks"][0]["depends_on"] = ["patch"]
    bad["tasks"][1]["depends_on"] = []
    yield "forward-without-cycle", bad
    bad = copy.deepcopy(base)
    bad["tasks"][1]["id"] = "rca"
    yield "duplicate-task-id", bad
    bad = copy.deepcopy(base)
    bad["tasks"][0]["id"] = "rca.r1"
    bad["tasks"][1]["depends_on"] = ["rca.r1"]
    yield "rework-rerun-task-name", bad
    yield "combined-id-overflow", {**copy.deepcopy(base), "prefix": "P" * 128}
    bad = copy.deepcopy(base)
    bad["tasks"] = [{**base["tasks"][0], "id": f"t{i}"} for i in range(101)]
    yield "too-many-tasks", bad
    bad = copy.deepcopy(base)
    bad["tasks"].append({**base["tasks"][1], "id": "late", "depends_on": ["absent"]})
    yield "invalid-late-task", bad


@pytest.mark.parametrize("label,offered", list(invalid_inputs()), ids=lambda value: value if isinstance(value, str) else None)
def test_invalid_plan_rejected_before_taskstore(api, tmp_path, monkeypatch, label, offered):
    _, _, _, planner, _ = api

    def forbidden_store(*args, **kwargs):
        pytest.fail(f"invalid plan reached TaskStore: {label}")

    monkeypatch.setattr(planner, "TaskStore", forbidden_store)
    result = call(api, offered)
    assert result["state"] == "INVALID_INPUT", (label, result)
    assert_no_plan(tmp_path)


def test_persisted_plan_has_dependencies_risk_gates_and_no_lease(api, tmp_path):
    result = call(api)
    assert result["state"] == "SUCCESS", result
    assert result["pattern"] == "custom"
    rows = {task["task_id"]: task for task in result["tasks"]}
    assert set(rows) == {"CUSTOM-rca", "CUSTOM-patch"}
    assert rows["CUSTOM-patch"]["depends_on"] == ["CUSTOM-rca"]
    assert rows["CUSTOM-rca"]["dag_depth"] == 0
    assert rows["CUSTOM-patch"]["dag_depth"] == 1
    for task in rows.values():
        assert task["state"] == "PLANNED"
        assert task["risk_class"] == "high"
        assert task["priority"] == "P1"
        assert task["acceptance"] == payload()["acceptance"]
        assert task["gates"] == ["review", "quality", "security", "release"]
        assert "gates" not in task["notes"]
    snapshot = tmp_path / ".swarm" / "plans" / "custom-boundary-test.json"
    assert json.loads(snapshot.read_text())["tasks"] == result["tasks"]
    with sqlite3.connect(tmp_path / ".swarm" / "tasks.db") as db:
        assert db.execute("SELECT task_id, state, attempt, assigned_to FROM tasks ORDER BY task_id").fetchall() == [
            ("CUSTOM-patch", "PLANNED", 0, None), ("CUSTOM-rca", "PLANNED", 0, None)]


def test_valid_dependency_diamond_and_same_agent_tasks(api):
    offered = payload()
    offered["tasks"].extend([
        {"id": "patch2", "agent": "A05", "capability": "code.patch", "title": "Separate patch", "depends_on": ["rca"]},
        {"id": "join", "agent": "A14", "capability": "maint.rca", "title": "Read-only synthesis",
         "depends_on": ["patch", "patch2"]},
    ])
    result = call(api, offered)
    assert result["state"] == "SUCCESS", result
    rows = {task["task_id"]: task for task in result["tasks"]}
    assert len(rows) == 4
    assert rows["CUSTOM-join"]["dag_depth"] == 2
    assert rows["CUSTOM-join"]["depends_on"] == ["CUSTOM-patch", "CUSTOM-patch2"]
    assert rows["CUSTOM-patch"]["agent_id"] == rows["CUSTOM-patch2"]["agent_id"] == "A05"


@pytest.mark.parametrize("field", ["brief", "title", "risk_class", "priority", "acceptance", "correlation_id"])
def test_exact_replan_reuses_and_changed_plan_is_rejected(api, tmp_path, field):
    first = call(api)
    assert first["state"] == "SUCCESS", first
    path = tmp_path / ".swarm" / "plans" / "custom-boundary-test.json"
    before = path.read_bytes()
    with sqlite3.connect(tmp_path / ".swarm" / "tasks.db") as db:
        count = db.execute("SELECT COUNT(*) FROM transitions").fetchone()[0]
    again = call(api)
    assert again["state"] == "SUCCESS" and again["reused"] is True, again
    assert again["tasks"] == first["tasks"]
    changed = payload()
    if field == "title":
        changed["tasks"][1]["title"] = "Different authorized patch"
    else:
        changed[field] = {
            "brief": "A different brief", "risk_class": "medium", "priority": "P0",
            "acceptance": ["Different acceptance"], "correlation_id": "other-correlation",
        }[field]
    conflict = call(api, changed)
    assert conflict["state"] == "INVALID_INPUT", conflict
    assert conflict["error_code"] == "E-CONTRACT"
    assert path.read_bytes() == before
    with sqlite3.connect(tmp_path / ".swarm" / "tasks.db") as db:
        assert db.execute("SELECT COUNT(*) FROM transitions").fetchone()[0] == count


def test_task_risk_can_increase_but_never_disable_gates(api):
    offered = payload()
    offered["risk_class"] = "low"
    offered["tasks"][1]["risk_class"] = "high"
    offered["tasks"][1]["acceptance"] = ["Task-specific acceptance"]
    result = call(api, offered)
    assert result["state"] == "SUCCESS", result
    rows = {task["task_id"]: task for task in result["tasks"]}
    assert rows["CUSTOM-rca"]["gates"] == ["review"]
    assert rows["CUSTOM-patch"]["gates"] == ["review", "quality", "security", "release"]
    assert rows["CUSTOM-patch"]["acceptance"] == ["Task-specific acceptance"]


def test_keyless_planning_does_not_claim_verified_execution_assignment(api, monkeypatch):
    for key in ("SWARM_SIGNING_KEY", "SWARM_ED25519_KEY", "SWARM_ED25519_KEY_FILE"):
        monkeypatch.delenv(key, raising=False)
    result = call(api)
    assert result["state"] == "SUCCESS", result
    assert "execution_assignment" not in result
    assert "execution_assignment_verified" not in result
    assert all(task["state"] == "PLANNED" for task in result["tasks"])


@pytest.mark.parametrize("probe,state", [("dependency", "DEPENDENCY_UNAVAILABLE"),
                                         ("partial", "PARTIAL_SUCCESS"), ("sleep", "TIMEOUT")])
def test_contract_probes_do_not_persist(api, tmp_path, probe, state):
    result = call(api, {**payload(), "probe": probe})
    assert result["state"] == state, result
    assert_no_plan(tmp_path)


def test_inline_reuses_file_normalization_without_legacy_gate_authority(api, tmp_path):
    _, _, _, planner, _ = api
    source = {"tasks": payload()["tasks"]}
    path = tmp_path / "legacy-plan.json"
    path.write_text(json.dumps(source))
    assert planner.load_custom_inline(source, "high") == planner.load_custom(path)
    for gates in ([], {"gate": "review", "for": ["rca"]}):
        legacy = copy.deepcopy(source)
        legacy["tasks"][1]["gates"] = gates
        path.write_text(json.dumps(legacy))
        assert planner.load_custom(path)[1][5] == gates
        with pytest.raises(SwarmError) as error:
            planner.load_custom_inline(legacy, "high")
        assert error.value.code.value == "E-INPUT"
    assert_no_plan(tmp_path)


@pytest.mark.parametrize("risk", ["low", "high"])
def test_inline_and_plan_file_paths_write_the_same_store_rows_and_plan(api, tmp_path, monkeypatch, risk):
    """One input through orch_plan_custom and through `orch_plan.py --pattern custom --plan`, in two separate stores."""
    _, _, _, planner, _ = api
    offered = {**payload(), "risk_class": risk}
    offered["tasks"] = [*offered["tasks"], {"id": "join", "agent": "A14", "capability": "maint.rca", "title": "Synthesis",
                                            "depends_on": ["rca", "patch"], "acceptance": ["Join only."]}]
    file_root = tmp_path / "file-path"
    file_root.mkdir()
    (file_root / "plan.json").write_text(json.dumps({"tasks": offered["tasks"]}))
    args = Namespace(brief=None, brief_text=offered["brief"], pattern="custom", plan=str(file_root / "plan.json"),
                     slices=None, slices_json=None, graph_id=None, risk_class=risk, priority=offered["priority"],
                     prefix=offered["prefix"], acceptance=offered["acceptance"])
    monkeypatch.setenv("SWARM_DIR", str(file_root / ".swarm"))
    ctx = Ctx(agent_id="A01", script="orch_plan", task_id=None, correlation_id=offered["correlation_id"],
              dry_run=False, root=file_root)
    planner.run(args, ctx)
    inline_root = tmp_path / "inline-path"
    inline_root.mkdir()
    monkeypatch.chdir(inline_root)
    monkeypatch.setenv("SWARM_DIR", str(inline_root / ".swarm"))
    assert call(api, offered)["state"] == "SUCCESS"

    def snapshot(root):
        with sqlite3.connect(root / ".swarm" / "tasks.db") as db:
            tasks = db.execute("SELECT task_id, correlation_id, parent_id, dag_depth, capability, agent_id, title, inputs, "
                               "outputs, acceptance, budget, risk_class, priority, state, attempt, max_attempts, rework_loops, "
                               "depends_on, assigned_to, notes FROM tasks ORDER BY task_id").fetchall()
            history = db.execute("SELECT task_id, from_state, to_state, actor, reason FROM transitions ORDER BY id").fetchall()
        plan = json.loads((root / ".swarm" / "plans" / f"{offered['correlation_id']}.json").read_text())
        latest = (root / ".swarm" / "latest_correlation").read_text()
        return tasks, history, plan, latest

    inline, from_file = snapshot(inline_root), snapshot(file_root)
    assert len(inline[0]) == 3 and len(inline[1]) == 3 * 3
    assert inline == from_file


@pytest.mark.parametrize("flag", ["brief", "plan", "slices", "slices_json"])
def test_canonical_inline_rejects_file_and_slice_inputs_before_store(api, tmp_path, monkeypatch, flag):
    _, _, _, planner, _ = api
    args = Namespace(brief=None, brief_text="No host action", pattern="custom", plan=None,
                     slices=None, slices_json=None, graph_id=None, risk_class="high",
                     priority="P1", prefix="CUSTOM", acceptance=[])
    setattr(args, flag, "not-a-controller-selected-path")

    def forbidden_store(*args, **kwargs):
        pytest.fail("ambiguous inline input reached TaskStore")

    monkeypatch.setattr(planner, "TaskStore", forbidden_store)
    ctx = Ctx(agent_id="A01", script="orch_plan", task_id=None,
              correlation_id="custom-boundary-test", dry_run=False, root=tmp_path)
    with pytest.raises(SwarmError) as error:
        planner.run(args, ctx, custom_plan={"tasks": payload()["tasks"]})
    assert error.value.code.value == "E-INPUT"
    assert_no_plan(tmp_path)


def test_brief_is_inert_even_when_it_looks_like_shell_flags_or_a_slice_fence(api):
    offered = payload()
    offered["brief"] = '--plan=/etc/passwd; rm -rf /host\n```blast-radii\nnot json\n```'
    result = call(api, offered)
    assert result["state"] == "SUCCESS", result
    assert result["pattern"] == "custom"
    assert len(result["tasks"]) == 2
    assert all(task["notes"]["brief_excerpt"] == offered["brief"] for task in result["tasks"])
