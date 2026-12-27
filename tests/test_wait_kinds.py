"""U1 wait-kinds: six first-class wait-kind run states, deadline config, metrics.

Fixture-free on purpose: runnable under pytest in CI and via a plain
``python3 -c`` import-and-call probe in restricted sessions. Legacy
``waiting`` behaviour is pinned here and in tests/test_lifecycle.py.
"""
from __future__ import annotations

import math

import pytest

from swarm import fsm_map, lifecycle
from swarm.errors import ErrorCode, SwarmError
from swarm.lifecycle import (
    WAIT_KIND_OF_STATE,
    WAIT_KIND_STATES,
    WAIT_KINDS,
    RunEvent,
    RunState,
    allowed_events,
    can_transition,
    from_task_state,
    next_state,
    reset_wait_kind_entry_counts,
    validated_wait_deadlines,
    wait_deadline_s,
    wait_kind_entry_counts,
)

# kind -> (entry event from legacy waiting, resolution event, resolution target)
KINDS = {
    "dependency": ("await_dependency", "deps_satisfied", RunState.QUEUED),
    "input": ("await_input", "input_received", RunState.RUNNING),
    "realm": ("await_realm", "realm_resolved", RunState.RUNNING),
    "foreign": ("await_foreign", "foreign_resolved", RunState.RUNNING),
    "bus": ("await_bus", "bus_resolved", RunState.RUNNING),
    "plane": ("await_plane", "plane_resolved", RunState.RUNNING),
}


def test_six_kinds_enumerated_bijectively():
    assert set(WAIT_KINDS) == set(KINDS) and len(WAIT_KINDS) == 6
    assert set(WAIT_KIND_STATES) == set(WAIT_KINDS)
    for kind in WAIT_KINDS:
        state = WAIT_KIND_STATES[kind]
        assert state is RunState(f"waiting_{kind}")
        assert WAIT_KIND_OF_STATE[state] == kind
    assert len(WAIT_KIND_OF_STATE) == 6


def test_entry_and_resolution_per_kind():
    for kind, (entry, resolved, target) in KINDS.items():
        state = next_state("waiting", entry, wait_kind=kind)
        assert state is WAIT_KIND_STATES[kind]
        assert next_state(state, resolved, wait_kind=kind) is target
        # the kind state's own resolution requires its explicit kind:
        # omission (None) is illegal, exactly as from legacy `waiting`
        assert can_transition(state.value, resolved, wait_kind=kind)
        assert not can_transition(state.value, resolved)
        with pytest.raises(SwarmError):
            next_state(state, resolved)
        # ...and the wrong kind's resolution event is illegal from it
        wrong = next(r for (k2, (_, r, _)) in KINDS.items() if k2 != kind)
        assert not can_transition(state, wrong)


def test_kind_state_exits_mirror_legacy_waiting():
    for kind, (entry, _, _) in KINDS.items():
        state = next_state("waiting", entry, wait_kind=kind)
        assert next_state(state, "cancel") is RunState.CANCELLED
        assert next_state(state, "deadline_exceeded") is RunState.TIMED_OUT
        assert next_state(state, "finish_error") is RunState.FAILED
        assert not lifecycle.is_terminal(state)


def test_entry_requires_matching_wait_kind():
    for kind, (entry, _, _) in KINDS.items():
        for bad in (None, next(k for k in WAIT_KINDS if k != kind)):
            with pytest.raises(SwarmError):
                next_state("waiting", entry, wait_kind=bad)


def test_legacy_waiting_behaviour_preserved():
    # F-16: legacy `waiting` never resolves directly (any caller kind);
    # refine via await_* into the kind state, then resolve there.
    _entry = {"deps_satisfied": "await_dependency", "input_received": "await_input",
              "bus_resolved": "await_bus", "realm_resolved": "await_realm",
              "foreign_resolved": "await_foreign", "plane_resolved": "await_plane"}
    for event, kind, target in (("deps_satisfied", "dependency", RunState.QUEUED),
                                ("input_received", "input", RunState.RUNNING),
                                ("bus_resolved", "bus", RunState.RUNNING),
                                ("realm_resolved", "realm", RunState.RUNNING),
                                ("foreign_resolved", "foreign", RunState.RUNNING),
                                ("plane_resolved", "plane", RunState.RUNNING)):
        # F-40: no direct resolution from legacy waiting, with any kind.
        assert not can_transition("waiting", event, wait_kind=kind)
        with pytest.raises(SwarmError):
            next_state("waiting", event, wait_kind=kind)
        assert not can_transition("waiting", event)
        with pytest.raises(SwarmError):
            next_state("waiting", event)
        assert next_state(next_state("waiting", _entry[event], wait_kind=kind), event, wait_kind=kind) is target
    # F-42: running --await_input--> requires the explicit matching kind.
    with pytest.raises(SwarmError):
        next_state("running", "await_input")
    assert next_state("running", "await_input", wait_kind="input") is RunState.WAITING_INPUT
    refined = next_state("waiting", "await_input", wait_kind="input")
    assert refined is RunState.WAITING_INPUT
    assert next_state(refined, "input_received", wait_kind="input") is RunState.RUNNING
    # F-49: kind-less waiting projections derive the bound kind.
    assert from_task_state("BLOCKED") is RunState.WAITING_DEPENDENCY
    assert from_task_state("PLANNED", deps_met=True) is RunState.QUEUED
    assert from_task_state("PLANNED", deps_met=False) is RunState.WAITING_DEPENDENCY
    assert from_task_state("PLANNED", deps_met=False, wait_kind="dependency") is RunState.WAITING_DEPENDENCY
    assert from_task_state("IN_PROGRESS") is RunState.RUNNING


def test_deadline_defaults_and_overrides():
    defaults = validated_wait_deadlines()
    assert set(defaults) == set(WAIT_KINDS)
    assert all(isinstance(v, float) and v > 0 and math.isfinite(v) for v in defaults.values())
    for kind in WAIT_KINDS:
        assert wait_deadline_s(kind) == defaults[kind]
        assert wait_deadline_s(WAIT_KIND_STATES[kind]) == defaults[kind]
        # persisted states arrive as plain strings: the string form works too
        assert wait_deadline_s(WAIT_KIND_STATES[kind].value) == defaults[kind]
    assert wait_deadline_s("bus", {"bus": 42}) == 42.0
    merged = validated_wait_deadlines({"bus": 42})
    assert merged["bus"] == 42.0 and merged["plane"] == defaults["plane"]
    assert wait_deadline_s("bus") == defaults["bus"]  # overrides never mutate defaults


def test_deadline_config_refused_loudly():
    for bad in (0, -1, "soon", True, None, float("inf"), float("nan")):
        with pytest.raises(SwarmError):
            wait_deadline_s("bus", {"bus": bad})
    with pytest.raises(SwarmError):
        validated_wait_deadlines({"napping": 5})
    with pytest.raises(SwarmError):
        validated_wait_deadlines({"bus": 0})
    with pytest.raises(SwarmError) as ei:
        wait_deadline_s("napping")
    assert ei.value.code == ErrorCode.E_CONTRACT
    with pytest.raises(SwarmError):
        wait_deadline_s(RunState.WAITING)  # legacy unsorted waiting has no single deadline
    with pytest.raises(SwarmError):
        wait_deadline_s("waiting")  # ... in string form too
    with pytest.raises(SwarmError):
        validated_wait_deadlines({1: 5})  # non-string kind keys refuse, never hash/compare raw
    with pytest.raises(SwarmError):
        validated_wait_deadlines([("bus", 5)])  # non-mapping overrides refuse

    class _Exotic:
        def __str__(self): raise RuntimeError("boom")
        def __repr__(self): raise RuntimeError("boom")

    with pytest.raises(SwarmError):
        wait_deadline_s("bus", {"bus": _Exotic()})  # exotic value: contract error, not its own


def test_deadline_exotic_values_and_single_kind_isolation():
    from collections.abc import Mapping as _Mapping

    # F-8: huge int / hostile float subclass refuse as E_CONTRACT, never leak.
    with pytest.raises(SwarmError):
        wait_deadline_s("bus", {"bus": 10**400})
    with pytest.raises(SwarmError):
        validated_wait_deadlines({"bus": 10**400})

    class _BadFloat(float):
        def __le__(self, other): raise RuntimeError("boom")

    # F-23: positivity is judged on the converted plain float, so a hostile
    # __le__ is never consulted; a lying __le__ on a negative value refuses.
    assert wait_deadline_s("bus", {"bus": _BadFloat(42.0)}) == 42.0

    class _LyingLe(float):
        def __le__(self, other): return False

    with pytest.raises(SwarmError):
        wait_deadline_s("bus", {"bus": _LyingLe(-1.0)})
    with pytest.raises(SwarmError):
        validated_wait_deadlines({"bus": _LyingLe(-1.0)})
    # F-9: unrelated kinds' invalid overrides never fail a valid single lookup.
    assert wait_deadline_s("bus", {"bus": 42, "plane": 0}) == 42.0
    assert wait_deadline_s("bus", {"plane": -1}) == validated_wait_deadlines()["bus"]
    assert wait_deadline_s("bus", {"bus": 42, "napping": 5}) == 42.0
    with pytest.raises(SwarmError):
        wait_deadline_s("bus", {"bus": 0, "plane": 1800})
    # F-7: hostile snapshot mappings refuse as E_CONTRACT, never leak.
    class _Hostile(_Mapping):
        def __getitem__(self, key): raise RuntimeError("boom")
        def __iter__(self): raise RuntimeError("boom")
        def __len__(self): raise RuntimeError("boom")
        def items(self): raise RuntimeError("boom")

    with pytest.raises(SwarmError):
        reset_wait_kind_entry_counts(_Hostile())

    class _Mutating(_Mapping):
        def __init__(self): self._d = {"bus": 1}
        def __getitem__(self, key): return self._d[key]
        def __iter__(self): return iter(self._d)
        def __len__(self): return len(self._d)
        def items(self):
            for k, v in list(self._d.items()):
                self._d["plane"] = 2
                yield k, v
            yield "plane", self._d["plane"]

    # list() snapshot either raises (caught -> E_CONTRACT) or completes on the
    # snapshot; a raw RuntimeError must never escape either way.
    try:
        reset_wait_kind_entry_counts(_Mutating())
    except SwarmError:
        pass
    reset_wait_kind_entry_counts()

    # F-17: exotic str-subclass kinds/keys refuse as E_CONTRACT -- their
    # __eq__/__hash__ errors never leak, an always-equal subclass cannot
    # alias a real kind, and the single-kind default lookup never hashes
    # the caller's object. A benign subclass canonicalises to plain str.
    class _RaisingStr(str):
        def __eq__(self, other): raise RuntimeError("boom")
        def __hash__(self): raise RuntimeError("boom")

    class _LyingStr(str):
        __hash__ = str.__hash__
        def __eq__(self, other): return True

    class _UnhashableStr(str):
        __hash__ = None

    class _Items(_Mapping):
        def __init__(self, pairs): self._pairs = pairs
        def __getitem__(self, key): raise KeyError(key)
        def __iter__(self): return iter(())
        def __len__(self): return len(self._pairs)
        def items(self): return iter(self._pairs)

    for bad_kind in (_RaisingStr("bus"), _RaisingStr("waiting_bus"), _LyingStr("napping"), _UnhashableStr("bus")):
        with pytest.raises(SwarmError):
            wait_deadline_s(bad_kind)
        with pytest.raises(SwarmError):
            validated_wait_deadlines(_Items([(bad_kind, 5)]))

    class _BenignStr(str):
        pass

    assert wait_deadline_s(_BenignStr("bus")) == validated_wait_deadlines()["bus"]
    assert wait_deadline_s(_BenignStr("waiting_bus")) == validated_wait_deadlines()["bus"]
    merged_benign = validated_wait_deadlines({_BenignStr("bus"): 42})
    assert merged_benign["bus"] == 42.0 and type(next(k for k in merged_benign if k == "bus")) is str
    # F-6: a lying __eq__ is never the deciding comparison on the
    # allow_state path -- only the plain value counts.
    assert wait_deadline_s(_LyingStr("waiting_bus")) == validated_wait_deadlines()["bus"]
    # F-7: a hostile always-equal key hashing as the queried kind must not
    # smuggle its value into a single-kind lookup via dict .get().
    class _HostileKey(str):
        def __hash__(self): return hash("bus")
        def __eq__(self, other): return True

    assert wait_deadline_s("bus", {_HostileKey("plane"): 999.0}) == validated_wait_deadlines()["bus"]
    # F-4/F-1: the hash cross-check (hash("bus") != hash("plane") for plain
    # "plane") refuses this key as exotic for its own plain kind too;
    # canonicalisation matches by plain value only and never consults
    # the caller's __eq__, so the bus result above holds whoever is
    # checked first and a lying __eq__ cannot alias "bus".
    # Distinct refusal semantics, deliberately: a single-kind lookup
    # (wait_deadline_s) skips every key that does not canonicalise to
    # the queried kind -- exotic keys included, exactly like an
    # unrelated kind's invalid override (F-9 isolation above) -- so it
    # returns the queried kind's default; the whole-config validator
    # (validated_wait_deadlines) instead refuses any non-canonical key
    # anywhere in the config. Same key, different contracts.
    assert wait_deadline_s("plane", {_HostileKey("plane"): 999.0}) == validated_wait_deadlines()["plane"]
    with pytest.raises(SwarmError):
        validated_wait_deadlines({_HostileKey("plane"): 999.0})
    # F-43: deterministic regardless of dict ordering -- the hostile key
    # always refuses/skips, the genuine plain key always wins for its kind.
    assert wait_deadline_s("plane", {_HostileKey("plane"): 999.0, "plane": 42}) == 42.0
    assert wait_deadline_s("plane", {"plane": 42, _HostileKey("plane"): 999.0}) == 42.0
    assert wait_deadline_s("bus", _Items([(_HostileKey("plane"), 999.0), ("bus", 7)])) == 7.0
    assert wait_deadline_s("bus", _Items([("bus", 7), (_HostileKey("plane"), 999.0)])) == 7.0

    class _EqCountingStr(str):
        __hash__ = str.__hash__
        calls: list = []

        def __eq__(self, other):
            _EqCountingStr.calls.append(other)
            return True

    _EqCountingStr.calls.clear()
    assert wait_deadline_s("plane", {_EqCountingStr("plane"): 999.0}) == 999.0
    assert _EqCountingStr.calls == []  # __eq__ never consulted: plain value only

    # F-22: entry-count snapshots canonicalise keys the same way — an
    # unhashable key refuses as E_CONTRACT (never TypeError), an
    # always-equal key cannot insert a spurious seventh counter, and a
    # benign subclass lands on the plain canonical key.
    for bad_kind in (_UnhashableStr("bus"), _LyingStr("napping"), _RaisingStr("bus")):
        with pytest.raises(SwarmError):
            reset_wait_kind_entry_counts(_Items([(bad_kind, 1)]))
    reset_wait_kind_entry_counts(_Items([(_BenignStr("bus"), 3)]))
    counts = wait_kind_entry_counts()
    assert set(counts) == set(WAIT_KINDS) and counts["bus"] == 3
    assert all(type(k) is str for k in counts)
    reset_wait_kind_entry_counts()


def test_per_kind_entry_metrics():
    reset_wait_kind_entry_counts()
    counts = wait_kind_entry_counts()
    assert set(counts) == set(WAIT_KINDS) and all(v == 0 for v in counts.values())
    # legacy transitions and resolutions do not count as kind entries
    _refined = next_state("waiting", "await_dependency", wait_kind="dependency", count_entry=False)
    next_state(_refined, "deps_satisfied", wait_kind="dependency")
    next_state("running", "await_input", wait_kind="input", count_entry=False)
    assert all(v == 0 for v in wait_kind_entry_counts().values())
    for kind, (entry, resolved, _) in KINDS.items():
        state = next_state("waiting", entry, wait_kind=kind)
        next_state(state, resolved, wait_kind=kind)
        counts = wait_kind_entry_counts()
        assert counts[kind] == 1 and sum(counts.values()) == sum(1 for k in KINDS if list(KINDS).index(k) <= list(KINDS).index(kind))
    snapshot = wait_kind_entry_counts()
    snapshot["bus"] = 999  # snapshot is a copy, not the live counter
    assert wait_kind_entry_counts()["bus"] == 1
    # walks/replays opt out of counting, and a snapshot restores exactly
    before = wait_kind_entry_counts()
    next_state("waiting", "await_bus", wait_kind="bus", count_entry=False)
    assert wait_kind_entry_counts() == before
    reset_wait_kind_entry_counts()
    assert all(v == 0 for v in wait_kind_entry_counts().values())
    reset_wait_kind_entry_counts(before)
    assert wait_kind_entry_counts() == before


def test_allowed_events_include_kind_entries_only_via_waiting():
    for kind, (entry, resolved, _) in KINDS.items():
        assert RunEvent(resolved) not in allowed_events("waiting", wait_kind=kind)  # F-16: refine first
        assert RunEvent(resolved) not in allowed_events("waiting")
        assert RunEvent(entry) in allowed_events("waiting", wait_kind=kind)
        assert RunEvent(entry) not in allowed_events("waiting", wait_kind=next(k for k in WAIT_KINDS if k != kind))
        state = WAIT_KIND_STATES[kind]
        # F-2: with wait_kind=None the kind-state resolution is hidden (the
        # gate refuses omission); with the state's kind it is listed.
        events = {e.value for e in allowed_events(state)}
        assert events == {"cancel", "deadline_exceeded", "finish_error"}
        assert {e.value for e in allowed_events(state, wait_kind=kind)} == {
            resolved, "cancel", "deadline_exceeded", "finish_error"}
        # kind-state gating is state-scoped and not opt-in: the matching kind
        # is mandatory — None and an explicit mismatched wait_kind refuse the
        # resolution (a mismatched kind also hides it from allowed_events),
        # while kind-agnostic exits stay allowed. Entry events never leak
        # from kind states.
        wrong_kind = next(k for k in WAIT_KINDS if k != kind)
        assert not can_transition(state, resolved, wait_kind=wrong_kind)
        assert can_transition(state, resolved, wait_kind=kind)
        assert not can_transition(state, resolved)
        with pytest.raises(SwarmError):
            next_state(state, resolved, wait_kind=wrong_kind)
        with pytest.raises(SwarmError):
            next_state(state, resolved)
        filtered = {e.value for e in allowed_events(state, wait_kind=wrong_kind)}
        assert filtered == {"cancel", "deadline_exceeded", "finish_error"}
        assert can_transition(state, "cancel", wait_kind=wrong_kind)
        assert can_transition(state, "deadline_exceeded", wait_kind=wrong_kind)
        assert all(not can_transition(state, e2[0]) for e2 in KINDS.values() if e2[0] not in events)


def test_fsm_map_kind_rows():
    assert fsm_map.WAIT_KIND_RUN_STATES == {k: s.value for k, s in WAIT_KIND_STATES.items()}
    for kind, state in WAIT_KIND_STATES.items():
        assert state.value in fsm_map.RUN_STATES
    # F-25: only derivable kinds are bound to a task state; all other
    # waiting rows carry their kind explicitly in snapshots.
    assert fsm_map.WAIT_KIND_TASK_EQUIVALENTS == {
        "dependency": ("BLOCKED", "CREATED", "PLANNED", "RETRY", "VALIDATED"), "input": ("CHANGES_REQUESTED",)}
    # canonical rows unchanged: snapshots pinned to TABLE_VERSION stay valid
    assert fsm_map.MAPPING["CREATED"]["run"] == "waiting"


def test_snapshot_restore_preserves_wait_kind():
    # F-10 regress: a run in a kind state restored through the task layer must
    # not collapse to legacy `waiting` (where any caller-asserted kind's
    # resolution would be accepted).
    # F-41: CREATED binds to dependency; every other kind refuses, even with a correct digest.
    for kind in WAIT_KINDS:
        if kind != "dependency":
            with pytest.raises(ValueError):
                fsm_map.persist_state("CREATED", wait_kind=kind)
            with pytest.raises(ValueError):
                fsm_map.restore_state({"table_version": fsm_map.TABLE_VERSION, "task_state": "CREATED",
                                       "wait_kind": kind, "snapshot_digest": fsm_map._snapshot_digest("CREATED", kind)})
    kind = "dependency"
    saved = fsm_map.persist_state("CREATED", wait_kind=kind)
    assert saved["table_version"] == fsm_map.TABLE_VERSION and saved["task_state"] == "CREATED" and saved["wait_kind"] == kind and saved["snapshot_digest"]
    restored = fsm_map.restore_state(saved)
    assert restored["run"] == f"waiting_{kind}"
    assert fsm_map.readiness("CREATED", wait_kind=kind)["run"] == f"waiting_{kind}"
    assert from_task_state("CREATED", wait_kind=kind) is WAIT_KIND_STATES[kind]
    wrong_event = next(r for (k2, (_, r, _)) in KINDS.items() if k2 != kind)
    wrong_kind = next(k for k in WAIT_KINDS if k != kind)
    with pytest.raises(SwarmError):
        next_state(restored["run"], wrong_event, wait_kind=wrong_kind)
    with pytest.raises(SwarmError):
        next_state(restored["run"], KINDS[kind][1])
    assert fsm_map.persist_state("CREATED", run_state="waiting_dependency")["wait_kind"] == "dependency"
    # F-6/F-7: a matching wait_kind/run_state pair agrees on the kind.
    assert fsm_map.persist_state("CREATED", wait_kind="dependency", run_state="waiting_dependency")["wait_kind"] == "dependency"
    _saved = fsm_map.persist_state("CREATED", wait_kind="dependency", run_state="waiting_dependency")
    assert fsm_map.restore_state(_saved)["run"] == "waiting_dependency"
    # F-25: a relabelled snapshot (stale digest) and BLOCKED relabel both refuse.
    _tampered = {**_saved, "wait_kind": "input"}
    with pytest.raises(ValueError):
        fsm_map.restore_state(_tampered)
    with pytest.raises(ValueError):
        fsm_map.persist_state("BLOCKED", wait_kind="input")  # BLOCKED binds to dependency
    assert fsm_map.restore_state(fsm_map.persist_state("CREATED", run_state="waiting_dependency"))["run"] == "waiting_dependency"
    # F-9: the restored kind state re-derives its per-kind deadline.
    assert wait_deadline_s(
        fsm_map.restore_state(fsm_map.persist_state("CREATED", run_state="waiting_dependency"))["run"]
    ) == validated_wait_deadlines()["dependency"]
    # F-3/F-8: waiting-row snapshots always record a concrete kind; a
    # kind-less two-key snapshot and a fabricated explicit-None snapshot
    # alike refuse rather than collapsing a kind-scoped wait to legacy
    # `waiting` (any caller-asserted kind's direct resolution, no deadline).
    # F-49/F-50: kind-less persist derives the bound kind; PLANNED persists as waiting_dependency.
    assert fsm_map.persist_state("BLOCKED")["wait_kind"] == "dependency"
    assert fsm_map.persist_state("PLANNED", wait_kind="dependency")["wait_kind"] == "dependency"
    assert fsm_map.readiness("PLANNED", wait_kind="dependency")["run"] == "waiting_dependency"
    with pytest.raises(ValueError):
        fsm_map.restore_state(
            {"table_version": fsm_map.TABLE_VERSION, "task_state": "BLOCKED",
             "wait_kind": None})
    # F-53: legacy two-key snapshots migrate to the bound kind / canonical row.
    assert fsm_map.restore_state(
        {"table_version": fsm_map.TABLE_VERSION, "task_state": "BLOCKED"})["run"] == "waiting_dependency"
    assert fsm_map.restore_state(
        {"table_version": fsm_map.TABLE_VERSION, "task_state": "DONE"})["run"] == "completed"
    assert fsm_map.restore_state(fsm_map.persist_state("DONE"))["run"] == "completed"
    assert from_task_state("PLANNED", deps_met=False, wait_kind="dependency") is RunState.WAITING_DEPENDENCY
    # F-57: PLANNED+dependency is the deps-unmet variant even with deps_met=True.
    assert from_task_state("PLANNED", deps_met=True, wait_kind="dependency") is RunState.WAITING_DEPENDENCY
    assert from_task_state("RETRY", deps_met=True, wait_kind="dependency") is RunState.WAITING_DEPENDENCY
    # F-21: a valid kind on a non-waiting projection fails closed, not discarded.
    for _ts, _kw in (("IN_PROGRESS", {}), ("DONE", {}), ("PLANNED", {"deps_met": True})):
        with pytest.raises(SwarmError):
            from_task_state(_ts, wait_kind="bus", **_kw)
    with pytest.raises(SwarmError):
        from_task_state("BLOCKED", wait_kind="napping")
    for bad_call in (lambda: fsm_map.persist_state("BLOCKED", wait_kind="napping"),
                     lambda: fsm_map.restore_state({"table_version": fsm_map.TABLE_VERSION,
                                                     "task_state": "BLOCKED", "wait_kind": "napping"}),
                     lambda: fsm_map.restore_state({"table_version": fsm_map.TABLE_VERSION,
                                                     "task_state": "BLOCKED", "wait_kind": "bus",
                                                     "run_state": "waiting_input"})):
        with pytest.raises(ValueError):
            bad_call()


def test_registry_carries_kind_states_and_only_lifecycle_churns():
    from swarm import loop_contract

    reg = loop_contract.build_registry()
    states = reg["tables"]["swarm.lifecycle"]["states"]
    for state in WAIT_KIND_STATES.values():
        assert state.value in states
    on_disk = loop_contract.load_registry()
    for tid in ("swarm.taskstore", "swarm.workflow", "swarm.workbook", "swarm.workpool"):
        assert reg["tables"][tid]["digest"] == on_disk["tables"][tid]["digest"], tid
    # F6: the lifecycle digest on disk must be the rebuilt digest, the whole
    # rebuilt document must equal the on-disk document, and the rebuilt
    # lifecycle transitions must be in canonical (from, event, to) order —
    # a rebuild-order drift fails here instead of in the registry check.
    assert reg["tables"]["swarm.lifecycle"]["digest"] == on_disk["tables"]["swarm.lifecycle"]["digest"]
    assert reg["digest"] == on_disk["digest"]
    assert loop_contract.build_registry()["digest"] == reg["digest"]  # deterministic rebuild
    transitions = reg["tables"]["swarm.lifecycle"]["transitions"]
    assert transitions == sorted(transitions, key=lambda r: (r["from"], r["event"], r["to"]))
    assert fsm_map.TABLE_VERSION == reg["mapping"]["version"]


def test_telemetry_resolves_from_kind_state_entered_via_telemetry(tmp_path):
    # F-26/F-48: a run refined to WAITING_BUS by telemetry itself resolves
    # via telemetry with the kind derived from the (kind) state, without
    # a caller wait_kind; a mismatched caller kind still refuses (F-32).
    from swarm.telemetry import Telemetry

    tel = Telemetry(root=tmp_path, tee=False, live=False)
    tel.run_queued("r1.a1", "agent", waiting_on_deps=True)
    assert tel.transition("r1.a1", "await_bus", wait_kind="bus") is RunState.WAITING_BUS
    with pytest.raises(SwarmError):
        tel.transition("r1.a1", "bus_resolved", wait_kind="input")
    assert tel.transition("r1.a1", "bus_resolved") is RunState.RUNNING


def test_telemetry_refuses_caller_kind_conflicting_with_recorded_kind(tmp_path):
    # F-32: a caller-asserted wait_kind disagreeing with the recorded kind
    # (legacy WAITING) or the kind state's own kind must refuse — the
    # recorded kind must not silently override the caller's assertion and
    # enter/resolve that kind anyway. Refusals leave state untouched, and
    # the uncounted refine+resolve path records no entry.
    from swarm.telemetry import Telemetry

    tel = Telemetry(root=tmp_path, tee=False, live=False)
    reset_wait_kind_entry_counts()
    tel.run_queued("r1.a1", "agent", waiting_on_deps=True)  # WAITING, recorded dependency
    with pytest.raises(SwarmError) as ei:
        tel.transition("r1.a1", "deps_satisfied", wait_kind="bus")
    assert ei.value.code == ErrorCode.E_CONTRACT
    # F-16 refine-first: direct resolution from legacy WAITING is illegal;
    # refine via await_dependency (recorded kind), then resolve.
    assert tel.transition("r1.a1", "await_dependency", wait_kind="dependency") is RunState.WAITING_DEPENDENCY
    assert tel.transition("r1.a1", "deps_satisfied") is RunState.QUEUED

    tel.run_queued("r2.a1", "agent")
    tel.run_started("r2.a1")
    with pytest.raises(SwarmError):
        tel.transition("r2.a1", "await_input", wait_kind="bus")  # F-26: mismatched kind refuses from running
    assert tel.transition("r2.a1", "await_bus", wait_kind="bus") is RunState.WAITING_BUS
    with pytest.raises(SwarmError):
        tel.transition("r2.a1", "bus_resolved", wait_kind="input")  # pre-fix: silently resolved as bus
    assert tel.transition("r2.a1", "bus_resolved", wait_kind="bus") is RunState.RUNNING


def test_telemetry_refuses_caller_kind_resolution_without_recorded_kind(tmp_path):
    # F-34: a WAITING run with no recorded kind (wait_kind is None) must
    # not be resumed by a caller-asserted kind alone — telemetry must not
    # synthesize await_bus+bus_resolved from it. The run first refines
    # explicitly via await_bus (recording the kind state), then resolves.
    from swarm.telemetry import Telemetry

    tel = Telemetry(root=tmp_path, tee=False, live=False)
    tel.run_queued("r1.a1", "agent")
    tel.run_started("r1.a1")
    tel.transition("r1.a1", "await_input", wait_kind="input")  # WAITING, recorded input by default
    tel._runs["r1.a1"].wait_kind = None  # kind absent, as a kind-less entry leaves it
    with pytest.raises(SwarmError) as ei:
        tel.transition("r1.a1", "bus_resolved", wait_kind="bus")
    assert ei.value.code == ErrorCode.E_CONTRACT
    assert tel.snapshot()["runs"][0]["state"] == "waiting_input"
    # F-40: an `await_*` refinement from a kind-less WAITING is equally
    # caller-asserted and must refuse, not record the asserted kind.
    with pytest.raises(SwarmError):
        tel.transition("r1.a1", "await_bus", wait_kind="bus")
    assert tel.snapshot()["runs"][0]["state"] == "waiting_input"


def test_telemetry_exotic_wait_kind_refuses_as_contract(tmp_path):
    # F-52: an object whose __repr__/__str__ raise must surface as SwarmError(E_CONTRACT).
    from swarm.telemetry import Telemetry

    class _Exotic:
        def __str__(self): raise RuntimeError("boom")
        def __repr__(self): raise RuntimeError("boom")

    tel = Telemetry(root=tmp_path, tee=False, live=False)
    tel.run_queued("r1.a1", "agent")
    with pytest.raises(SwarmError) as ei:
        tel.transition("r1.a1", "slot_acquired", wait_kind=_Exotic())
    assert ei.value.code == ErrorCode.E_CONTRACT


def test_gate_canonicalises_exotic_wait_kinds():
    # F-27: exotic str-subclass kinds refuse as E_CONTRACT / False at every
    # gate entry point, never leak __eq__/__hash__ errors, never alias.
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
        assert can_transition("waiting_input", "input_received", wait_kind=bad) is False
        with pytest.raises(SwarmError):
            next_state("waiting_input", "input_received", wait_kind=bad)
        with pytest.raises(SwarmError):
            allowed_events("waiting_input", wait_kind=bad)
        with pytest.raises(SwarmError):
            from_task_state("BLOCKED", wait_kind=bad)
    # benign subclass canonicalises and works through the gate
    assert next_state("waiting_bus", "bus_resolved", wait_kind=_BenignStr("bus")) is RunState.RUNNING
    assert from_task_state("CREATED", wait_kind=_BenignStr("dependency")) is RunState.WAITING_DEPENDENCY
    with pytest.raises(SwarmError):
        from_task_state("BLOCKED", wait_kind=_BenignStr("bus"))
