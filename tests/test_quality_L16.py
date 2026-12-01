"""L16 quality fixes: orch_plan and orch_assign log the failures they absorb, with the class name only; the Cursor and
Grok Bot installers refuse a destination that became a symlink after the symlink check (the read is O_NOFOLLOW)."""
import importlib
import importlib.util
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import ROOT

SCRIPTS = ROOT / "scripts"


def _load(name: str, path: Path):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _mod(name: str):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module(name)


def _swap_in_symlink_after_check(monkeypatch, path: Path) -> None:
    """Make ``path.is_symlink()`` report False, as if a symlink replaced the file after the check."""
    real = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: False if self == path else real(self))


def test_bind_graph_failure_is_logged(tmp_path, monkeypatch, caplog):
    orch_plan = _load("orch_plan_under_test", SCRIPTS / "orch_plan.py")
    tee = orch_plan.substrate_tee
    monkeypatch.setattr(orch_plan.substrate_client, "enabled", lambda *a, **k: True)
    monkeypatch.setattr(tee, "resolve_graph_id", lambda *a, **k: "ut-abc-12345678")
    monkeypatch.setattr(tee, "bind_graph", lambda *a, **k: "ut-abc-12345678")
    monkeypatch.setattr(tee, "repo_slug", lambda root: "owner/repo")

    def unreachable(*_a, **_k):
        raise RuntimeError("substrate unreachable")

    monkeypatch.setattr(orch_plan.substrate_client, "mcp_call", unreachable)
    ctx = orch_plan.Ctx("A01", "orch_plan", None, "corr-1", False, tmp_path)
    args = SimpleNamespace(graph_id=None)
    with caplog.at_level(logging.WARNING, logger="swarm.orch_plan"):
        orch_plan._bind_graph(args, ctx, "corr-1", "brief", [{"task_id": "T-1"}])
    messages = [record.getMessage() for record in caplog.records]
    assert "orch_plan: substrate graph binding failed (RuntimeError)" in messages


def _assign_task() -> dict:
    return {"task_id": "T-884", "correlation_id": "corr-884", "state": "IN_PROGRESS", "attempt": 1,
            "agent_id": "A05", "capability": "code.backend"}


def test_prompt_failure_logs_class_name_only(tmp_path, monkeypatch, caplog):
    orch_assign = _load("orch_assign_under_test", SCRIPTS / "orch_assign.py")
    task = _assign_task()

    class FakeStore:
        def __init__(self, *, root):
            self.conn = SimpleNamespace(close=lambda: None)

        def get(self, task_id):
            return dict(task)

    def leaking_prompt(*_a, **_k):
        raise RuntimeError("/private/secret/path")

    for name in ("SWARM_CHILD", "SWARM_AGENT_SESSION", "SWARM_AGENT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(orch_assign, "ReadOnlyTaskStore", FakeStore)
    monkeypatch.setattr(orch_assign, "signing_config_error", lambda: None)
    monkeypatch.setattr(orch_assign, "real_key_configured", lambda: True)
    monkeypatch.setattr(orch_assign, "get_agent",
                        lambda slug: {"id": "A05", "slug": "a05-backend", "capabilities": ["code.backend"]})
    monkeypatch.setattr(orch_assign, "assignment_prompt", leaking_prompt)
    ctx = orch_assign.Ctx("A01", "orch_assign", "T-884", "corr-884", False, tmp_path)
    with caplog.at_level(logging.WARNING, logger="swarm.orch_assign"):
        with pytest.raises(orch_assign.SwarmError):
            orch_assign.run(SimpleNamespace(), ctx)
    messages = [record.getMessage() for record in caplog.records]
    assert "orch_assign: canonical specialist prompt unavailable (RuntimeError)" in messages
    assert not any("/private/secret/path" in message for message in messages)


def test_unexpected_failure_logs_class_name_only(tmp_path, capsys, caplog):
    orch_assign = _load("orch_assign_under_test", SCRIPTS / "orch_assign.py")

    def leaking(*_a, **_k):
        raise RuntimeError("/private/secret/path")

    script = orch_assign.AssignmentScript("A01", "orch_assign", leaking, description="test")
    argv = ["--root", str(tmp_path), "--task-id", "T-884", "--correlation-id", "corr-884", "--json"]
    with caplog.at_level(logging.WARNING, logger="swarm.orch_assign"):
        code = script.main(argv)
    captured = capsys.readouterr()
    messages = [record.getMessage() for record in caplog.records]
    assert code == script.EXIT_ERROR
    assert "orch_assign: specialist assignment failed (RuntimeError)" in messages
    assert not any("/private/secret/path" in text for text in [*messages, captured.out, captured.err])


def test_cursor_plan_install_refuses_symlink_swapped_after_check(tmp_path, monkeypatch):
    cursor = _mod("_install_cursor")
    target = tmp_path / "repo"
    (target / ".cursor" / "rules").mkdir(parents=True)
    victim = tmp_path / "victim.mdc"
    victim.write_text("victim\n", encoding="utf-8")
    dest = target / cursor.RULE_REL
    dest.symlink_to(victim)
    _swap_in_symlink_after_check(monkeypatch, dest)
    with pytest.raises(cursor.UnsafeDestination, match="symlink"):
        cursor.plan_install(target, {cursor.RULE_REL: "new\n"})
    assert victim.read_text(encoding="utf-8") == "victim\n"


def test_cursor_publish_refuses_symlink_swapped_after_check(tmp_path, monkeypatch):
    cursor = _mod("_install_cursor")
    target = tmp_path / "repo"
    (target / ".cursor" / "rules").mkdir(parents=True)
    victim = tmp_path / "victim.mdc"
    victim.write_text("victim\n", encoding="utf-8")
    dest = target / cursor.RULE_REL
    dest.symlink_to(victim)
    _swap_in_symlink_after_check(monkeypatch, dest)
    with pytest.raises(cursor.UnsafeDestination, match="symlink"):
        cursor._publish(dest, "new\n", [], target)
    assert victim.read_text(encoding="utf-8") == "victim\n"


def test_grokbot_plan_install_refuses_symlink_swapped_after_check(tmp_path, monkeypatch):
    grokbot = _mod("_install_grokbot")
    target = tmp_path / "repo"
    (target / "grokbot" / "swarm").mkdir(parents=True)
    victim = tmp_path / "victim.json"
    victim.write_text("victim\n", encoding="utf-8")
    dest = target / grokbot.SEAT_MAP_REL
    dest.symlink_to(victim)
    _swap_in_symlink_after_check(monkeypatch, dest)
    with pytest.raises(grokbot.UnsafeDestination, match="symlink"):
        grokbot.plan_install(target, {grokbot.SEAT_MAP_REL: "new\n"})
    assert victim.read_text(encoding="utf-8") == "victim\n"
