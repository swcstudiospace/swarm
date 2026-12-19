"""Tool-use gate: an IN_REVIEW result needs recorded registry tool calls by the agent (swarm.tool_usage)."""
from __future__ import annotations

from typing import Any

import pytest

from swarm import runlog, tool_usage

AGENT = "A05"
TOOL = "be_route_norm"  # registered, permitted_callers includes A05 and A06
OTHER = "fe_a11y_probe_does_not_exist"


def _ev(ts: str, *, tool: str = TOOL, caller: str = AGENT, state: str = "SUCCESS", task_id=None, corr: str = "c",
        msg_id="m-ev") -> dict:
    return {"type": "swarm.tool.call", "ts": ts, "correlation_id": corr, "task_id": task_id, "msg_id": msg_id,
            "payload": {"tool": tool, "caller": caller, "state": state}}


POLICY = {"default_min_calls": 1, "exempt_agents": ["A01"], "per_capability_min_calls": {"code.backend": 2}}
T0 = "2026-12-16T10:00:00Z"
SINCE = 1_797_415_200.0  # 2026-12-16T10:00:00Z


def _count(events, **kw) -> int:
    base = dict(agent_id=AGENT, correlation_id="c", task_id="T-1", permitted=[TOOL], since=SINCE)
    base.update(kw)
    return len(tool_usage.qualifying_calls(events, **base))


def test_since_constant_matches_timestamp():
    assert tool_usage._epoch(T0) == SINCE


def test_only_successful_permitted_calls_by_the_agent_in_this_plan_and_task_count():
    events = [
        _ev(T0),  # counts
        _ev(T0, state="PARTIAL_SUCCESS"),  # counts
        _ev(T0, state="INVALID_INPUT"),  # failed call
        _ev(T0, caller="A06"),  # someone else
        _ev(T0, tool=OTHER),  # not permitted
        _ev(T0, corr="other-plan"),
        _ev(T0, task_id="T-2"),  # another task
        _ev(T0, task_id="T-1"),  # counts (explicit task id)
    ]
    assert _count(events) == 3


def test_calls_before_the_latest_claim_do_not_count_after_rework():
    events = [_ev("2026-12-16T09:59:59Z"), _ev("2026-12-16T10:00:01Z")]
    assert _count(events) == 1
    assert _count(events, since=SINCE + 5) == 0


def test_calls_without_msg_id_do_not_count_and_an_identified_call_is_spent_once():
    """A row with missing/None/empty msg_id cannot be recorded in `spent`, so it must never qualify:
    otherwise it would satisfy every task of the plan in turn. An identified call is spent on one task only."""
    anon = _ev(T0, msg_id=None)
    missing = {k: v for k, v in anon.items() if k != "msg_id"}
    assert _count([anon]) == 0
    assert _count([missing]) == 0
    assert _count([_ev(T0, msg_id="")]) == 0
    identified = _ev(T0, msg_id="m-spent")
    spent: list[str] = []
    kw = dict(agent_id=AGENT, task_id="T-1", correlation_id="c", since=SINCE, events=[identified], permitted=[TOOL],
              policy=POLICY)
    assert tool_usage.evaluate(capability="docs.bundle", spent=spent, **kw) == []
    assert spent == ["m-spent"]
    assert _count([identified], exclude=frozenset(spent)) == 0


def test_per_capability_minimum_and_exempt_agents():
    ev = [_ev(T0)]
    kw = dict(agent_id=AGENT, task_id="T-1", correlation_id="c", since=SINCE, events=ev, permitted=[TOOL], policy=POLICY)
    assert tool_usage.evaluate(capability="docs.bundle", **kw) == []
    short = tool_usage.evaluate(capability="code.backend", **kw)
    assert [f["kind"] for f in short] == ["tool-not-used"] and short[0]["severity"] == "major"
    assert tool_usage.evaluate(capability="code.backend", **{**kw, "agent_id": "A01", "events": []}) == []
    none = tool_usage.evaluate(capability="docs.bundle", **{**kw, "events": []})
    assert none and TOOL in none[0]["summary"]


def test_gate_mode_parsing():
    assert tool_usage.gate_mode({}) == "off"
    assert tool_usage.gate_mode({"SWARM_TOOL_USAGE_GATE": "ON"}) == "on"
    assert tool_usage.gate_mode({"SWARM_TOOL_USAGE_GATE": "1"}) == "on"
    assert tool_usage.gate_mode({"SWARM_TOOL_USAGE_GATE": "warn"}) == "warn"
    with pytest.raises(ValueError):
        tool_usage.gate_mode({"SWARM_TOOL_USAGE_GATE": "onn"})


def test_permitted_tools_come_from_the_registry():
    from swarm.tool_registry import load_document

    tools = tool_usage.permitted_tools(load_document(), AGENT)
    assert TOOL in tools and OTHER not in tools


def test_required_tools_note_names_tools_and_is_empty_for_exempt():
    note = tool_usage.required_tools_note(AGENT, "docs.bundle", [TOOL], POLICY)
    assert TOOL in note and "swarm_tool_call" in note
    assert tool_usage.required_tools_note("A01", "docs.bundle", [TOOL], POLICY) == ""


def test_agent_with_no_permitted_tools_is_exempt():
    """F-2: an agent owed calls but permitted no tools can never qualify; evaluate exempts it and the note stays empty."""
    ev = [_ev(T0)]
    kw = dict(agent_id=AGENT, task_id="T-1", correlation_id="c", since=SINCE, events=[], permitted=[], policy=POLICY)
    assert tool_usage.evaluate(capability="docs.bundle", **kw) == []
    assert tool_usage.evaluate(capability="code.backend", **kw) == []
    # even with calls they made before being de-permitted, no finding is possible
    assert tool_usage.evaluate(capability="docs.bundle", **{**kw, "events": ev}) == []
    assert tool_usage.required_tools_note(AGENT, "docs.bundle", [], POLICY) == ""


def test_required_tools_note_consequence_matches_mode():
    """F-3: the note must not promise a block when the gate is warn."""
    on_note = tool_usage.required_tools_note(AGENT, "docs.bundle", [TOOL], POLICY, mode="on")
    warn_note = tool_usage.required_tools_note(AGENT, "docs.bundle", [TOOL], POLICY, mode="warn")
    assert "sent back for rework" in on_note
    assert "sent back for rework" not in warn_note
    assert "does not block IN_REVIEW" in warn_note
    assert TOOL in warn_note


# ---- integration through apply_result ---------------------------------------------------------------------------------

class Rig:
    def __init__(self) -> None:
        from swarm import results
        from swarm.taskstore import TaskStore

        self.results, self.ts = results, TaskStore()
        self.events: list[tuple[str, dict[str, Any]]] = []

    def emit(self, etype: str, payload: dict[str, Any], **_: object) -> None:
        self.events.append((etype, payload))

    def task(self, tid: str = "T-1") -> str:
        self.ts.create(task_id=tid, correlation_id="c", capability="docs.bundle", notes={"gates": []})
        for s in ("VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS"):
            self.ts.transition(tid, s)
        return tid

    def call(self, **kw) -> None:
        runlog.emit("swarm.tool.call", {"tool": kw.get("tool", TOOL), "caller": AGENT, "state": "SUCCESS", "duration_ms": 1.0},
                    source="registry", correlation_id="c", state_dir=self.ts.path.parent, tee=False)

    def review(self, tid: str) -> str:
        res = {"task_id": tid, "state": "IN_REVIEW", "outputs": [{"kind": "docs.bundle", "uri": "x", "version": "1", "digest": ""}]}
        return self.results.apply_result(self.ts, self.ts.get(tid), agent_id=AGENT, result=res, meta={},
                                         emit=self.emit, mode="ingest")


@pytest.fixture()
def rig(swarm_dir):
    return Rig()


def test_off_changes_nothing(rig, monkeypatch):
    monkeypatch.delenv("SWARM_TOOL_USAGE_GATE", raising=False)
    assert rig.review(rig.task()) == "IN_REVIEW"


def test_on_without_a_call_requests_changes(rig, monkeypatch):
    monkeypatch.setenv("SWARM_TOOL_USAGE_GATE", "on")
    tid = rig.task()
    assert rig.review(tid) == "CHANGES_REQUESTED"
    kinds = [f["kind"] for e in rig.ts.get(tid)["notes_json"]["feedback"] for f in e["findings"]]
    assert "tool-not-used" in kinds


def test_one_call_cannot_satisfy_two_tasks_of_the_same_plan(rig, monkeypatch):
    monkeypatch.setenv("SWARM_TOOL_USAGE_GATE", "on")
    first, second = rig.task("T-1"), rig.task("T-2")
    rig.call()
    assert rig.review(first) == "IN_REVIEW"
    assert rig.review(second) == "CHANGES_REQUESTED"
    rig.ts.transition(second, "IN_PROGRESS")
    rig.call()
    assert rig.review(second) == "IN_REVIEW"


def test_on_with_a_valid_call_passes(rig, monkeypatch):
    monkeypatch.setenv("SWARM_TOOL_USAGE_GATE", "on")
    tid = rig.task()
    rig.call()
    assert rig.review(tid) == "IN_REVIEW"


def test_warn_reports_but_does_not_block(rig, monkeypatch):
    monkeypatch.setenv("SWARM_TOOL_USAGE_GATE", "warn")
    assert rig.review(rig.task()) == "IN_REVIEW"
    assert [t for t, _ in rig.events if t == "tool.usage.warn"] == ["tool.usage.warn"]
