"""The scripted-model harness (tests/loop_harness.py) against the real registry, run log, Task Store and runner.

Two jobs. (1) Prove the in-loop re-prompt works end to end through `_execute_one` with no model. (2) Be the gate for the
XML default: under `json` and under `xml` the agent must learn the same thing from every tool result, and the loop
must end the same way for the same script. Offline and deterministic; it says nothing about a live model's behaviour.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest
from conftest import ROOT
from loop_harness import Call, Say, ScriptedModel, read_result

from swarm import loop_guard
from swarm.taskstore import TaskState, TaskStore

TOOL = "be_route_norm"  # A05 may call it
OK = Call(TOOL, {"path": "/users/:id/"})
BAD = Call(TOOL, {})  # INVALID_INPUT: a failed call does not count toward the gate
DENIED = Call("req_gwt_check", {"text": "x"})  # not permitted to A05: UNAUTHORIZED
FORMATS = ("json", "xml")


def _runner() -> Any:
    spec = importlib.util.spec_from_file_location("swarm_run_loop_harness", ROOT / "scripts" / "swarm_run.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SWARM_DIR", str(tmp_path))
    monkeypatch.setenv("SWARM_CORRELATION_ID", "c1")
    monkeypatch.delenv("SWARM_TASK_ID", raising=False)
    monkeypatch.setenv("SWARM_TOOL_USAGE_GATE", "on")
    store = TaskStore(tmp_path / "tasks.db")
    store.create(task_id="T-one", correlation_id="c1", capability="code.backend", agent_id="A05", title="one")
    for state in (TaskState.VALIDATED, TaskState.PLANNED, TaskState.CLAIMED, TaskState.IN_PROGRESS):
        store.transition("T-one", state, reason="setup")
    return store


# ---- the XML default's gate: what the agent learns is the same in both formats ------------------------------------------

@pytest.mark.parametrize("call", [OK, BAD, DENIED], ids=["success", "invalid_input", "unauthorized"])
def test_the_agent_learns_the_same_from_a_result_in_either_format(world, call):
    from swarm.tool_registry import call_tool

    result = call_tool(call.name, "A05", call.payload)
    views = {fmt: read_result(fmt, call.name, "A05", result) for fmt in FORMATS}
    assert views["xml"] == views["json"], f"xml dropped or changed what the agent reads: {views}"


def _drive(world: TaskStore, script, fmt: str, *, mode: str = "on", max_reprompts: int = 2):
    from swarm.results import UsageProbe

    model = ScriptedModel(script, fmt=fmt)
    probe = UsageProbe(world, world.get("T-one"), "A05")
    out = loop_guard.drive(
        lambda p: loop_guard.Turn(*model.run_turn(p)), "BASE",
        cfg=loop_guard.LoopConfig(mode, probe.needed, max_reprompts), have=probe.have, tools=probe.tools,
    )
    return model, out


SCENARIOS = {
    "calls_first_turn": ([[OK]], loop_guard.Terminal.COMPLETED, 1),
    "text_then_call": ([[Say("done, no tools")], [OK]], loop_guard.Terminal.COMPLETED, 2),
    "failed_call_then_good_call": ([[BAD], [OK]], loop_guard.Terminal.COMPLETED, 2),
    "unauthorized_call_does_not_count": ([[DENIED], [DENIED], [DENIED]], loop_guard.Terminal.NO_TOOL_CALL_EXHAUSTED, 3),
    "never_calls": ([[Say("a")], [Say("b")], [Say("c")]], loop_guard.Terminal.NO_TOOL_CALL_EXHAUSTED, 3),
    "mixed_text_and_call_counts": ([[Say("working"), OK]], loop_guard.Terminal.COMPLETED, 1),
}


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_the_loop_ends_the_same_way_under_both_formats(world, name):
    script, terminal, turns = SCENARIOS[name]
    outcomes = {}
    for fmt in FORMATS:
        # the ledger is reset after each pass: the second format must not see the first format's calls
        model, out = _drive(world, script, fmt)
        outcomes[fmt] = (out.terminal, out.turns, out.reprompts, model.first_turn_calls)
        _reset_ledger(world)
    assert outcomes["xml"] == outcomes["json"]
    assert (outcomes["json"][0], outcomes["json"][1]) == (terminal, turns)


def _reset_ledger(world: TaskStore) -> None:
    """Forget the calls the previous pass wrote, so each format starts from the same claim."""
    for name in ("events.jsonl", "run.jsonl"):
        path = world.path.parent / name
        if path.exists():
            path.unlink()


def test_the_corrective_prompt_reaches_the_second_session(world):
    model, out = _drive(world, [[Say("no tools needed")], [OK]], "xml")
    assert out.terminal is loop_guard.Terminal.COMPLETED
    assert model.prompts[0] == "BASE" and "## Correction 1 of 2" in model.prompts[1]
    assert TOOL in model.prompts[1]  # the agent is told which tools it owns


# ---- through the real runner: _execute_one -------------------------------------------------------------------------------

def _result_text(tid: str, turn: int) -> str:
    result = {"task_id": tid, "state": "IN_REVIEW", "metrics": {}, "summary_md": f"ok (turn {turn})",
              "outputs": [{"kind": "code.backend", "uri": "file://x", "version": "1", "digest": ""}]}
    return "done\n```json\n" + json.dumps(result) + "\n```"


class Ctx:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def emit(self, kind: str, payload: dict[str, Any] | None = None, **_: object) -> None:
        self.events.append((kind, payload or {}))


def _execute(world: TaskStore, monkeypatch: pytest.MonkeyPatch, script, fmt: str = "xml"):
    mod = _runner()
    model = ScriptedModel(script, fmt=fmt)

    def headless(agent, prompt, repo, args, on_session=None):
        text, meta = model.run_turn(prompt)
        return _result_text("T-one", len(model.prompts)) if "session ends with the result" in text else text, meta

    monkeypatch.setattr(mod, "assignment_prompt", lambda *a, **k: "ASSIGNMENT")
    monkeypatch.setattr(mod, "run_agent_headless", headless)
    ctx = Ctx()
    outcome = mod._execute_one(world.path, world.get("T-one"), {"id": "A05", "slug": "a05-backend"},
                               type("A", (), {"task_timeout": 90, "dry_run": False})(), ctx, world.path.parent, None, None)
    assert outcome[:2] == ("T-one", "A05")  # (task id, agent id, state)
    return outcome[2], model, ctx, TaskStore(world.path).get("T-one")


FINISH = Say("session ends with the result")


def test_a_session_that_skipped_its_tools_is_sent_back_and_then_accepted(world, monkeypatch):
    outcome, model, ctx, task = _execute(world, monkeypatch, [[FINISH], [OK, FINISH]])
    assert outcome == "IN_REVIEW" and task["state"] == "IN_REVIEW"
    assert len(model.prompts) == 2 and "## Correction 1 of 2" in model.prompts[1]
    assert task["notes_json"]["meta"]["loop"] == {"terminal": "completed", "turns": 2, "reprompts": 1, "calls": 1, "needed": 1}
    kinds = [k for k, _ in ctx.events]
    assert "loop.reprompt" in kinds and "loop.terminal" in kinds


def test_a_session_that_never_calls_a_tool_fails_explicitly_after_the_budget(world, monkeypatch):
    monkeypatch.setenv("SWARM_LOOP_MAX_REPROMPTS", "1")
    outcome, model, ctx, task = _execute(world, monkeypatch, [[FINISH], [FINISH], [FINISH]])
    assert len(model.prompts) == 2  # the first session plus exactly one correction
    assert outcome == "CHANGES_REQUESTED"
    assert task["notes_json"]["meta"]["loop"]["terminal"] == "no_tool_call_exhausted"
    kinds = [f["kind"] for e in task["notes_json"]["feedback"] for f in e["findings"]]
    assert "tool-not-used" in kinds


def test_a_clean_first_session_is_one_turn_and_silent(world, monkeypatch):
    outcome, model, ctx, _task = _execute(world, monkeypatch, [[OK, FINISH]])
    assert outcome == "IN_REVIEW" and len(model.prompts) == 1
    assert [k for k, _ in ctx.events if k.startswith("loop.")] == []


@pytest.mark.parametrize("mode", ["off", "warn"])
def test_off_and_warn_run_one_session_and_never_re_prompt(world, monkeypatch, mode):
    monkeypatch.setenv("SWARM_TOOL_USAGE_GATE", mode)
    outcome, model, ctx, _task = _execute(world, monkeypatch, [[FINISH]])
    assert outcome == "IN_REVIEW" and len(model.prompts) == 1
    assert [k for k, _ in ctx.events if k == "loop.reprompt"] == []
