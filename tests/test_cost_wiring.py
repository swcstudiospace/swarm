"""X5 cost wiring: distributions reorder, thin fallback, drift flag, actuals join.

The scheduler consults ``swarm.cost_model`` (PLAN API: ``distributions`` /
``order_wave`` / ``detect_drift``) when it has landed and history governs;
otherwise the W1 point path runs with a mark -- or byte-identical when the
module is absent. The plan record carries policy + drift + predicted makespan;
``wave.predicted`` task_ids join to TaskStore actuals for the scorecard.
"""

import importlib.util
import json
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import ROOT
from swarm.taskstore import TaskStore


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def swarm_run():
    return _load("swarm_run_cost_wiring", "scripts/swarm_run.py")


@pytest.fixture
def orch_plan(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    for name in (
        "SWARM_SIGNING_KEY",
        "SWARM_ED25519_KEY",
        "SWARM_ED25519_KEY_FILE",
        "SWARM_REQUIRE_KEY",
        "SWARM_ALLOW_INSECURE_DEV_KEY",
        "SWARM_AGENT_SESSION",
        "SWARM_CHILD",
        "SUBSTRATE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    return _load("orch_plan_cost_wiring", "scripts/orch_plan.py")


# ------------------------------------------------------------------ fakes
def _make_fake(drift=None):
    """PLAN-API fake: p50/p95 distributions, policy-ordered waves, band drift."""
    fake = types.ModuleType("swarm.cost_model")
    fake.archetypes = {}
    fake.calls = []

    def _quantile(values, q):
        ordered = sorted(values)
        return ordered[min(len(ordered) - 1, int(len(ordered) * q))]

    def distributions(samples):
        return {
            arch: {"p50": _quantile(vals, 0.5), "p95": _quantile(vals, 0.95), "n": len(vals)}
            for arch, vals in (samples or {}).items()
            if vals
        }

    def order_wave(ids, dists, policy=None):
        policy = policy or {}
        pick = "p95" if policy.get("critical_p95", True) else "p50"

        def expected(tid):
            stats = (dists or {}).get(fake.archetypes.get(tid, "")) or {}
            return stats.get(pick, 300)

        ordered = sorted(ids, key=lambda tid: -expected(tid))
        return ordered, max([expected(tid) for tid in ids], default=0)

    def detect_drift(recent, history, band=0.25):
        fake.calls.append({"recent": recent, "history": history, "band": band})
        return drift

    fake.distributions = distributions
    fake.order_wave = order_wave
    fake.detect_drift = detect_drift
    return fake


def _install_fake(monkeypatch, fake):
    import swarm as swarm_pkg

    monkeypatch.setitem(sys.modules, "swarm.cost_model", fake)
    monkeypatch.setattr(swarm_pkg, "cost_model", fake, raising=False)


def _ensure_no_model(monkeypatch):
    """Remove every trace of the module so the no-model path is exercised."""
    import swarm as swarm_pkg

    monkeypatch.setitem(sys.modules, "swarm.cost_model", None)
    monkeypatch.delattr(swarm_pkg, "cost_model", raising=False)


def _seed_done(store, tid, capability, duration_s, corr="c-hist", agent="A05"):
    """A DONE task whose created/updated span and transition ts agree on the duration."""
    t1 = time.time()
    t0 = t1 - duration_s
    store.create(task_id=tid, correlation_id=corr, capability=capability, agent_id=agent, title=tid)
    store.conn.execute("UPDATE transitions SET ts=? WHERE task_id=? AND to_state='CREATED'", (t0, tid))
    chain = ["VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS", "IN_REVIEW", "APPROVED", "DONE"]
    prev = "CREATED"
    for i, state in enumerate(chain):
        ts = t0 + (t1 - t0) * (i + 1) / len(chain)
        store.conn.execute(
            "INSERT INTO transitions (task_id, from_state, to_state, actor, reason, ts) VALUES (?,?,?,?,?,?)",
            (tid, prev, state, "seed", "seed", ts),
        )
        prev = state
    store.conn.execute("UPDATE tasks SET state='DONE', created_at=?, updated_at=? WHERE task_id=?", (t0, t1, tid))
    store.conn.commit()
    return store.get(tid)


def _wave_batch(store):
    """Two fresh wave tasks whose point order (be first) inverts under history."""
    store.create(task_id="T-be", correlation_id="c-wave", capability="code.backend", agent_id="A05", title="T-be")
    store.create(task_id="T-bp", correlation_id="c-wave", capability="design.blueprint", agent_id="A03", title="T-bp")
    store.set_notes("T-be", cost_estimate={"seconds": 600, "source": "recorded"})
    store.set_notes("T-bp", cost_estimate={"seconds": 10, "source": "recorded"})
    return [store.get(t) for t in ("T-be", "T-bp")]


# ------------------------------------------------------- scheduler: history
def test_history_present_reorders_vs_point_order(swarm_run, tmp_path, monkeypatch):
    store = TaskStore(tmp_path / "tasks.db")
    for i in range(6):
        _seed_done(store, f"H-bp-{i}", "design.blueprint", 900.0)
        _seed_done(store, f"H-be-{i}", "code.backend", 5.0)
    fake = _make_fake()
    fake.archetypes = {"T-be": "code", "T-bp": "design"}
    _install_fake(monkeypatch, fake)
    emits = []
    monkeypatch.setattr("swarm.runlog.emit", lambda event_type, payload, **kw: emits.append((event_type, payload)) or {})
    batch, waiting = swarm_run.select_batch(store, _wave_batch(store), 2, None)
    # point order would lead T-be (600s estimate); distributions lead T-bp (900s p95).
    assert [t["task_id"] for t, _ in batch] == ["T-bp", "T-be"]
    assert waiting == []
    predicted = [p for t, p in emits if t == "wave.predicted"]
    assert len(predicted) == 1  # one predicted line per wave
    assert predicted[0]["cost"]["mode"] == "distribution"
    assert predicted[0]["cost"]["samples"] == {"design": 6, "code": 6}
    assert predicted[0]["predicted_makespan_s"] == 900
    assert predicted[0]["line"].endswith("(cost-dist)")


def test_thin_history_falls_back_marked(swarm_run, tmp_path, monkeypatch):
    store = TaskStore(tmp_path / "tasks.db")
    fake = _make_fake()
    fake.archetypes = {"T-be": "code", "T-bp": "design"}
    _install_fake(monkeypatch, fake)
    emits = []
    monkeypatch.setattr("swarm.runlog.emit", lambda event_type, payload, **kw: emits.append((event_type, payload)) or {})
    batch, _ = swarm_run.select_batch(store, _wave_batch(store), 2, None)
    assert [t["task_id"] for t, _ in batch] == ["T-be", "T-bp"]  # W1 point order kept
    predicted = [p for t, p in emits if t == "wave.predicted"]
    assert len(predicted) == 1
    assert predicted[0]["predicted_makespan_s"] == 600
    assert predicted[0]["line"].endswith("(fabric)")
    assert predicted[0]["cost"]["mode"] == "point"
    assert predicted[0]["cost"]["reason"] == "thin-history"


def test_no_model_keeps_w1_path_byte_identical(swarm_run, tmp_path, monkeypatch):
    _ensure_no_model(monkeypatch)
    store = TaskStore(tmp_path / "tasks.db")
    emits = []
    monkeypatch.setattr("swarm.runlog.emit", lambda event_type, payload, **kw: emits.append((event_type, payload)) or {})
    batch, _ = swarm_run.select_batch(store, _wave_batch(store), 2, None)
    assert [t["task_id"] for t, _ in batch] == ["T-be", "T-bp"]
    predicted = [p for t, p in emits if t == "wave.predicted"]
    assert len(predicted) == 1
    assert predicted[0] == {
        "predicted_makespan_s": 600,
        "line": "wave predicted_makespan_s=600 (fabric)",
        "task_ids": ["T-be", "T-bp"],
        "correlation_id": "c-wave",
    }


def test_x1_index_down_defers_to_point_order(swarm_run, tmp_path, monkeypatch):
    from swarm import store_capabilities as capabilities

    store = TaskStore(tmp_path / "tasks.db")
    for i in range(6):
        _seed_done(store, f"H-bp-{i}", "design.blueprint", 900.0)
        _seed_done(store, f"H-be-{i}", "code.backend", 5.0)
    fake = _make_fake()
    fake.archetypes = {"T-be": "code", "T-bp": "design"}
    _install_fake(monkeypatch, fake)
    monkeypatch.setattr(capabilities, "get", lambda function: "down")
    emits = []
    monkeypatch.setattr("swarm.runlog.emit", lambda event_type, payload, **kw: emits.append((event_type, payload)) or {})
    batch, _ = swarm_run.select_batch(store, _wave_batch(store), 2, None)
    assert [t["task_id"] for t, _ in batch] == ["T-be", "T-bp"]  # deferred, never failed
    predicted = [p for t, p in emits if t == "wave.predicted"]
    assert predicted[0]["cost"] == {"mode": "point", "reason": "x1-index-deferred"}


# ------------------------------------------------- plan record: cost policy
def _plan_args(**overrides):
    args = SimpleNamespace(
        graph_id=None,
        brief=None,
        brief_text="cost wiring fixture",
        plan=None,
        slices=None,
        slices_json=None,
        pattern="hotfix",
        prefix="BOOT",
        risk_class="medium",
        priority="P1",
        acceptance=["fixture acceptance"],
        workbook=None,
    )
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def _plan_ctx(tmp_path, corr):
    from swarm.script_base import Ctx

    return Ctx("A01", "orch_plan", "ignored-caller-task", corr, False, tmp_path)


def _run_cost_plan(orch_plan, tmp_path, monkeypatch, corr):
    monkeypatch.setattr(orch_plan.substrate_tee, "lookup_graph_id", lambda correlation_id, root=None: None)
    return orch_plan.run(_plan_args(), _plan_ctx(tmp_path, corr))


def test_drift_flag_lands_in_plan_record(orch_plan, tmp_path, monkeypatch):
    store = TaskStore(root=tmp_path)  # the same file run() opens via ctx.root
    for i in range(6):
        _seed_done(store, f"H-{i}", "code.backend", 100.0, corr="c-old")
    drift = {"flagged": True, "archetype": "code", "band": 0.25}
    fake = _make_fake(drift=drift)
    _install_fake(monkeypatch, fake)
    result = _run_cost_plan(orch_plan, tmp_path, monkeypatch, "corr-cost-drift")
    cost = result["cost"]
    assert cost["status"] == "drift-flagged"
    assert cost["drift"]["flagged"] is True  # X1 cross-check may add cause_hint; never asserted here
    assert cost["drift"]["archetype"] == "code"
    assert cost["policy"] == {"critical_p95": True, "band": 0.25, "min_samples": 5}
    assert cost["predicted_makespan_s"] > 0
    assert "drift flagged" in result["summary"]
    plan = json.loads(Path(result["plan_file"]).read_text(encoding="utf-8"))
    assert plan["cost"] == cost
    assert fake.calls and fake.calls[0]["band"] == 0.25
    assert set(fake.calls[0]["history"]) >= {"code"}


def test_cost_record_absent_without_model(orch_plan, tmp_path, monkeypatch):
    _ensure_no_model(monkeypatch)
    result = _run_cost_plan(orch_plan, tmp_path, monkeypatch, "corr-cost-absent")
    cost = result["cost"]
    assert cost["status"] == "cost-absent"
    assert cost["drift"] is None
    assert cost["predicted_makespan_s"] > 0
    assert "no drift" in result["summary"]
    plan = json.loads(Path(result["plan_file"]).read_text(encoding="utf-8"))
    assert plan["cost"] == cost


def test_predicted_makespan_sums_wave_maxima(orch_plan):
    tasks = [
        {"dag_depth": 0, "notes": {"cost_estimate": {"seconds": 100, "source": "recorded"}}},
        {"dag_depth": 0, "notes": {"cost_estimate": {"seconds": 400, "source": "recorded"}}},
        {"dag_depth": 1, "notes": {}},
    ]
    assert orch_plan._cost_predicted_makespan(tasks) == 700  # 400 + one fabric default


# ------------------------------------------------- scorecard: actuals join
def test_wave_record_joins_to_actuals(swarm_run, tmp_path, monkeypatch):
    _ensure_no_model(monkeypatch)
    store = TaskStore(tmp_path / "tasks.db")
    _seed_done(store, "H-0", "code.backend", 120.0)
    _seed_done(store, "H-1", "design.blueprint", 45.0)
    for tid, duration in (("H-0", 120.0), ("H-1", 45.0)):
        row = store.get(tid)
        assert row["updated_at"] - row["created_at"] == pytest.approx(duration)
        stamps = [h["ts"] for h in store.history(tid)]
        assert len(stamps) >= 2  # handover-grade audit trail, not a bare state flip
        assert max(stamps) - min(stamps) == pytest.approx(duration)
    emits = []
    monkeypatch.setattr("swarm.runlog.emit", lambda event_type, payload, **kw: emits.append((event_type, payload)) or {})
    batch, _ = swarm_run.select_batch(store, _wave_batch(store), 2, None)
    predicted = [p for t, p in emits if t == "wave.predicted"]
    assert [t["task_id"] for t, _ in batch] == predicted[0]["task_ids"]
    assert predicted[0]["correlation_id"] == "c-wave"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
