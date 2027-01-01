"""CDP-162-01: the runner sends the foreign wait to the run's statechart where it waits."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

from swarm.lifecycle import RunState
from swarm.taskstore import TaskStore
from swarm.telemetry import Telemetry

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def _runner():
    sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("swarm_run_foreign_wait", SCRIPTS / "swarm_run.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_given_a_foreign_dispatch_nobody_answers_when_the_bound_passes_then_the_run_waits_on_foreign(tmp_path):
    runner = _runner()
    store = TaskStore(tmp_path / ".swarm" / "tasks.db")
    store.create(task_id="work", correlation_id="run-1", capability="code.patch",
                 notes={"executor": {"kind": "external", "target": "worker"}})
    tel = Telemetry(root=tmp_path, correlation_id="run-1")
    tel.run_queued("work.a1", "A05", attempt=1, priority="P2", deps=[], queue_depth=0, task_id="work",
                   waiting_on_deps=False)
    handle = runner.RunHandle(tel, "work.a1", "work", "A05", "", 60.0)
    handle.started("foreign")
    args = SimpleNamespace(foreign_outbox=str(tmp_path / "foreign"), foreign_wait_s=0.05, foreign_poll_s=0.05)
    ctx = SimpleNamespace(correlation_id="run-1", emit=lambda *a, **k: None)
    watch = SimpleNamespace(check=lambda *a: None)
    with runner.run_scope(handle):
        runner._run_foreign_dispatch(store, store.get("work"), "brief", store.path.parent, args, ctx, watch)
    assert tel._run("work.a1").state is RunState.WAITING_FOREIGN
