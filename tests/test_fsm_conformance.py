"""swarm.fsm_map: cross-FSM mapping conformance.

Walks seeded random legal/illegal sequences across the three source tables
(task states, run states, workflow stages) asserting no impossible
combination is produced by legal paths and every legal edge maps to a
possible combination; pins the restart fixture (persisted
``(table_version, task_state)`` re-deriving identical readiness); pins the
HTIL burn helper as deterministic.
"""

from __future__ import annotations

import json
import random

import pytest

from swarm import fsm, fsm_map, stage_projection
from swarm.errors import ErrorCode, SwarmError
from swarm.lifecycle import TRANSITIONS as RUN_TRANSITIONS
from swarm.lifecycle import RunEvent, RunState, _FSM_EVENT_TABLE as RUN_FSM_EVENT_TABLE, allowed_events, can_transition, next_state
from swarm.scheduler_ports import HoldKind, PhaseVerdict, WorkflowStage
from seeded_harness import seeded_rng
from swarm.scheduler_ports import LEGAL_TRANSITIONS as STAGE_TRANSITIONS
from swarm.taskstore import LEGAL_TRANSITIONS as TASK_TRANSITIONS, TaskState

# Every stage string the scheduler table may name: WorkflowStage values plus
# the verdict/hold strings the table parks stages into.
KNOWN_STAGE_STRINGS = (
    {s.value for s in WorkflowStage}
    | {v.value for v in PhaseVerdict}
    | {h.value for h in HoldKind}
    | {"failed"}
)

FSM_TARGETS: dict[str, set[str]] = {
    s.value: {t.value for t in targets} for s, targets in TASK_TRANSITIONS.items()
}


def _canonical(task_state: str) -> tuple[str, str, str, str]:
    row = fsm_map.MAPPING[task_state]
    return (task_state, row["run"], row["stage"], row["lifecycle"])


def _walk_task(rng: random.Random, steps: int = 200) -> list[str]:
    visited, state = ["CREATED"], "CREATED"
    for _ in range(steps):
        targets = sorted(FSM_TARGETS[state])
        if not targets:  # terminal: re-enter at the entry state, never re-exit
            state, visited = "CREATED", visited + ["CREATED"]
            continue
        state = rng.choice(targets)
        visited.append(state)
    return visited


def _walk_run(rng: random.Random, steps: int = 200) -> list[str]:
    from swarm.lifecycle import reset_wait_kind_entry_counts, wait_kind_entry_counts

    visited, state = ["waiting"], RunState.WAITING
    wait_kind_of = {"deps_satisfied": "dependency", "input_received": "input", "realm_resolved": "realm",
                    "foreign_resolved": "foreign", "bus_resolved": "bus", "plane_resolved": "plane",  # SW-9 kinds
                    "await_dependency": "dependency", "await_input": "input", "await_realm": "realm",
                    "await_foreign": "foreign", "await_bus": "bus", "await_plane": "plane"}  # U1 entries
    # Walks are replays, not real entries: never pollute the process-local
    # per-kind entry counters (snapshot/restore as a belt over count_entry).
    snapshot = wait_kind_entry_counts()
    try:
        for _ in range(steps):
            events = [e for e in allowed_events(state)
                      if not (state is RunState.WAITING and e.value in
                              {"deps_satisfied", "input_received", "realm_resolved",
                               "foreign_resolved", "bus_resolved", "plane_resolved"})]  # F-47
            if not events:
                state, visited = RunState.WAITING, visited + ["waiting"]
                continue
            event = rng.choice(events)
            state = next_state(state, event, wait_kind=wait_kind_of.get(event.value), count_entry=False)
            visited.append(state.value)
    finally:
        reset_wait_kind_entry_counts(snapshot)
    return visited


def _walk_stage(rng: random.Random, steps: int = 200) -> list[str]:
    adjacency: dict[str, list[str]] = {}
    for src, dst in STAGE_TRANSITIONS:
        adjacency.setdefault(src, []).append(dst)
    visited, state = ["undiscussed"], "undiscussed"
    for _ in range(steps):
        targets = sorted(adjacency.get(state, []))
        if not targets:
            state, visited = "undiscussed", visited + ["undiscussed"]
            continue
        state = rng.choice(targets)
        visited.append(state)
    return visited


def test_table_version_and_keys_match_source_tables():
    assert fsm_map.TABLE_VERSION == "1"
    assert set(fsm_map.MAPPING) == {s.value for s in TASK_TRANSITIONS}
    for task, row in fsm_map.MAPPING.items():
        assert row["run"] in fsm_map.RUN_STATES, task
        assert row["stage"] in fsm_map.WORKFLOW_STAGES, task
        assert row["lifecycle"] in fsm_map.LIFECYCLES, task
    assert fsm_map.RUN_STATES == {s.value for s in RunState}
    assert fsm_map.WORKFLOW_STAGES == {s.value for s in WorkflowStage}


def test_lifecycle_set_is_exactly_the_producible_outputs():
    base = {"runtimeId": "deadbeef", "executeStarts": 0}
    cases = {
        "ready": stage_projection.derive_lifecycle({**base, "phaseOrder": []}),
        "discussing": stage_projection.derive_lifecycle({**base, "phaseOrder": ["Discuss"]}),
        "planning": stage_projection.derive_lifecycle({**base, "phaseOrder": ["Discuss", "Plan"]}),
        "executing": stage_projection.derive_lifecycle({**base, "phaseOrder": ["Discuss", "Plan", "Execute"]}),
        "verifying": stage_projection.derive_lifecycle(
            {**base, "phaseOrder": ["Discuss", "Plan", "Execute", "Verify"]}),
        "blocked": stage_projection.derive_lifecycle(
            {**base, "phaseOrder": ["Discuss", "Plan", "Execute", "Verify"], "audits": [{"result": "fail"}]}),
        "completed": stage_projection.derive_lifecycle({**base, "phaseOrder": ["Ship"]}),
        "awaiting-decision": stage_projection.derive_lifecycle(
            {**base, "phaseOrder": [], "humanItems": [{"id": "h1", "state": "open"}]}),
        "paused": stage_projection.derive_lifecycle({**base, "phaseOrder": []}, checkpoint={"reason": "x"}),
        "cleaned-up": stage_projection.derive_lifecycle({**base, "phaseOrder": [], "cleanedUpAt": "2026-01-01"}),
    }
    assert set(cases.values()) == set(fsm_map.LIFECYCLES)
    assert "failed" not in fsm_map.LIFECYCLES


def test_every_canonical_combo_is_possible():
    for task in fsm_map.MAPPING:
        assert _canonical(task) not in fsm_map.impossible, task
        assert fsm_map.is_possible(_canonical(task)) is True, task


def test_impossible_is_within_known_space_and_disjoint_from_canonical():
    assert isinstance(fsm_map.impossible, frozenset)
    for task, run, stage, lifecycle in fsm_map.impossible:
        assert task in fsm_map.TASK_STATES
        assert run in fsm_map.RUN_STATES
        assert stage in fsm_map.WORKFLOW_STAGES
        assert lifecycle in fsm_map.LIFECYCLES
        assert fsm_map.is_possible((task, run, stage, lifecycle)) is False
    canonical = {_canonical(task) for task in fsm_map.MAPPING}
    assert not (set(fsm_map.impossible) & canonical)


def test_every_task_legal_edge_maps_to_a_possible_combo():
    table = {s.value: {t.value for t in targets} for s, targets in TASK_TRANSITIONS.items()}
    for src in table:
        assert fsm_map.is_possible(_canonical(src))
        for dst in table[src]:
            assert fsm.allowed(table, src, dst)
            assert fsm_map.is_possible(_canonical(dst))


def test_run_and_stage_edges_reference_known_values():
    for (src, _event), dst in RUN_TRANSITIONS.items():
        assert src.value in fsm_map.RUN_STATES and dst.value in fsm_map.RUN_STATES
    for src, dst in STAGE_TRANSITIONS:
        assert src in KNOWN_STAGE_STRINGS and dst in KNOWN_STAGE_STRINGS
    # Known projection gaps, pinned: run states and stage values no task row
    # projects to, lifecycle values with no task row (record-level overrides).
    used_runs = {row["run"] for row in fsm_map.MAPPING.values()}
    # U1: the six wait-kind states join the gap at MAPPING granularity (no
    # canonical task row projects to them, and fsm_map exposes no task
    # equivalents for them — empty, like handing_off/timed_out).
    assert fsm_map.RUN_STATES - used_runs == {"handing_off", "timed_out"} | set(fsm_map.WAIT_KIND_RUN_STATES.values())
    used_stages = {row["stage"] for row in fsm_map.MAPPING.values()}
    assert fsm_map.WORKFLOW_STAGES - used_stages == {"discussed"}
    used_lifecycles = {row["lifecycle"] for row in fsm_map.MAPPING.values()}
    assert fsm_map.LIFECYCLES - used_lifecycles == {"paused", "cleaned-up"}


# U2: the reverse projection is total over both enums. The pin above is the
# MAPPING-granularity run gap (canonical rows unchanged); RUN_TASK_EQUIVALENTS
# accounts for every RunState explicitly on top of it.
_EXPECTED_RUN_TASK_EQUIVALENTS = {
    "cancelled": ("CANCELLED",),
    "completed": ("APPROVED", "DONE", "IN_REVIEW"),
    "failed": ("ESCALATED", "FAILED"),
    "handing_off": ("IN_PROGRESS",),
    "queued": ("PLANNED", "RETRY"),
    "running": ("IN_PROGRESS",),
    "starting": ("CLAIMED",),
    "timed_out": ("FAILED",),
    "waiting": ("BLOCKED", "CHANGES_REQUESTED", "CREATED", "VALIDATED"),
    "waiting_bus": ("BLOCKED", "CHANGES_REQUESTED", "CREATED", "VALIDATED"),
    "waiting_dependency": ("BLOCKED", "CHANGES_REQUESTED", "CREATED", "VALIDATED"),
    "waiting_foreign": ("BLOCKED", "CHANGES_REQUESTED", "CREATED", "VALIDATED"),
    "waiting_input": ("BLOCKED", "CHANGES_REQUESTED", "CREATED", "VALIDATED"),
    "waiting_plane": ("BLOCKED", "CHANGES_REQUESTED", "CREATED", "VALIDATED"),
    "waiting_realm": ("BLOCKED", "CHANGES_REQUESTED", "CREATED", "VALIDATED"),
}


def test_run_projection_is_total_over_both_enums():
    from swarm.lifecycle import from_task_state

    # Every RunState maps explicitly: exact keys, exact tuples, no sentinel.
    assert set(fsm_map.RUN_TASK_EQUIVALENTS) == {s.value for s in RunState}
    assert fsm_map.RUN_TASK_EQUIVALENTS == _EXPECTED_RUN_TASK_EQUIVALENTS
    for state in RunState:
        equivalents = fsm_map.run_task_equivalents(state)
        assert equivalents == fsm_map.run_task_equivalents(state.value)
        assert equivalents == _EXPECTED_RUN_TASK_EQUIVALENTS[state.value]
        assert equivalents, state  # explicit non-empty, never a fallback
        assert set(equivalents) <= {t.value for t in TaskState}
    # Every TaskState projects (forward, unchanged) and is accounted for in
    # the reverse projection of its canonical run.
    for task in TaskState:
        row = fsm_map.readiness(task)
        assert row["run"] in fsm_map.RUN_STATES
        assert task.value in fsm_map.RUN_TASK_EQUIVALENTS[row["run"]]
        # lifecycle's forward projection agrees on the canonical run
        # (deps_met=True: PLANNED/RETRY -> queued, as in MAPPING).
        assert from_task_state(task).value == row["run"]
    # Wait kinds: family granularity (identical tuple for every kind).
    waiting_family = _EXPECTED_RUN_TASK_EQUIVALENTS["waiting"]
    assert fsm_map.WAIT_KIND_TASK_EQUIVALENTS == {
        state: waiting_family for state in fsm_map.WAIT_KIND_RUN_STATES.values()
    }
    # Unknown inputs are refused loudly on every projection entry point:
    # no silent default row / WAITING sentinel.
    for bad_run in ("BOGUS", "waiting_napping", "", None, 42):
        with pytest.raises(ValueError):
            fsm_map.run_task_equivalents(bad_run)
    with pytest.raises(SwarmError) as ei:
        from_task_state("BOGUS")
    assert ei.value.code == ErrorCode.E_CONTRACT


def test_seeded_legal_walks_never_produce_an_impossible_combo():
    rng = seeded_rng("fsm_conformance", cases=7300)
    for _ in range(12):
        for task in _walk_task(rng):
            assert fsm_map.is_possible(_canonical(task)), task
        for run in _walk_run(rng):
            assert run in fsm_map.RUN_STATES, run
            for task, row in fsm_map.MAPPING.items():
                if row["run"] == run:
                    assert fsm_map.is_possible(_canonical(task)), (task, run)
        for stage in _walk_stage(rng):
            assert stage in KNOWN_STAGE_STRINGS, stage
    # Illegal jumps are not produced: the guard refuses them, so no illegal
    # path ever lands on a mapping row. (196 pairs - 40 legal edges = 156 illegal; sample 100.)
    table = {s.value: {t.value for t in targets} for s, targets in TASK_TRANSITIONS.items()}
    illegal = rng.sample(
        [(a, b) for a in table for b in table if not fsm.allowed(table, a, b)], 100)
    assert len(illegal) == 100
    for src, dst in illegal:
        assert not fsm.allowed(table, src, dst)


def test_seeded_walks_are_deterministic():
    assert _walk_task(seeded_rng("fsm_conformance")) == _walk_task(seeded_rng("fsm_conformance"))
    assert _walk_run(seeded_rng("fsm_conformance")) == _walk_run(seeded_rng("fsm_conformance"))
    assert _walk_stage(seeded_rng("fsm_conformance")) == _walk_stage(seeded_rng("fsm_conformance"))


@pytest.mark.parametrize("task_state", sorted(FSM_TARGETS))
def test_restart_fixture_re_derives_identical_readiness(task_state):
    if fsm_map.MAPPING[task_state]["run"] == "waiting":
        # F-15: a waiting row snapshots only with an explicit kind; the
        # kind-less two-key form would downgrade a kind-scoped run.
        with pytest.raises(ValueError):
            fsm_map.persist_state(task_state)
        saved = fsm_map.persist_state(task_state, wait_kind="bus")
        assert saved == {"table_version": "1", "task_state": task_state, "wait_kind": "bus"}
        restored = fsm_map.restore_state(json.loads(json.dumps(saved)))
        assert restored == fsm_map.readiness(task_state, wait_kind="bus")
        assert restored["run"] == "waiting_bus"
    else:
        saved = fsm_map.persist_state(task_state)
        assert saved == {"table_version": "1", "task_state": task_state}
        restored = fsm_map.restore_state(json.loads(json.dumps(saved)))
        assert restored == fsm_map.readiness(task_state) == fsm_map.MAPPING[task_state]
    assert fsm_map.restore_state(json.loads(json.dumps(saved))) == fsm_map.restore_state(dict(saved))


def test_restart_rejects_a_foreign_table_version_and_unknown_state():
    with pytest.raises(ValueError):
        fsm_map.restore_state({"table_version": "999", "task_state": "DONE"})
    with pytest.raises(ValueError):
        fsm_map.restore_state({"table_version": "1", "task_state": "BOGUS"})
    with pytest.raises(ValueError):
        fsm_map.persist_state("BOGUS")
    with pytest.raises(ValueError):
        fsm_map.readiness("BOGUS")


def test_is_possible_fails_closed():
    assert fsm_map.is_possible(("DONE", "running", "executing", "executing")) is False
    assert fsm_map.is_possible(None) is False
    assert fsm_map.is_possible(("DONE", "running")) is False
    assert fsm_map.is_possible(("BOGUS", "running", "executing", "executing")) is False
    assert fsm_map.is_possible(("DONE", "running", "bogus", "executing")) is False
    assert fsm_map.is_possible("DONE") is False


def test_htil_burn_is_deterministic_and_pure():
    first = fsm_map.htil_burn("h-1", "p1", 1_000, 900)
    second = fsm_map.htil_burn("h-1", "p1", 1_000, 900)
    assert first == second
    assert first == {"htil_id": "h-1", "burn_s": 100, "sla_class": "p1"}
    assert set(first) == {"htil_id", "burn_s", "sla_class"}
    assert fsm_map.htil_burn("h-1", "p1", 900, 900)["burn_s"] == 0
    assert fsm_map.htil_burn("h-2", "p0", 1_500, 900) == {"htil_id": "h-2", "burn_s": 600, "sla_class": "p0"}
    assert fsm_map.htil_burn("h-1", "p1", 1_000, 900) != fsm_map.htil_burn("h-1", "p1", 1_000, 950)


def test_shared_guard_agrees_with_taskstore_table_on_every_pair():
    # E3: swarm.fsm is the guard behind LEGAL_TRANSITIONS — exhaustive proof that
    # allowed()/require_legal() decide exactly what the table membership decides.
    assert set(TASK_TRANSITIONS) == set(TaskState)  # the table covers every state
    for frm in TaskState:
        for to in TaskState:
            expected = to in TASK_TRANSITIONS[frm]
            assert fsm.allowed(TASK_TRANSITIONS, frm, to) is expected, (frm, to)
            if expected:
                assert fsm.require_legal(TASK_TRANSITIONS, frm, to) is None, (frm, to)
            else:
                with pytest.raises(ValueError):
                    fsm.require_legal(TASK_TRANSITIONS, frm, to)


def test_shared_guard_fails_closed_on_unknown_task_states():
    assert fsm.allowed(TASK_TRANSITIONS, "BOGUS", TaskState.DONE) is False
    assert fsm.allowed(TASK_TRANSITIONS, TaskState.CREATED, "BOGUS") is False
    with pytest.raises(ValueError):
        fsm.require_legal(TASK_TRANSITIONS, "BOGUS", TaskState.DONE)


def test_shared_guard_agrees_with_lifecycle_pair_membership():
    # E3: the derived event table says exactly what TRANSITIONS says, for every
    # state/event pair — the membership sub-check in can_transition is identical.
    for st in RunState:
        for ev in RunEvent:
            assert fsm.allowed(RUN_FSM_EVENT_TABLE, st, ev) == ((st, ev) in RUN_TRANSITIONS), (st, ev)


def test_shared_guard_terminal_run_states_have_no_exits():
    for st in (RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED, RunState.TIMED_OUT):
        assert fsm.is_terminal(RUN_FSM_EVENT_TABLE, st) is True, st
        for ev in RunEvent:
            assert fsm.allowed(RUN_FSM_EVENT_TABLE, st, ev) is False, (st, ev)
            assert can_transition(st, ev) is False, (st, ev)


def test_lifecycle_wait_kind_gate_survives_shared_guard():
    # E3: the wait_kind dimension lives outside the fsm table — the pair is listed
    # yet illegal for the wrong kind, so lifecycle keeps its own check and its
    # SwarmError/E_CONTRACT contract around the shared membership guard.
    # F-36: `waiting` resolution pairs are legal with the matching kind
    # (direct lifecycle contract); the wrong kind and kind-less calls are
    # illegal. Recorded-kind enforcement for runs lives in telemetry (F-34).
    assert fsm.allowed(RUN_FSM_EVENT_TABLE, RunState.WAITING, RunEvent.DEPS_SATISFIED) is True
    assert (RunState.WAITING, RunEvent.DEPS_SATISFIED) in RUN_TRANSITIONS
    assert can_transition(RunState.WAITING, RunEvent.DEPS_SATISFIED, wait_kind="input") is False
    assert can_transition(RunState.WAITING, RunEvent.DEPS_SATISFIED, wait_kind="dependency") is True
    assert can_transition(RunState.WAITING, RunEvent.BUS_RESOLVED, wait_kind="bus") is True
    assert can_transition(RunState.WAITING, RunEvent.BUS_RESOLVED) is False
    with pytest.raises(SwarmError) as excinfo:
        next_state(RunState.WAITING, RunEvent.DEPS_SATISFIED, wait_kind="input")
    assert excinfo.value.code == ErrorCode.E_CONTRACT
    assert next_state(RunState.WAITING, RunEvent.BUS_RESOLVED, wait_kind="bus") is RunState.RUNNING
    assert next_state(next_state(RunState.WAITING, RunEvent.AWAIT_BUS, wait_kind="bus"), RunEvent.BUS_RESOLVED, wait_kind="bus") is RunState.RUNNING
    assert can_transition(RunState.WAITING, RunEvent.AWAIT_DEPENDENCY, wait_kind="dependency") is True
    # F-11: kind-state resolution likewise requires the explicit matching kind
    assert can_transition(RunState.WAITING_BUS, RunEvent.BUS_RESOLVED, wait_kind="bus") is True
    assert can_transition(RunState.WAITING_BUS, RunEvent.BUS_RESOLVED) is False
    assert can_transition(RunState.WAITING_BUS, RunEvent.BUS_RESOLVED, wait_kind="input") is False
    with pytest.raises(SwarmError):
        next_state(RunState.WAITING_BUS, RunEvent.BUS_RESOLVED)


def test_restart_snapshot_preserves_wait_kind():
    # F-10 regress: snapshots pin wait_kind so a kind-state run does not
    # collapse to legacy `waiting` on restore through the task layer.
    saved = fsm_map.persist_state("BLOCKED", wait_kind="bus")
    assert saved == {"table_version": "1", "task_state": "BLOCKED", "wait_kind": "bus"}
    assert fsm_map.restore_state(json.loads(json.dumps(saved)))["run"] == "waiting_bus"
    # F-15: no kind-less snapshot of a waiting row, in either direction —
    # a pre-existing two-key snapshot is refused rather than restored to
    # plain `waiting` (where a wrong kind's resolution would be accepted).
    with pytest.raises(ValueError):
        fsm_map.persist_state("BLOCKED")
    with pytest.raises(ValueError):
        fsm_map.restore_state({"table_version": "1", "task_state": "BLOCKED"})
    with pytest.raises(ValueError):
        fsm_map.persist_state("BLOCKED", wait_kind="napping")
    with pytest.raises(ValueError):
        fsm_map.restore_state({"table_version": "1", "task_state": "BLOCKED", "wait_kind": "napping"})


def test_wait_kind_refinement_requires_a_waiting_row():
    # F-13: a wait_kind must not refine a row whose canonical run is not
    # legacy `waiting` (e.g. IN_PROGRESS/running) via any entry point.
    for task_state, row in fsm_map.MAPPING.items():
        if row["run"] == "waiting":
            continue
        with pytest.raises(ValueError):
            fsm_map.readiness(task_state, wait_kind="bus")
        with pytest.raises(ValueError):
            fsm_map.persist_state(task_state, wait_kind="bus")
        with pytest.raises(ValueError):
            fsm_map.persist_state(task_state, run_state="waiting_bus")
        with pytest.raises(ValueError):
            fsm_map.restore_state(
                {"table_version": "1", "task_state": task_state, "wait_kind": "bus"})
        with pytest.raises(ValueError):
            fsm_map.restore_state(
                {"table_version": "1", "task_state": task_state, "run_state": "waiting_bus"})


def test_fsm_map_canonicalises_exotic_wait_kinds():
    # F-35: exotic str-subclass wait_kind/run_state values refuse as
    # ValueError at every fsm_map entry point (never leak __hash__/__eq__)
    # and benign subclasses canonicalise to plain strs in records.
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

    for bad in (_RaisingStr("bus"), _LyingStr("napping"), _UnhashableStr("bus")):
        with pytest.raises(ValueError):
            fsm_map.readiness("BLOCKED", wait_kind=bad)
        with pytest.raises(ValueError):
            fsm_map.persist_state("BLOCKED", wait_kind=bad)
        with pytest.raises(ValueError):
            fsm_map.persist_state("BLOCKED", run_state=bad)
        with pytest.raises(ValueError):
            fsm_map.restore_state({"table_version": "1", "task_state": "BLOCKED", "wait_kind": bad})
    with pytest.raises(ValueError):
        fsm_map.readiness(_RaisingStr("BLOCKED"), wait_kind="bus")
    saved = fsm_map.persist_state("BLOCKED", wait_kind=_BenignStr("bus"))
    assert saved == {"table_version": "1", "task_state": "BLOCKED", "wait_kind": "bus"}
    assert type(saved["wait_kind"]) is str
    assert fsm_map.readiness("BLOCKED", wait_kind=_BenignStr("bus"))["run"] == "waiting_bus"
    assert fsm_map.persist_state("BLOCKED", run_state=_BenignStr("waiting_bus"))["wait_kind"] == "bus"


def test_restore_state_uses_validated_task_state_once():
    # F-28: a hostile mapping whose get() flips task_state between calls
    # must not smuggle a waiting row past the kind-less snapshot check --
    # restore uses the single validated name for readiness().
    from collections.abc import Mapping as _Mapping

    class _Flip(_Mapping):
        def __init__(self):
            self._n = 0
            self._d = {"table_version": "1"}

        def __getitem__(self, k): raise KeyError(k)

        def __iter__(self): return iter(self._d)

        def __len__(self): return len(self._d)
        def get(self, k, default=None):
            if k == "task_state":
                self._n += 1
                return "DONE" if self._n == 1 else "BLOCKED"
            return self._d.get(k, default)

    assert fsm_map.restore_state(_Flip())["run"] == "completed"
