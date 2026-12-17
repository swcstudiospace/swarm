"""PR-5: the Workpool runtime — bounded concurrency, backpressure,
cancellation, isolation, and the Task Store FSM wiring.

The runtime executes a Workpool's lanes through the runner's WorkerPool
(scripts/swarm_run.py) under design section B's frozen limits: global cap
(SWARM_MAX_PARALLEL else 4, ceiling 32), per-agent caps from agents.json,
AIMD-governed admission, a bounded queue that refuses with a recorded
reason past the bound, the cooperative-flag -> SIGTERM -> SIGKILL
cancellation ladder, and one-worktree-per-lane isolation.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from swarm.errors import ErrorCode, SwarmError  # noqa: E402
from swarm.taskstore import TaskStore  # noqa: E402
from swarm.workpool import PoolState, waves_from_dependencies  # noqa: E402
from swarm.workpool_runtime import (  # noqa: E402
    LaneTask,
    WorkpoolRuntime,
    form_workpool,
)


def _runner_pool_factory():
    spec = importlib.util.spec_from_file_location("swarm_run_pr5", ROOT / "scripts" / "swarm_run.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["swarm_run_pr5"] = mod
    spec.loader.exec_module(mod)
    return lambda max_workers, name: mod.WorkerPool(max_workers, name)


@pytest.fixture(scope="module")
def pool_factory():
    return _runner_pool_factory()


def _runtime(pool_factory, **kw) -> WorkpoolRuntime:
    kw.setdefault("pool_factory", pool_factory)
    return WorkpoolRuntime(**kw)


# ---- decomposition ---------------------------------------------------------

def test_waves_from_dependencies_layers_and_preserves_order():
    waves = waves_from_dependencies(
        ["a", "b", "c", "d"], {"a": (), "b": ("a",), "c": ("a",), "d": ("b", "c")})
    assert waves == (("a",), ("b", "c"), ("d",))


def test_waves_from_dependencies_rejects_unknown_and_cycles():
    with pytest.raises(SwarmError) as exc:
        waves_from_dependencies(["a"], {"a": ("ghost",)})
    assert exc.value.code is ErrorCode.E_INPUT
    with pytest.raises(SwarmError) as exc:
        waves_from_dependencies(["a", "b"], {"a": ("b",), "b": ("a",)})
    assert exc.value.code is ErrorCode.E_CONTRACT


# ---- bounded concurrency -----------------------------------------------------

def test_concurrency_limit_never_exceeded_under_load(pool_factory):
    lock = threading.Lock()
    in_flight = 0
    peak = 0

    def make(i):
        def fn(ctx):
            nonlocal in_flight, peak
            with lock:
                in_flight += 1
                peak = max(peak, in_flight)
            time.sleep(0.05)
            with lock:
                in_flight -= 1
            return i
        return fn

    rt = _runtime(pool_factory, capacity=3)
    result = rt.run([LaneTask(task_id=f"t{i}", fn=make(i)) for i in range(12)])
    rt.shutdown()
    assert result.ok and result.completed == 12
    assert peak <= 3, f"limit exceeded: peak {peak}"
    assert result.max_in_flight_observed <= 3
    assert peak == 3  # the workload really did saturate the cap


def test_capacity_resolves_through_lifecycle_limits(pool_factory, monkeypatch):
    monkeypatch.setenv("SWARM_MAX_PARALLEL", "2")
    rt = _runtime(pool_factory)
    assert rt.capacity == 2
    rt2 = _runtime(pool_factory, capacity=10_000)
    assert rt2.capacity == 32  # hard ceiling


# ---- backpressure ---------------------------------------------------------------

def test_backpressure_refuses_past_bound_with_recorded_reason(pool_factory):
    gate = threading.Event()

    def blocker(ctx):
        gate.wait(10)
        return "done"

    rt = _runtime(pool_factory, capacity=1, queue_bound=1)
    rt.start()
    assert rt.submit(LaneTask(task_id="run-1", fn=blocker)) is True   # takes the slot
    assert rt.submit(LaneTask(task_id="queue-1", fn=blocker)) is True  # fills the queue bound
    assert rt.submit(LaneTask(task_id="refused-1", fn=blocker)) is False
    result = rt.result()
    assert result.refused == 1
    refusal = result.refusals[0]
    assert refusal.task_id == "refused-1" and "E-CAPACITY" in refusal.reason
    assert result.outcomes["refused-1"].status == "refused"
    assert result.outcomes["refused-1"].refusal_reason == refusal.reason
    gate.set()
    joined = rt.join(timeout=10)
    rt.shutdown()
    assert joined.outcomes["run-1"].status == "completed"
    assert joined.outcomes["queue-1"].status == "completed"


def test_workerpool_queue_bound_refuses_typed():
    spec = importlib.util.spec_from_file_location("swarm_run_pr5_bound", ROOT / "scripts" / "swarm_run.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["swarm_run_pr5_bound"] = mod
    spec.loader.exec_module(mod)
    pool = mod.WorkerPool(1, "bound-test", queue_bound=1)
    gate = threading.Event()
    try:
        pool.submit(gate.wait, 10)   # picked up by the one worker
        deadline = time.monotonic() + 10
        while pool.queued_count() != 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert pool.queued_count() == 0
        pool.submit(gate.wait, 10)   # the one queued call the bound allows
        assert pool.queued_count() == 1
        with pytest.raises(SwarmError) as exc:
            pool.submit(gate.wait, 10)
        assert exc.value.code is ErrorCode.E_CAPACITY
    finally:
        gate.set()
        pool.shutdown()


# ---- cancellation -----------------------------------------------------------------

def test_cancellation_cooperative_flag_stops_lane_not_neighbours(pool_factory):
    def cooperative(ctx):
        while not ctx.cancelled():
            time.sleep(0.01)
        return "stopped"

    def neighbour(ctx):
        time.sleep(0.2)
        return "fine"

    rt = _runtime(pool_factory, capacity=2, cancel_grace_s=0.2, kill_grace_s=0.2)
    rt.start()
    rt.submit(LaneTask(task_id="victim", fn=cooperative))
    rt.submit(LaneTask(task_id="neighbour", fn=neighbour))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not rt._running:
        time.sleep(0.01)
    assert rt.cancel("victim", "operator stop") is True
    result = rt.join(timeout=10)
    rt.shutdown()
    assert result.outcomes["victim"].status == "cancelled"
    assert result.outcomes["victim"].cancel_steps == ("flag",)
    assert result.outcomes["neighbour"].status == "completed"
    assert result.outcomes["neighbour"].result == "fine"


def test_cancellation_escalates_to_process_group_kill(pool_factory):
    holder: dict = {}

    def spawner(ctx):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                start_new_session=True)
        holder["proc"] = proc
        ctx.attach_process(proc)
        proc.wait()  # ignores the cooperative flag; only the group kill ends this lane
        return "survived"

    rt = _runtime(pool_factory, capacity=1, cancel_grace_s=0.2, kill_grace_s=0.2)
    rt.start()
    rt.submit(LaneTask(task_id="stubborn", fn=spawner))
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and "proc" not in holder:
        time.sleep(0.01)
    assert rt.cancel("stubborn", "kill it") is True
    result = rt.join(timeout=15)
    rt.shutdown()
    outcome = result.outcomes["stubborn"]
    assert outcome.status == "cancelled"
    assert outcome.cancel_steps[0] == "flag" and "sigterm" in outcome.cancel_steps
    assert holder["proc"].poll() is not None  # the process group is gone


def test_cancel_queued_lane_never_runs(pool_factory):
    gate = threading.Event()
    ran: list[str] = []

    def blocker(ctx):
        gate.wait(10)
        return 1

    def queued(ctx):
        ran.append("queued")
        return 2

    rt = _runtime(pool_factory, capacity=1)
    rt.start()
    rt.submit(LaneTask(task_id="first", fn=blocker))
    rt.submit(LaneTask(task_id="second", fn=queued))
    assert rt.cancel("second", "no longer wanted") is True
    gate.set()
    result = rt.join(timeout=10)
    rt.shutdown()
    assert result.outcomes["second"].status == "cancelled"
    assert ran == []


# ---- isolation -----------------------------------------------------------------------

def test_one_lanes_failure_does_not_corrupt_anothers_state(pool_factory):
    def boom(ctx):
        raise ValueError("lane-local boom")

    def fine(ctx):
        return {"clean": True}

    rt = _runtime(pool_factory, capacity=2)
    result = rt.run([
        LaneTask(task_id="bad", fn=boom),
        LaneTask(task_id="good", fn=fine),
        LaneTask(task_id="child", fn=fine, depends_on=("bad",)),
    ])
    rt.shutdown()
    assert result.outcomes["bad"].status == "failed"
    assert "lane-local boom" in (result.outcomes["bad"].error or "")
    assert result.outcomes["good"].status == "completed"
    assert result.outcomes["good"].result == {"clean": True}
    assert result.outcomes["child"].status == "skipped"
    assert "bad" in (result.outcomes["child"].error or "")


def test_same_worktree_lanes_never_overlap(pool_factory):
    lock = threading.Lock()
    active = 0
    overlap = False

    def make(i):
        def fn(ctx):
            nonlocal active, overlap
            with lock:
                active += 1
                if active > 1:
                    overlap = True
            time.sleep(0.05)
            with lock:
                active -= 1
            return i
        return fn

    rt = _runtime(pool_factory, capacity=4)
    result = rt.run([LaneTask(task_id=f"w{i}", fn=make(i), worktree="wt-shared") for i in range(4)])
    rt.shutdown()
    assert result.ok
    assert overlap is False


def test_per_agent_cap_is_enforced(pool_factory):
    lock = threading.Lock()
    in_flight = 0
    peak = 0

    def make(i):
        def fn(ctx):
            nonlocal in_flight, peak
            with lock:
                in_flight += 1
                peak = max(peak, in_flight)
            time.sleep(0.05)
            with lock:
                in_flight -= 1
            return i
        return fn

    rt = _runtime(pool_factory, capacity=4, agent_caps={"A01": 1})
    result = rt.run([LaneTask(task_id=f"a{i}", fn=make(i), agent_id="A01") for i in range(4)])
    rt.shutdown()
    assert result.ok and peak == 1


# ---- Task Store FSM wiring --------------------------------------------------------------

def test_runtime_drives_pool_fsm_and_audits_refusals(pool_factory, tmp_path):
    store = TaskStore(tmp_path / "tasks.db")

    def slow_ok(ctx):
        time.sleep(0.3)  # hold both slots so the third lane's refusal is deterministic
        return "ok"

    lanes = [LaneTask(task_id=f"s{i}", fn=slow_ok) for i in range(3)]
    pool = form_workpool(store, "pool-1", "corr-1", lanes, capacity=2)
    assert pool.state is PoolState.FORMED and pool.waves == (("s0", "s1", "s2"),)

    rt = _runtime(pool_factory, capacity=2, queue_bound=0, store=store, pool=pool)
    result = rt.run(lanes)
    rt.shutdown()
    assert result.completed == 2 and result.refused == 1  # queue_bound=0: the third lane is refused at saturation
    final = store.get_workpool("pool-1")
    assert final is not None and final.state is PoolState.FAILED  # a refused lane fails the join, recorded
    notes = store.workpool_notes("pool-1")
    assert any("refused s2" in n["note"] and "E-CAPACITY" in n["note"] for n in notes)


def test_runtime_completes_pool_fsm_when_all_lanes_complete(pool_factory, tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    lanes = [LaneTask(task_id=f"s{i}", fn=lambda ctx: i) for i in range(3)]
    pool = form_workpool(store, "pool-2", "corr-2", lanes, capacity=2)
    rt = _runtime(pool_factory, store=store, pool=pool)
    result = rt.run(lanes)
    rt.shutdown()
    assert result.ok
    final = store.get_workpool("pool-2")
    assert final is not None and final.state is PoolState.COMPLETED


def test_join_finalises_pool_fsm_without_run(pool_factory, tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    lanes = [LaneTask(task_id="j1", fn=lambda ctx: 1), LaneTask(task_id="j2", fn=lambda ctx: 2)]
    pool = form_workpool(store, "pool-join", "corr-j", lanes, capacity=2)
    rt = _runtime(pool_factory, store=store, pool=pool)
    rt.start()
    for lane in lanes:
        assert rt.submit(lane) is True
    result = rt.join(timeout=10)
    rt.shutdown()
    assert result.ok
    final = store.get_workpool("pool-join")
    assert final is not None and final.state is PoolState.COMPLETED
