"""W1 integration: plan-time frontier cross-check, wave reorder, brief line.

Fabric fixture follows tests/test_fabric.py: monkeypatched ``mcp_call`` in
``swarm.fabric`` (via ``fabric.substrate_client``) plus a recording runlog.
"""
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import ROOT
from swarm import fabric
from swarm.taskstore import TaskStore

GRAPH = "ut-test-00000001"


# --------------------------------------------------------------------------- rigs
class _Rig:
    """Fake substrate + runlog: records calls, answers per tool name (test_fabric pattern)."""

    def __init__(self, monkeypatch, replies=None):
        self.calls = []
        self.emits = []
        self.replies = replies or {}
        monkeypatch.setattr(fabric.substrate_client, "mcp_call", self.mcp_call)
        monkeypatch.setattr(fabric.runlog, "emit", self.emit)

    def mcp_call(self, tool, arguments, env=None, *, surface=None):
        self.calls.append((tool, arguments, surface))
        reply = self.replies.get(tool)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def emit(self, event_type, payload, **kwargs):
        self.emits.append((event_type, payload))
        return {"type": event_type, "payload": payload}

    def drift_emits(self):
        return [p for t, p in self.emits if t == "stage.drift"]


def _frontier_rig(monkeypatch, ready, health=None):
    replies = {"graph_frontier": {"ready": list(ready)},
               "graph_health": health if health is not None else {"ok": True}}
    return _Rig(monkeypatch, replies=replies)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def orch_plan(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    for name in ("SWARM_SIGNING_KEY", "SWARM_ED25519_KEY", "SWARM_ED25519_KEY_FILE",
                 "SWARM_REQUIRE_KEY", "SWARM_ALLOW_INSECURE_DEV_KEY", "SWARM_AGENT_SESSION",
                 "SWARM_CHILD", "SUBSTRATE_URL"):
        monkeypatch.delenv(name, raising=False)
    return _load("orch_plan_fabric_integration", "scripts/orch_plan.py")


@pytest.fixture
def swarm_run():
    return _load("swarm_run_fabric_integration", "scripts/swarm_run.py")


def _plan_args(**overrides):
    args = SimpleNamespace(graph_id=None, brief=None, brief_text="fabric integration fixture",
                           plan=None, slices=None, slices_json=None, pattern="hotfix",
                           prefix="BOOT", risk_class="medium", priority="P1",
                           acceptance=["fixture acceptance"], workbook=None)
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def _plan_ctx(tmp_path, corr):
    from swarm.script_base import Ctx
    return Ctx("A01", "orch_plan", "ignored-caller-task", corr, False, tmp_path)


def _run_plan(orch_plan, tmp_path, monkeypatch, corr, fabric_ready, **overrides):
    """Run orch_plan.run with the fabric frontier answering ``fabric_ready`` (None = absent)."""
    if fabric_ready is None:
        rig = _Rig(monkeypatch, replies={"graph_frontier": None, "graph_health": None})
    else:
        rig = _frontier_rig(monkeypatch, fabric_ready)
    monkeypatch.setattr(orch_plan.substrate_tee, "lookup_graph_id",
                        lambda correlation_id, root=None: GRAPH)
    result = orch_plan.run(_plan_args(**overrides), _plan_ctx(tmp_path, corr))
    return result, rig



# ----------------------------------------------------------------- frontier line
def test_frontier_check_line_agree(monkeypatch):
    _frontier_rig(monkeypatch, ["b", "a"])
    assert fabric.frontier_check_line(GRAPH, ["a", "b"]) == "fabric frontier: agree"


def test_frontier_check_line_drift_counts(monkeypatch):
    rig = _frontier_rig(monkeypatch, ["a", "c"])
    assert fabric.frontier_check_line(GRAPH, ["a", "b"]) == "fabric frontier: drift (2 local, 2 fabric)"
    assert len(rig.drift_emits()) == 1  # exactly one drift event, lodged by check_frontier


def test_frontier_check_line_absent_never_raises(monkeypatch):
    _Rig(monkeypatch, replies={"graph_frontier": RuntimeError("boom"),
                               "graph_health": RuntimeError("boom")})
    assert fabric.frontier_check_line(GRAPH, ["a"]) == "fabric frontier: absent"
    assert fabric.frontier_check_line("", ["a"]) == "fabric frontier: absent"
    assert fabric.frontier_check_line(None, ["a"]) == "fabric frontier: absent"


def test_frontier_line_for_renders_recorded_payload_without_calling(monkeypatch):
    rig = _frontier_rig(monkeypatch, ["zzz"])
    recorded = {"status": "drift", "local_ready": ["a"], "fabric_ready": ["a", "b"]}
    assert fabric.frontier_line_for(recorded) == "fabric frontier: drift (1 local, 2 fabric)"
    assert fabric.frontier_line_for({"status": "agree"}) == "fabric frontier: agree"
    assert fabric.frontier_line_for(None) == "fabric frontier: absent"
    assert rig.calls == []  # pure formatting: no second check, no second event


# ------------------------------------------------------------------ plan-time core
def test_plan_time_cross_check_records_agree(orch_plan, tmp_path, monkeypatch):
    result, _rig = _run_plan(orch_plan, tmp_path, monkeypatch, "corr-fabric-agree", ["BOOT-rca"])
    assert result["fabric"] == {"status": "agree", "local_ready": ["BOOT-rca"],
                                "fabric_ready": ["BOOT-rca"]}
    assert "fabric frontier: agree" in result["summary"]
    plan = json.loads(Path(result["plan_file"]).read_text())
    assert plan["fabric"] == result["fabric"]


def test_plan_time_cross_check_records_drift_once(orch_plan, tmp_path, monkeypatch):
    result, rig = _run_plan(orch_plan, tmp_path, monkeypatch, "corr-fabric-drift",
                            ["BOOT-other", "BOOT-rca"])
    assert result["fabric"]["status"] == "drift"
    assert result["fabric"]["local_ready"] == ["BOOT-rca"]
    assert result["fabric"]["fabric_ready"] == ["BOOT-other", "BOOT-rca"]
    assert result["fabric"]["drift"]["fabric_ready"] == ["BOOT-other", "BOOT-rca"]
    assert result["fabric"]["drift"]["local_ready"] == ["BOOT-rca"]
    assert "fabric frontier: drift (1 local, 2 fabric)" in result["summary"]
    plan = json.loads(Path(result["plan_file"]).read_text())
    assert plan["fabric"] == result["fabric"]
    drift = rig.drift_emits()
    assert len(drift) == 1  # check_frontier lodges it; orch_plan must not double-emit
    assert drift[0]["fabric_ready"] == ["BOOT-other", "BOOT-rca"]


def test_plan_time_cross_check_absent_leaves_plan_unchanged(orch_plan, tmp_path, monkeypatch):
    result, _rig = _run_plan(orch_plan, tmp_path, monkeypatch, "corr-fabric-absent", None)
    assert result["fabric"] == {"status": "fabric-absent", "local_ready": ["BOOT-rca"],
                                "fabric_ready": []}
    assert "fabric frontier: absent" in result["summary"]
    assert len(result["tasks"]) == 8  # hotfix pattern untouched by fabric absence
    plan = json.loads(Path(result["plan_file"]).read_text())
    assert plan["fabric"]["status"] == "fabric-absent"


def test_plan_time_cross_check_no_graph_id_is_absent(orch_plan, tmp_path, monkeypatch):
    _frontier_rig(monkeypatch, ["BOOT-rca"])
    monkeypatch.setattr(orch_plan.substrate_tee, "lookup_graph_id",
                        lambda correlation_id, root=None: None)
    result = orch_plan.run(_plan_args(), _plan_ctx(tmp_path, "corr-fabric-nograph"))
    assert result["fabric"]["status"] == "fabric-absent"
    assert "fabric frontier: absent" in result["summary"]


def test_plan_time_custom_plan_uses_args_graph_id(orch_plan, tmp_path, monkeypatch):
    plan_path = tmp_path / "custom.json"
    plan_path.write_text(json.dumps({"tasks": [
        {"id": "a", "capability": "code.backend", "agent": "A05", "title": "A",
         "depends_on": [], "gates": []},
        {"id": "b", "capability": "code.frontend", "agent": "A06", "title": "B",
         "depends_on": ["a"], "gates": []},
    ]}))
    _frontier_rig(monkeypatch, ["CUST-a"])

    def no_lookup(correlation_id, root=None):
        raise AssertionError("custom plans must use args.graph_id, not lookup_graph_id")

    monkeypatch.setattr(orch_plan.substrate_tee, "lookup_graph_id", no_lookup)
    result = orch_plan.run(_plan_args(plan=str(plan_path), graph_id=GRAPH, prefix="CUST"),
                           _plan_ctx(tmp_path, "corr-fabric-custom"))
    assert result["fabric"] == {"status": "agree", "local_ready": ["CUST-a"],
                                "fabric_ready": ["CUST-a"]}
    assert "fabric frontier: agree" in result["summary"]


# --------------------------------------------------------------- wave boundaries
def _wave_store(tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    for tid, agent, cap in (("T-short", "A05", "code.backend"),
                            ("T-mid", "A06", "code.frontend"),
                            ("T-long", "A03", "design.blueprint")):
        store.create(task_id=tid, correlation_id="c-wave", capability=cap, agent_id=agent, title=tid)
    store.set_notes("T-short", cost_estimate={"seconds": 10, "source": "recorded"})
    store.set_notes("T-long", cost_estimate={"seconds": 600, "source": "recorded"})
    return store


def test_wave_reorder_long_pole_first_within_batch(swarm_run, tmp_path, monkeypatch):
    emits = []
    monkeypatch.setattr("swarm.runlog.emit",
                        lambda event_type, payload, **kw: emits.append((event_type, payload)) or {})
    store = _wave_store(tmp_path)
    ready = [store.get(t) for t in ("T-short", "T-mid", "T-long")]
    batch, waiting = swarm_run.select_batch(store, ready, 3, None)
    assert [t["task_id"] for t, _ in batch] == ["T-long", "T-mid", "T-short"]
    assert waiting == []
    predicted = [p for t, p in emits if t == "wave.predicted"]
    assert len(predicted) == 1  # one predicted line per wave
    assert predicted[0]["predicted_makespan_s"] == 600
    assert predicted[0]["line"] == "wave predicted_makespan_s=600 (fabric)"


def test_wave_reorder_preserves_claims_and_selection(swarm_run, tmp_path, monkeypatch):
    monkeypatch.setattr("swarm.runlog.emit", lambda event_type, payload, **kw: {})
    store = _wave_store(tmp_path)
    store.set_notes("T-long", claims=["x/**"])
    store.set_notes("T-mid", claims=["x/y.py"])  # overlaps T-long's claim
    ready = [store.get(t) for t in ("T-mid", "T-long", "T-short")]
    from swarm.claims import ClaimTable
    skipped = {}
    batch, _ = swarm_run.select_batch(store, ready, 3, None, claims=ClaimTable(), skipped=skipped)
    ids = [t["task_id"] for t, _ in batch]
    assert "T-long" not in ids  # claim-conflicted task is never pulled in by reordering
    assert skipped.get("T-long", "").startswith("claim-conflict:")
    assert sorted(ids) == ["T-mid", "T-short"]  # only selected members, reordered among themselves
    assert ids[0] == "T-mid"  # default 300s beats short's recorded 10s


def test_wave_reorder_without_estimates_keeps_order_and_emits_once(swarm_run, tmp_path, monkeypatch):
    emits = []
    monkeypatch.setattr("swarm.runlog.emit",
                        lambda event_type, payload, **kw: emits.append((event_type, payload)) or {})
    store = TaskStore(tmp_path / "tasks.db")
    for tid in ("T-1", "T-2"):
        store.create(task_id=tid, correlation_id="c-wave2", capability="code.backend",
                     agent_id="A05", title=tid)
    ready = [store.get(t) for t in ("T-1", "T-2")]
    batch, _ = swarm_run.select_batch(store, ready, 1, None)  # second has no free slot
    assert [t["task_id"] for t, _ in batch] == ["T-1"]
    predicted = [p for t, p in emits if t == "wave.predicted"]
    assert len(predicted) == 1 and predicted[0]["predicted_makespan_s"] == 300  # fabric default


# ------------------------------------------------------------- brief context line
def test_brief_line_from_notes_record(swarm_run, tmp_path):
    line = swarm_run.fabric_frontier_line(
        tmp_path, "corr-brief-notes",
        {"fabric": {"status": "agree", "local_ready": ["a"], "fabric_ready": ["a"]}})
    assert line == "fabric frontier: agree"


def test_brief_line_from_plan_json(swarm_run, tmp_path, monkeypatch):
    sdir = tmp_path / ".swarm"
    (sdir / "plans").mkdir(parents=True)
    corr = "corr-brief-plan"
    (sdir / "plans" / f"{corr}.json").write_text(json.dumps(
        {"correlation_id": corr, "fabric": {"status": "drift", "local_ready": ["a"],
                                           "fabric_ready": ["a", "b"]}}))
    monkeypatch.setenv("SWARM_DIR", str(sdir))
    assert swarm_run.fabric_frontier_line(tmp_path, corr) == "fabric frontier: drift (1 local, 2 fabric)"


def test_brief_line_absent_when_no_record(swarm_run, tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    assert swarm_run.fabric_frontier_line(tmp_path, "corr-brief-none") == ""


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
