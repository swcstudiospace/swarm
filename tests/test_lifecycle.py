"""RunState x RunEvent matrix, wait_kind rules, terminal exits and the TaskState projection (DESIGN 4.1)."""
from __future__ import annotations

import itertools

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.lifecycle import (
    TERMINAL_STATES,
    RunEvent,
    RunState,
    allowed_events,
    can_transition,
    from_task_state,
    is_terminal,
    next_state,
)
from swarm.taskstore import TaskState

# The contract restated independently of swarm.lifecycle.TRANSITIONS. `waiting` rows carry the wait_kind they need.
EXPECTED = {
    # F-16: NO direct resolutions from legacy `waiting` (any kind):
    # refine via `await_*` into the kind state, then resolve there.
    ("waiting", "cancel", None): "cancelled",
    ("waiting", "deadline_exceeded", None): "timed_out",
    ("waiting", "finish_error", None): "failed",
    # Direct wait_kind-gated resolutions from legacy `waiting` (documented
    # contract; telemetry relies on it): matching kind only.
    ("waiting", "deps_satisfied", "dependency"): "queued",
    ("waiting", "input_received", "input"): "running",
    ("waiting", "realm_resolved", "realm"): "running",
    ("waiting", "foreign_resolved", "foreign"): "running",
    ("waiting", "bus_resolved", "bus"): "running",
    ("waiting", "plane_resolved", "plane"): "running",
    ("queued", "slot_acquired", None): "starting",
    ("queued", "cancel", None): "cancelled",
    ("queued", "deadline_exceeded", None): "timed_out",
    ("starting", "process_started", None): "running",
    ("starting", "finish_error", None): "failed",
    ("starting", "cancel", None): "cancelled",
    ("starting", "deadline_exceeded", None): "timed_out",
    ("running", "await_input", "input"): "waiting_input",
    ("running", "await_dependency", "dependency"): "waiting_dependency",
    ("running", "await_realm", "realm"): "waiting_realm",
    ("running", "await_foreign", "foreign"): "waiting_foreign",
    ("running", "await_bus", "bus"): "waiting_bus",
    ("running", "await_plane", "plane"): "waiting_plane",
    ("running", "begin_handoff", None): "handing_off",
    ("running", "finish_ok", None): "completed",
    ("running", "finish_error", None): "failed",
    ("running", "cancel", None): "cancelled",
    ("running", "deadline_exceeded", None): "timed_out",
    ("handing_off", "handoff_done", None): "completed",
    ("handing_off", "finish_error", None): "failed",
    ("handing_off", "cancel", None): "cancelled",
    ("handing_off", "deadline_exceeded", None): "timed_out",
    # U1 wait-kind states: entry from legacy `waiting` (gated by kind) and the
    # kind state's own exits (resolution gated by the state's kind, like
    # legacy `waiting`: None is illegal).
    ("waiting", "await_dependency", "dependency"): "waiting_dependency",
    ("waiting", "await_input", "input"): "waiting_input",
    ("waiting", "await_realm", "realm"): "waiting_realm",
    ("waiting", "await_foreign", "foreign"): "waiting_foreign",
    ("waiting", "await_bus", "bus"): "waiting_bus",
    ("waiting", "await_plane", "plane"): "waiting_plane",
    ("waiting_dependency", "deps_satisfied", "dependency"): "queued",
    ("waiting_dependency", "cancel", None): "cancelled",
    ("waiting_dependency", "deadline_exceeded", None): "timed_out",
    ("waiting_dependency", "finish_error", None): "failed",
    ("waiting_input", "input_received", "input"): "running",
    ("waiting_input", "cancel", None): "cancelled",
    ("waiting_input", "deadline_exceeded", None): "timed_out",
    ("waiting_input", "finish_error", None): "failed",
    ("waiting_realm", "realm_resolved", "realm"): "running",
    ("waiting_realm", "cancel", None): "cancelled",
    ("waiting_realm", "deadline_exceeded", None): "timed_out",
    ("waiting_realm", "finish_error", None): "failed",
    ("waiting_foreign", "foreign_resolved", "foreign"): "running",
    ("waiting_foreign", "cancel", None): "cancelled",
    ("waiting_foreign", "deadline_exceeded", None): "timed_out",
    ("waiting_foreign", "finish_error", None): "failed",
    ("waiting_bus", "bus_resolved", "bus"): "running",
    ("waiting_bus", "cancel", None): "cancelled",
    ("waiting_bus", "deadline_exceeded", None): "timed_out",
    ("waiting_bus", "finish_error", None): "failed",
    ("waiting_plane", "plane_resolved", "plane"): "running",
    ("waiting_plane", "cancel", None): "cancelled",
    ("waiting_plane", "deadline_exceeded", None): "timed_out",
    ("waiting_plane", "finish_error", None): "failed",
}
ALL_STATES = [s.value for s in RunState]
ALL_EVENTS = [e.value for e in RunEvent]


def _legal(state: str, event: str, wait_kind: str | None) -> str | None:
    """Expected target for (state, event, wait_kind) per the contract, or None when illegal."""
    for (s, e, need), target in EXPECTED.items():
        if (s, e) != (state, event):
            continue
        if need is None or need == wait_kind:
            return target
    return None


def test_enum_values_are_pinned():
    assert ALL_STATES == ["waiting", "waiting_dependency", "waiting_input", "waiting_realm", "waiting_foreign",
                          "waiting_bus", "waiting_plane", "queued", "starting", "running", "handing_off",
                          "completed", "failed", "cancelled", "timed_out"]
    assert ALL_EVENTS == ["deps_satisfied", "slot_acquired", "process_started", "await_input", "await_dependency",
                          "await_realm", "await_foreign", "await_bus", "await_plane", "input_received",
                          "realm_resolved", "foreign_resolved", "bus_resolved", "plane_resolved",
                          "begin_handoff", "handoff_done", "finish_ok", "finish_error", "cancel",
                          "deadline_exceeded"]


@pytest.mark.parametrize("wait_kind", [None, "dependency", "input", "realm"])
@pytest.mark.parametrize(("state", "event"), list(itertools.product(ALL_STATES, ALL_EVENTS)))
def test_full_matrix(state, event, wait_kind):
    target = _legal(state, event, wait_kind)
    assert can_transition(state, event, wait_kind=wait_kind) is (target is not None)
    if target is not None:
        assert next_state(state, event, wait_kind=wait_kind) is RunState(target)
        return
    with pytest.raises(SwarmError) as ei:
        next_state(state, event, wait_kind=wait_kind)
    err = ei.value
    assert err.code == ErrorCode.E_CONTRACT
    assert repr(state) in str(err) and repr(event) in str(err)
    allowed = [e.value for e in allowed_events(state, wait_kind=wait_kind)]
    for name in allowed:
        assert name in str(err)
    if not allowed:
        assert "terminal" in str(err)


def test_accepts_enum_and_string_forms():
    assert next_state(RunState.QUEUED, RunEvent.SLOT_ACQUIRED) is RunState.STARTING
    assert next_state("queued", "slot_acquired") is RunState.STARTING


@pytest.mark.parametrize(("state", "event"), [("bogus", "cancel"), ("running", "bogus"), (None, "cancel")])
def test_unknown_names_raise_contract_error(state, event):
    with pytest.raises(SwarmError) as ei:
        next_state(state, event)
    assert ei.value.code == ErrorCode.E_CONTRACT
    assert can_transition(state, event) is False


def test_unknown_wait_kind_is_rejected():
    with pytest.raises(SwarmError) as ei:
        next_state("waiting", "cancel", wait_kind="sleep")
    assert ei.value.code == ErrorCode.E_CONTRACT
    assert can_transition("waiting", "cancel", wait_kind="sleep") is False


class TestWaitKind:
    def test_deps_satisfied_requires_dependency(self):
        # Direct resolution from legacy `waiting` needs the matching kind.
        for kind in (None, "input"):
            with pytest.raises(SwarmError):
                next_state("waiting", "deps_satisfied", wait_kind=kind)
        assert next_state("waiting", "deps_satisfied", wait_kind="dependency") is RunState.QUEUED
        state = next_state("waiting", "await_dependency", wait_kind="dependency")
        assert next_state(state, "deps_satisfied", wait_kind="dependency") is RunState.QUEUED
        with pytest.raises(SwarmError):
            next_state(state, "deps_satisfied", wait_kind="input")

    def test_input_received_requires_input(self):
        # Direct resolution from legacy `waiting` needs the matching kind.
        for bad in (None, "dependency"):
            with pytest.raises(SwarmError):
                next_state("waiting", "input_received", wait_kind=bad)
        assert next_state("waiting", "input_received", wait_kind="input") is RunState.RUNNING
        state = next_state("waiting", "await_input", wait_kind="input")
        assert next_state(state, "input_received", wait_kind="input") is RunState.RUNNING
        with pytest.raises(SwarmError):
            next_state(state, "input_received", wait_kind="dependency")

    @pytest.mark.parametrize("wait_kind", [None, "dependency", "input", "realm"])
    @pytest.mark.parametrize("event", ["cancel", "deadline_exceeded", "finish_error"])
    def test_other_waiting_events_ignore_kind(self, event, wait_kind):
        assert can_transition("waiting", event, wait_kind=wait_kind)

    def test_wait_kind_never_widens_other_states(self):
        assert not can_transition("running", "deps_satisfied", wait_kind="dependency")
        assert not can_transition("queued", "input_received", wait_kind="input")

    def test_allowed_events_filter_by_kind(self):
        dep = {e.value for e in allowed_events("waiting", wait_kind="dependency")}
        inp = {e.value for e in allowed_events("waiting", wait_kind="input")}
        rel = {e.value for e in allowed_events("waiting", wait_kind="realm")}
        # SW-9: the foreign wait kinds resolve through their own events.
        frn = {e.value for e in allowed_events("waiting", wait_kind="foreign")}
        bus = {e.value for e in allowed_events("waiting", wait_kind="bus")}
        pln = {e.value for e in allowed_events("waiting", wait_kind="plane")}
        both = {e.value for e in allowed_events("waiting")}
        # Direct resolutions are listed only with their matching kind.
        assert "await_dependency" in dep and "deps_satisfied" in dep and "deps_satisfied" not in both
        assert "await_input" in inp and "input_received" in inp
        assert "await_realm" in rel and "deps_satisfied" not in rel and "realm_resolved" in rel
        assert "await_foreign" in frn and "realm_resolved" not in frn and "foreign_resolved" in frn
        assert "await_bus" in bus and "bus_resolved" in bus and "await_plane" in pln and "plane_resolved" in pln
        # F-58: with no kind, await_* entries are hidden (can_transition refuses them).
        assert both == {"cancel", "deadline_exceeded", "finish_error"}

    def test_await_input_roundtrip(self):
        # F-42: running --await_input--> requires the explicit matching kind.
        with pytest.raises(SwarmError):
            next_state("running", "await_input")
        s = next_state("running", "await_input", wait_kind="input")
        assert s is RunState.WAITING_INPUT
        assert next_state(s, "input_received", wait_kind="input") is RunState.RUNNING
        # Direct resolution from legacy waiting with the matching kind.
        assert next_state("waiting", "input_received", wait_kind="input") is RunState.RUNNING
        s = next_state("waiting", "await_input", wait_kind="input")
        assert s is RunState.WAITING_INPUT


class TestTerminal:
    @pytest.mark.parametrize("state", sorted(TERMINAL_STATES, key=lambda s: s.value))
    def test_no_exits(self, state):
        assert is_terminal(state)
        assert allowed_events(state) == []
        for event in RunEvent:
            for kind in (None, "dependency", "input"):
                assert not can_transition(state, event, wait_kind=kind)
                with pytest.raises(SwarmError):
                    next_state(state, event, wait_kind=kind)

    def test_terminal_set_is_exactly_the_four(self):
        assert {s.value for s in TERMINAL_STATES} == {"completed", "failed", "cancelled", "timed_out"}
        assert [s.value for s in RunState if not is_terminal(s)] == ["waiting", "waiting_dependency",
                                                                    "waiting_input", "waiting_realm",
                                                                    "waiting_foreign", "waiting_bus",
                                                                    "waiting_plane", "queued", "starting",
                                                                    "running", "handing_off"]

    def test_every_live_state_can_be_cancelled(self):
        for s in RunState:
            if not is_terminal(s):
                assert next_state(s, "cancel") is RunState.CANCELLED

    def test_every_live_state_can_time_out(self):
        for s in RunState:
            if not is_terminal(s):
                assert next_state(s, "deadline_exceeded") is RunState.TIMED_OUT

    def test_every_live_state_reaches_a_terminal_state(self):
        for start in RunState:
            seen, frontier = {start}, [start]
            while frontier:
                cur = frontier.pop()
                for ev in allowed_events(cur):
                    for kind in ("dependency", "input"):
                        if can_transition(cur, ev, wait_kind=kind):
                            nxt = next_state(cur, ev, wait_kind=kind)
                            if nxt not in seen:
                                seen.add(nxt)
                                frontier.append(nxt)
            assert seen & TERMINAL_STATES, start


class TestFromTaskState:
    EXPECTED_MAP = {
        "CREATED": "waiting",
        "VALIDATED": "waiting",
        "PLANNED": "queued",
        "CLAIMED": "starting",
        "IN_PROGRESS": "running",
        "IN_REVIEW": "completed",
        "CHANGES_REQUESTED": "waiting",
        "APPROVED": "completed",
        "DONE": "completed",
        "BLOCKED": "waiting",
        "FAILED": "failed",
        "RETRY": "queued",
        "ESCALATED": "failed",
        "CANCELLED": "cancelled",
    }

    def test_covers_every_task_state(self):
        assert {t.value for t in TaskState} == set(self.EXPECTED_MAP), "TaskState changed: update from_task_state + this map"

    @pytest.mark.parametrize("task_state", [t.value for t in TaskState])
    def test_mapping(self, task_state):
        if self.EXPECTED_MAP[task_state] == "waiting":
            # F-49: kind-less waiting projections derive the bound kind.
            _k = {"BLOCKED": "dependency", "CHANGES_REQUESTED": "input"}.get(task_state, "dependency")
            assert from_task_state(task_state) is RunState(f"waiting_{_k}")
            assert from_task_state(task_state, wait_kind=_k) is RunState(f"waiting_{_k}")
            return
        assert from_task_state(task_state) is RunState(self.EXPECTED_MAP[task_state])
        assert from_task_state(TaskState(task_state)) is RunState(self.EXPECTED_MAP[task_state])

    @pytest.mark.parametrize("task_state", ["PLANNED", "RETRY"])
    def test_unmet_deps_wait(self, task_state):
        assert from_task_state(task_state, deps_met=False) is RunState.WAITING_DEPENDENCY
        assert from_task_state(task_state, deps_met=False, wait_kind="dependency") is RunState.WAITING_DEPENDENCY

    @pytest.mark.parametrize("task_state", [t.value for t in TaskState if t.value not in ("PLANNED", "RETRY")])
    def test_deps_met_flag_only_affects_planned_and_retry(self, task_state):
        if self.EXPECTED_MAP[task_state] == "waiting":
            _k = {"BLOCKED": "dependency", "CHANGES_REQUESTED": "input"}.get(task_state, "dependency")
            for met in (False, True):
                assert from_task_state(task_state, deps_met=met) is RunState(f"waiting_{_k}")
            return
        assert from_task_state(task_state, deps_met=False) is from_task_state(task_state, deps_met=True)

    def test_non_string_is_rejected(self):
        with pytest.raises(SwarmError) as ei:
            from_task_state(None)  # type: ignore[arg-type]
        assert ei.value.code == ErrorCode.E_CONTRACT

    def test_exotic_task_state_is_canonicalised(self):
        # F-42: exotic str subclasses refuse as E_CONTRACT, never leak
        # __eq__/__hash__ errors, and a lying __eq__ cannot alias a row.
        class _RaisingStr(str):
            def __eq__(self, other): raise RuntimeError("boom")
            def __hash__(self): raise RuntimeError("boom")

        class _LyingStr(str):
            __hash__ = str.__hash__
            def __eq__(self, other): return True

        class _UnhashableStr(str):
            __hash__ = None

        class _BenignStr(str):
            pass

        for bad in (_RaisingStr("BLOCKED"), _UnhashableStr("BLOCKED")):
            with pytest.raises(SwarmError) as ei:
                from_task_state(bad)  # type: ignore[arg-type]
            assert ei.value.code == ErrorCode.E_CONTRACT
        # a lying __eq__ cannot alias: only the underlying plain str counts
        # (F-42: unknown/BLOCKED/PLANNED-unmet projections need a kind now)
        with pytest.raises(SwarmError):  # F-56: unknown states fail closed
            from_task_state(_LyingStr("napping"))
        assert from_task_state(_LyingStr("DONE")) is RunState.COMPLETED
        assert from_task_state(_BenignStr("BLOCKED")) is RunState.WAITING_DEPENDENCY
        assert from_task_state(_BenignStr("PLANNED"), deps_met=False) is RunState.WAITING_DEPENDENCY
        assert from_task_state(_BenignStr("CREATED"), wait_kind="dependency") is RunState.WAITING_DEPENDENCY
        with pytest.raises(SwarmError):
            from_task_state(_BenignStr("CREATED"), wait_kind="bus")
        with pytest.raises(SwarmError):
            from_task_state(_BenignStr("BLOCKED"), wait_kind="bus")

    def test_wait_kind_on_non_waiting_projection_rejected(self):
        # F-21: a valid kind whose projection is not `waiting` fails closed
        # instead of being silently discarded.
        for task_state, kwargs in (("IN_PROGRESS", {}), ("DONE", {}), ("CLAIMED", {}),
                                   ("PLANNED", {"deps_met": True}), ("RETRY", {"deps_met": True})):
            with pytest.raises(SwarmError) as ei:
                from_task_state(task_state, wait_kind="bus", **kwargs)
            assert ei.value.code == ErrorCode.E_CONTRACT
        assert from_task_state("PLANNED", deps_met=False, wait_kind="dependency") is RunState.WAITING_DEPENDENCY
