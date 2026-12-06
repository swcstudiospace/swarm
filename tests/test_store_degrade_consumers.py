"""X1 store-aware degradation (consumers): fabric names the function, recall serves stale, status carries the map.

Covers swarm/fabric.py, swarm/recall.py and scripts/orch_status.py against the
sibling unit's swarm/store_capabilities.py PLAN API (FUNCTIONS, refresh,
report_outcome, for_planning/labels, plus get/unavailable). Most tests install
a stub implementing that API for controlled map states; no-stub tests prove the
pre-X1 shapes stay byte-identical when no function can be named, and the final
test runs the real landed module end to end. Per the assignment, no
gates/formatters/test runs are invoked here.
"""

import importlib.util
import sys
import types

import pytest

from conftest import ROOT

from swarm import fabric, recall
from swarm import handover as ho

GRAPH = "ut-test-00000001"

SEED_ENTRIES = [{"kind": "lesson", "text": "cache keys need a version suffix"}]


# ------------------------------------------------------------------ fixtures


class _StubMap:
    """Minimal PLAN-API implementation of the sibling store_capabilities module.

    refresh() parses graph_health per-store states (store names map to
    functions per the X1 store law); report_outcome() moves a function
    down/degraded on failure and recovers it toward up on success;
    for_planning()/labels() expose the states for orch_status + handover.
    """

    FUNCTIONS = ("index", "ledger", "cache", "memory", "docs", "embeddings", "anchor")
    _STORES = {
        "timescale": "index",
        "greptime": "ledger",
        "dragonfly": "cache",
        "redis": "cache",
        "hindsight": "memory",
        "lightrag": "docs",
        "tei": "embeddings",
        "devnet": "anchor",
    }

    def __init__(self):
        self.states = {func: "up" for func in self.FUNCTIONS}
        self.reports = []

    def refresh(self, env=None, health_reply=None):
        health = health_reply if isinstance(health_reply, dict) else {}
        parsed = {}
        for key, value in health.items():
            func = self._STORES.get(str(key).lower(), str(key).lower())
            if func in self.FUNCTIONS and isinstance(value, str):
                parsed[func] = value
        self.states = {func: parsed.get(func, "unknown") for func in self.FUNCTIONS}
        return dict(self.states)

    def report_outcome(self, function, ok, kind=""):
        self.reports.append((function, ok, kind))
        if function in self.FUNCTIONS:
            if ok:
                if self.states[function] != "down":
                    self.states[function] = "up"
            else:
                self.states[function] = "degraded" if self.states[function] == "up" else "down"

    def for_planning(self):
        return {"functions": dict(self.states)}

    def labels(self):
        return {"functions": dict(self.states)}

    def kill(self, *funcs):
        for func in funcs:
            self.states[func] = "down"


@pytest.fixture
def capmap(monkeypatch):
    """Install the PLAN-API stub as the sibling store_capabilities module."""
    import swarm

    stub = _StubMap()
    mod = types.ModuleType("swarm.store_capabilities")
    for name in ("FUNCTIONS", "refresh", "report_outcome", "for_planning", "labels"):
        setattr(mod, name, getattr(stub, name))
    monkeypatch.setitem(sys.modules, "swarm.store_capabilities", mod)
    monkeypatch.setattr(swarm, "store_capabilities", mod, raising=False)
    return stub


@pytest.fixture(autouse=True)
def _clean_cache():
    recall.reset_cache()
    yield
    recall.reset_cache()


class _Rig:
    """Fake substrate + runlog: records calls, answers per tool name."""

    def __init__(self, monkeypatch, replies=None):
        self.calls = []
        self.emits = []
        self.replies = replies or {}
        monkeypatch.setattr(fabric.substrate_client, "mcp_call", self.mcp_call)
        monkeypatch.setattr(fabric.runlog, "emit", self.emit)

    def mcp_call(self, tool, arguments, env=None, *, surface=None):
        self.calls.append(tool)
        reply = self.replies.get(tool)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def emit(self, event_type, payload, **kwargs):
        self.emits.append((event_type, payload))
        return {"type": event_type, "payload": payload}


def _load_orch_status():
    spec = importlib.util.spec_from_file_location("orch_status_x1_under_test", ROOT / "scripts" / "orch_status.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seed_memory(monkeypatch, node_id):
    """A fresh pack for ``node_id`` so a later outage has a last-good cache entry."""
    monkeypatch.setattr(recall.substrate_client, "enabled", lambda env=None: True)
    monkeypatch.setattr(recall.substrate_client, "mcp_call_json", lambda tool, args, env=None, **kw: SEED_ENTRIES)
    fresh = recall.fetch_pack(node_id, "code.backend", None)
    assert fresh["source"] == "memory"
    return fresh


def _no_sibling():
    """Skip when the sibling map module has landed (the no-evidence shape no longer applies)."""
    if importlib.util.find_spec("swarm.store_capabilities") is not None:
        pytest.skip("sibling map module landed; the no-evidence shape no longer applies")


# -------------------------------------------------------------------- fabric


def test_frontier_names_index_from_health_store_key(monkeypatch):
    _Rig(monkeypatch, replies={"graph_frontier": None, "graph_health": {"timescale": "down", "ok": False}})
    got = fabric.check_frontier(GRAPH, ["a"])
    assert got["status"] == "fabric-absent"
    assert got["functions"] == ["index"]
    assert got["degradations"] == [{"function": "index", "window": "plan-time-check", "fallback": "local-ready-governs"}]
    assert fabric.frontier_line_for(got) == "fabric frontier: index unavailable (local governs)"


def test_frontier_generic_absent_without_evidence(monkeypatch):
    _no_sibling()
    _Rig(monkeypatch, replies={"graph_frontier": None, "graph_health": None})
    got = fabric.check_frontier(GRAPH, ["a"])
    assert got == {"status": "fabric-absent", "fabric_ready": [], "local_ready": ["a"], "drift": None, "health": {}}
    assert fabric.frontier_check_line(GRAPH, ["a"]) == "fabric frontier: absent"


def test_frontier_map_evidence_names_function_and_reports_outcome(monkeypatch, capmap):
    capmap.kill("index")
    _Rig(monkeypatch, replies={"graph_frontier": None, "graph_health": {"ok": True}})
    monkeypatch.delenv("SUBSTRATE_URL", raising=False)
    monkeypatch.delenv("SUBSTRATE_DISABLED", raising=False)
    got = fabric.check_frontier(GRAPH, ["a"])
    assert got["functions"] == ["index"]
    assert "index" in fabric.frontier_check_line(GRAPH, ["a"])
    assert ("index", False, "off") in capmap.reports  # fabric off: no signal
    monkeypatch.setenv("SUBSTRATE_URL", "http://substrate.test:8787/")
    fabric.check_frontier(GRAPH, ["a"])
    assert ("index", False, "unreachable") in capmap.reports  # fabric on but silent: names the miss


@pytest.mark.parametrize(
    "store_key,function", [("timescale", "index"), ("hindsight", "memory"), ("lightrag", "docs"), ("tei", "embeddings")]
)
def test_per_store_kill_names_exact_function(monkeypatch, store_key, function):
    _Rig(monkeypatch, replies={"graph_frontier": None, "graph_health": {store_key: "degraded"}})
    got = fabric.check_frontier(GRAPH, ["a"])
    assert got["functions"] == [function]
    assert got["degradations"] == [{"function": function, "window": "plan-time-check", "fallback": "local-ready-governs"}]
    line = fabric.frontier_line_for(got)
    assert function in line and "unavailable" in line


# -------------------------------------------------------------------- recall


def test_recall_serves_stale_when_memory_down(monkeypatch, capmap):
    fresh = _seed_memory(monkeypatch, "X1-mem")
    capmap.kill("memory")

    def boom(*args, **kwargs):
        raise RuntimeError("memory down")

    monkeypatch.setattr(recall.substrate_client, "mcp_call_json", boom)
    got = recall.fetch_pack("X1-mem", "code.backend", None)
    assert got["source"] == "stale" and got["stale"] is True
    assert got["pack"] == fresh["pack"]
    assert got["degradations"] == [{"function": "memory", "window": "recall-fetch", "fallback": "stale-cache"}]
    section = recall.render_section(got)
    assert "[lesson]" in section and "stale" in section.lower()


def test_recall_defers_when_embeddings_down_without_asking(monkeypatch, capmap):
    fresh = _seed_memory(monkeypatch, "X1-emb")
    capmap.kill("embeddings")
    calls = []

    def spy(tool, args, env=None, **kwargs):
        calls.append(tool)
        return SEED_ENTRIES

    monkeypatch.setattr(recall.substrate_client, "mcp_call_json", spy)
    got = recall.fetch_pack("X1-emb", "code.backend", None)
    assert calls == []  # deferred: the substrate is never asked
    assert got["source"] == "stale" and got["deferral"] == "defer-recall-planning"
    assert got["pack"] == fresh["pack"]
    assert got["degradations"] == [{"function": "embeddings", "window": "recall-fetch", "fallback": "defer-recall-planning"}]
    assert recall.planning_state(None) == {
        "proceed": False,
        "reason": "defer-recall-planning",
        "function": "embeddings",
        "degradations": got["degradations"],
    }


def test_recall_kill_docs_lists_docs_and_observed_failure(monkeypatch, capmap):
    fresh = _seed_memory(monkeypatch, "X1-docs")
    capmap.kill("docs")

    def boom(*args, **kwargs):
        raise RuntimeError("docs path down")

    monkeypatch.setattr(recall.substrate_client, "mcp_call_json", boom)
    got = recall.fetch_pack("X1-docs", "code.backend", None)
    assert got["source"] == "stale" and got["pack"] == fresh["pack"]
    assert [entry["function"] for entry in got["degradations"]] == ["docs", "memory"]
    assert all(entry["fallback"] == "stale-cache" for entry in got["degradations"])


def test_recall_exact_absent_without_cache_or_evidence(monkeypatch):
    _no_sibling()
    monkeypatch.setattr(recall.substrate_client, "enabled", lambda env=None: True)

    def boom(*args, **kwargs):
        raise RuntimeError("substrate exploded")

    monkeypatch.setattr(recall.substrate_client, "mcp_call_json", boom)
    assert recall.fetch_pack("X1-fresh", "x") == {"pack": [], "source": "absent", "node_id": "X1-fresh"}


def test_stale_pack_never_renders_as_fresh():
    pack = {"pack": [{"kind": "outcome", "text": "A05 finished in 2 turns"}], "source": "stale", "stale": True, "node_id": "X1-s"}
    assert pack["source"] != "memory"
    section = recall.render_section(pack)
    assert "stale" in section.lower()
    assert "never coordination truth" in section


# -------------------------------------------------------------------- status


def test_capability_state_unknown_without_sibling():
    _no_sibling()
    orch_status = _load_orch_status()
    assert orch_status._capability_state() == {
        "status": "unknown",
        "functions": {
            "index": "unknown",
            "ledger": "unknown",
            "cache": "unknown",
            "memory": "unknown",
            "docs": "unknown",
            "embeddings": "unknown",
            "anchor": "unknown",
        },
        "recall_planning": {"proceed": True, "reason": None},
    }


def test_status_payload_carries_capability_map(tmp_path, capmap):
    from swarm.script_base import Ctx
    from swarm.taskstore import TaskStore

    orch_status = _load_orch_status()
    capmap.kill("index", "embeddings")
    store = TaskStore(root=tmp_path)
    store.create(task_id="X1-t1", correlation_id="corr-x1", capability="code.backend", agent_id="A05")
    out = orch_status._status(Ctx("A01", "orch_status", None, "corr-x1", False, tmp_path))
    assert out["tasks"] and out["tasks"][0]["task_id"] == "X1-t1"
    capabilities = out["capabilities"]
    assert capabilities["status"] == "ok"
    assert capabilities["functions"]["index"] == "down"
    assert capabilities["functions"]["embeddings"] == "down"
    assert capabilities["recall_planning"] == {"proceed": False, "reason": "defer-recall-planning"}


# ------------------------------------------------------------------ handover


def test_handover_lists_used_degradations(monkeypatch, capmap, tmp_path):
    _Rig(monkeypatch, replies={"graph_frontier": None, "graph_health": {"timescale": "down"}})
    fabric_record = fabric.check_frontier(GRAPH, ["a"])
    assert fabric_record["functions"] == ["index"]
    _seed_memory(monkeypatch, "X1-ho")
    capmap.kill("memory")

    def boom(*args, **kwargs):
        raise RuntimeError("memory down")

    monkeypatch.setattr(recall.substrate_client, "mcp_call_json", boom)
    pack = recall.fetch_pack("X1-ho", "code.backend", None)
    assert pack["source"] == "stale"

    entries = fabric.collect_degradations(fabric_record, pack)
    assert [(entry["function"], entry["window"], entry["fallback"]) for entry in entries] == [
        ("index", "plan-time-check", "local-ready-governs"),
        ("memory", "recall-fetch", "stale-cache"),
    ]
    lines = [f"store degradation: {entry['function']} down during {entry['window']}, fallback {entry['fallback']}" for entry in entries]
    doc = {
        "correlation_id": "corr-x1",
        "task_id": "X1-h1",
        "from_agent": "A05",
        "to_agent": "A08",
        "goal": "Land the consumer degradations",
        "completed": ["fabric names the function", "recall serves stale packs"],
        "remaining": ["Wire the map into the plan-time record"],
        "decisions": [{"decision": "Stale, never fresh", "rationale": "Cache is never coordination truth"}],
        "artifacts": [{"kind": "file", "uri": "swarm/recall.py", "digest": "sha256:" + "b" * 64, "producer": "A05"}],
        "open_questions": [],
        "blockers": [],
        "constraints": lines,
        "verification": {"status": "partial", "confidence": 0.6, "checks": ["consumer tests added"]},
    }
    written = ho.write_handover(doc, root=tmp_path, emit=False)
    stored = written["document"]
    assert all(line in stored["constraints"] for line in lines)
    assert ho.validate_handover(stored) == []
    assert written["digest"].startswith("sha256:")


def test_real_sibling_map_end_to_end(monkeypatch):
    """The landed sibling module drives the consumers without a stub."""
    real = pytest.importorskip("swarm.store_capabilities")
    real.reset()
    try:
        real.refresh(None, {"hindsight": "down", "tei": "down", "timescale": "up"})
        assert real.get("memory") == "down" and real.get("embeddings") == "down"
        # fabric: map evidence names the functions even when health is silent
        _Rig(monkeypatch, replies={"graph_frontier": None, "graph_health": {"ok": True}})
        got = fabric.check_frontier(GRAPH, ["a"])
        assert got["functions"] == ["memory", "embeddings"]
        assert fabric.frontier_line_for(got) == "fabric frontier: memory, embeddings unavailable (local governs)"
        # recall planning defers on the real embeddings-down
        plan = recall.planning_state(None)
        assert plan["proceed"] is False and plan["reason"] == "defer-recall-planning"
        assert plan["degradations"] == [{"function": "embeddings", "window": "recall-fetch", "fallback": "defer-recall-planning"}]
        assert fabric.collect_degradations(got) == got["degradations"]
    finally:
        real.reset()
