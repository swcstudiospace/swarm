"""L15 (SwarmRun) quality fixes in scripts/swarm_run.py: P3-04, P3-15, P3-17, P3-18, T-06-10, T-06-19.

The runner is loaded from its file and driven in-process with its child processes replaced by fakes; nothing is spawned.
"""
import importlib.util
import io
import logging
import signal
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location("swarm_run_quality_L15", ROOT / "scripts" / "swarm_run.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FailingAfterFirstRead:
    """A pipe that delivers one chunk and then fails mid-read."""

    def __init__(self):
        self.reads = 0

    def read(self, size):
        self.reads += 1
        if self.reads == 1:
            return b"partial output"
        raise OSError("pipe read failed")


class _FakeProc:
    pid = 4242
    returncode = 0
    stdin = None

    def __init__(self, stdout):
        self.stdout = stdout
        self.stderr = io.BytesIO(b"")

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


# P3-04: a group that survives the SIGKILL fallback is reported, not left silent.
def test_end_group_logs_a_group_that_survives_sigkill(monkeypatch, caplog):
    mod = _load()
    sent = []
    monkeypatch.setattr(mod, "kill_group", lambda pgid, sig: sent.append(sig))
    monkeypatch.setattr(mod, "_group_alive", lambda pgid: True)
    with caplog.at_level(logging.ERROR, logger="swarm.run"):
        mod._end_group(4242, deadline=0.0)
    assert signal.SIGKILL in sent
    assert any("still alive after SIGKILL" in r.getMessage() for r in caplog.records if r.name == "swarm.run")


# P3-17: the engine notice goes through the logger as a warning, with the same text.
def test_pure_python_notice_is_a_logged_warning(monkeypatch, caplog):
    mod = _load()
    monkeypatch.setenv("SWARM_PURE_PYTHON", "1")
    monkeypatch.setenv("GSD_ENGINE", "rust")
    with caplog.at_level(logging.WARNING, logger="swarm.run"):
        assert mod.scheduler_engine() == "python"
    warnings = [r.getMessage() for r in caplog.records if r.name == "swarm.run" and r.levelno == logging.WARNING]
    assert warnings == ["SWARM_PURE_PYTHON=1 forces the python scheduler; GSD_ENGINE=rust is not used"]


# P3-18: a drain that fails mid-read keeps what arrived and records that the output is partial.
def test_drain_records_a_read_fault():
    mod = _load()
    parts, faults = [], []
    mod._drain(_FailingAfterFirstRead(), parts, None, read_faults=faults)
    assert "".join(parts) == "partial output"
    assert faults == ["pipe read failed"]


# P3-18 + T-06-10: the live session meta names the runtime and argv, and carries the truncation marker.
@pytest.mark.parametrize("fault", [False, True])
def test_live_session_meta_names_runtime_argv_and_truncation(monkeypatch, tmp_path, fault):
    mod = _load()
    argv = ["fake-agent", "--flag"]
    stdout = _FailingAfterFirstRead() if fault else io.BytesIO(b"")

    class _Group:
        def __init__(self, *args, **kwargs):
            self.proc = _FakeProc(stdout)
            self.stopped = []

        def kill(self, grace=None):
            pass

        def stop(self, reason, grace=None):
            pass

        def close(self):
            pass

    monkeypatch.setattr(mod, "ChildGroup", _Group)
    monkeypatch.setattr(mod, "headless_command", lambda *a, **k: (argv, {}, tmp_path))
    args = SimpleNamespace(runtime="claude", task_timeout=30)
    _text, meta = mod.run_agent_headless({"slug": "a05-backend", "id": "A05"}, "prompt", tmp_path, args)
    assert meta["runtime"] == "claude"
    assert meta["argv"] == argv
    assert meta.get("truncated", False) is fault


# T-06-10: a same-attempt redispatch never overwrites the earlier attempt's evidence.
def test_same_attempt_evidence_is_never_overwritten(tmp_path):
    mod = _load()
    first = mod.write_evidence(tmp_path, "T-1", 2, "first attempt output")
    second = mod.write_evidence(tmp_path, "T-1", 2, "redispatch output")
    assert first != second
    assert first.read_text(encoding="utf-8") == "first attempt output"
    assert second.read_text(encoding="utf-8") == "redispatch output"


# P3-15: the store opened for the failure record is closed even when recording the failure raises.
def test_internal_failure_closes_the_store_when_recording_fails(monkeypatch, tmp_path):
    mod = _load()
    opened = []

    class _Store:
        def __init__(self, path):
            self.closed = False
            opened.append(self)

        def transaction(self):
            raise RuntimeError("store is down")

        def close(self):
            self.closed = True

    monkeypatch.setattr(mod, "TaskStore", _Store)
    sched = mod.Scheduler.__new__(mod.Scheduler)
    sched.store_path = tmp_path / "tasks.db"
    sched._internal = {}
    sched.leases = None
    sched.ctx = SimpleNamespace(emit=lambda *a, **k: None)
    done = sched._internal_failure({"task_id": "T-1"}, {"id": "A05"}, RuntimeError("boom"))
    assert len(opened) == 1 and opened[0].closed is True
    assert done.outcome == mod.S.FAILED.value
    assert "E-INTERNAL" in done.error


# T-06-19: the gate script's env does not inherit the runner's task and correlation ids; its explicit flags name its own task.
def test_gate_script_env_does_not_inherit_the_parent_task_ids(monkeypatch, tmp_path):
    mod = _load()
    monkeypatch.setenv("SWARM_TASK_ID", "T-parent")
    monkeypatch.setenv("SWARM_CORRELATION_ID", "corr-parent")
    seen = {}

    class _Captured(Exception):
        pass

    def _spawn(cmd, *, cwd, env, stdin):
        seen["cmd"], seen["env"] = cmd, env
        raise _Captured()

    monkeypatch.setattr(mod, "ChildGroup", _spawn)
    task = {"task_id": "T-gate", "correlation_id": "corr-1", "notes_json": {"gate": "review"}}
    with pytest.raises(_Captured):
        mod.run_gate_script(task, tmp_path, tmp_path, dry_run=False)
    assert "SWARM_TASK_ID" not in seen["env"]
    assert "SWARM_CORRELATION_ID" not in seen["env"]
    cmd = seen["cmd"]
    assert cmd[cmd.index("--task-id") + 1] == "T-gate"
    assert cmd[cmd.index("--correlation-id") + 1] == "corr-1"
