"""Runtime lifecycle state machine for one run attempt (a projection over the Task Store, never a replacement).

A run is one attempt (`run_id = "<task_id>.a<attempt>"`). A retry is a NEW run that starts at `queued`, so terminal
states have no exits. `stalled` is not a state: it is `running` with `since_activity_s > stall_after_s`.
"""
from __future__ import annotations

import json
import math
import threading
from collections.abc import Mapping
from enum import Enum
from pathlib import Path

from .errors import ErrorCode, SwarmError
from .fsm import allowed as _fsm_allowed


class RunState(str, Enum):
    WAITING = "waiting"  # legacy unsorted entry; refined into a wait-kind state via `await_*`
    WAITING_DEPENDENCY = "waiting_dependency"
    WAITING_INPUT = "waiting_input"
    WAITING_REALM = "waiting_realm"
    WAITING_FOREIGN = "waiting_foreign"
    WAITING_BUS = "waiting_bus"
    WAITING_PLANE = "waiting_plane"
    QUEUED = "queued"
    STARTING = "starting"
    RUNNING = "running"
    HANDING_OFF = "handing_off"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


class RunEvent(str, Enum):
    DEPS_SATISFIED = "deps_satisfied"
    SLOT_ACQUIRED = "slot_acquired"
    PROCESS_STARTED = "process_started"
    AWAIT_INPUT = "await_input"
    AWAIT_DEPENDENCY = "await_dependency"
    AWAIT_REALM = "await_realm"
    AWAIT_FOREIGN = "await_foreign"
    AWAIT_BUS = "await_bus"
    AWAIT_PLANE = "await_plane"
    INPUT_RECEIVED = "input_received"
    REALM_RESOLVED = "realm_resolved"
    FOREIGN_RESOLVED = "foreign_resolved"
    BUS_RESOLVED = "bus_resolved"
    PLANE_RESOLVED = "plane_resolved"
    BEGIN_HANDOFF = "begin_handoff"
    HANDOFF_DONE = "handoff_done"
    FINISH_OK = "finish_ok"
    FINISH_ERROR = "finish_error"
    CANCEL = "cancel"
    DEADLINE_EXCEEDED = "deadline_exceeded"


WAIT_DEPENDENCY = "dependency"
WAIT_INPUT = "input"
WAIT_REALM = "realm"
WAIT_FOREIGN = "foreign"
WAIT_BUS = "bus"
WAIT_PLANE = "plane"
WAIT_KINDS = (WAIT_DEPENDENCY, WAIT_INPUT, WAIT_REALM, WAIT_FOREIGN, WAIT_BUS, WAIT_PLANE)

#: wait_kind -> its first-class run state (U1/D02, additive over legacy `waiting`).
WAIT_KIND_STATES: dict[str, RunState] = {
    WAIT_DEPENDENCY: RunState.WAITING_DEPENDENCY,
    WAIT_INPUT: RunState.WAITING_INPUT,
    WAIT_REALM: RunState.WAITING_REALM,
    WAIT_FOREIGN: RunState.WAITING_FOREIGN,
    WAIT_BUS: RunState.WAITING_BUS,
    WAIT_PLANE: RunState.WAITING_PLANE,
}
WAIT_KIND_OF_STATE: dict[RunState, str] = {state: kind for kind, state in WAIT_KIND_STATES.items()}

TERMINAL_STATES = frozenset({RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED, RunState.TIMED_OUT})

#: The run statechart: `transitions` is state -> {event: next state} (event order is table order), `waitKinds`
#: names each wait kind's `await_*` entry event and its resolution event.
_CHART_FALLBACK: dict = {
    "waitKinds": {
        "dependency": {"entry": "await_dependency", "resolved": "deps_satisfied"},
        "input": {"entry": "await_input", "resolved": "input_received"},
        "realm": {"entry": "await_realm", "resolved": "realm_resolved"},
        "foreign": {"entry": "await_foreign", "resolved": "foreign_resolved"},
        "bus": {"entry": "await_bus", "resolved": "bus_resolved"},
        "plane": {"entry": "await_plane", "resolved": "plane_resolved"},
    },
    "transitions": {
        "waiting": {"cancel": "cancelled", "deadline_exceeded": "timed_out", "finish_error": "failed", "await_dependency": "waiting_dependency", "await_input": "waiting_input", "await_realm": "waiting_realm", "await_foreign": "waiting_foreign", "await_bus": "waiting_bus", "await_plane": "waiting_plane"},
        "waiting_dependency": {"deps_satisfied": "queued", "cancel": "cancelled", "deadline_exceeded": "timed_out", "finish_error": "failed"},
        "waiting_input": {"input_received": "running", "cancel": "cancelled", "deadline_exceeded": "timed_out", "finish_error": "failed"},
        "waiting_realm": {"realm_resolved": "running", "cancel": "cancelled", "deadline_exceeded": "timed_out", "finish_error": "failed"},
        "waiting_foreign": {"foreign_resolved": "running", "cancel": "cancelled", "deadline_exceeded": "timed_out", "finish_error": "failed"},
        "waiting_bus": {"bus_resolved": "running", "cancel": "cancelled", "deadline_exceeded": "timed_out", "finish_error": "failed"},
        "waiting_plane": {"plane_resolved": "running", "cancel": "cancelled", "deadline_exceeded": "timed_out", "finish_error": "failed"},
        "queued": {"slot_acquired": "starting", "cancel": "cancelled", "deadline_exceeded": "timed_out"},
        "starting": {"process_started": "running", "finish_error": "failed", "cancel": "cancelled", "deadline_exceeded": "timed_out"},
        "running": {"begin_handoff": "handing_off", "finish_ok": "completed", "finish_error": "failed", "cancel": "cancelled", "deadline_exceeded": "timed_out", "await_dependency": "waiting_dependency", "await_input": "waiting_input", "await_realm": "waiting_realm", "await_foreign": "waiting_foreign", "await_bus": "waiting_bus", "await_plane": "waiting_plane"},
        "handing_off": {"handoff_done": "completed", "finish_error": "failed", "cancel": "cancelled", "deadline_exceeded": "timed_out"},
        "completed": {}, "failed": {}, "cancelled": {}, "timed_out": {},
    },
}


def _load_chart() -> dict:
    try:
        chart = json.loads((Path(__file__).parent / "continuum" / "charts" / "run.chart.json").read_text(encoding="utf-8"))
        if not isinstance(chart, dict) or not isinstance(chart.get("transitions"), dict) or not isinstance(chart.get("waitKinds"), dict):
            raise ValueError("malformed run chart")
        return chart
    except (OSError, ValueError):
        return _CHART_FALLBACK


_CHART = _load_chart()

#: (state, event) -> next state. `waiting` is further constrained by `wait_kind` (see `_WAIT_KIND_REQUIRED`).
#: Legacy `waiting` only refines into a kind state (`await_*`, gated by a matching wait_kind, F-66/F-72) or exits:
#: it has NO direct resolution edges (F-24/F-26). A kind state is entered from `waiting` or `running`.
TRANSITIONS: dict[tuple[RunState, RunEvent], RunState] = {
    (RunState(source), RunEvent(event)): RunState(target)
    for source, edges in _CHART["transitions"].items()
    for event, target in edges.items()
}

#: Entry event -> kind (from `waiting` gated by kind; from `running` the
#: event names the kind and only a mismatched explicit kind refuses).
_ENTRY_EVENTS: dict[RunEvent, str] = {RunEvent(row["entry"]): kind for kind, row in _CHART["waitKinds"].items()}

#: Kind -> the event that resolves its kind state.
_RESOLUTION_EVENTS: dict[str, RunEvent] = {kind: RunEvent(row["resolved"]) for kind, row in _CHART["waitKinds"].items()}

#: Events from `waiting` that are only legal for one wait kind (resolution and
#: wait-kind entry alike; gating applies only from `waiting` itself).
_WAIT_KIND_REQUIRED: dict[RunEvent, str] = {
    **{event: kind for kind, event in _RESOLUTION_EVENTS.items()},
    **_ENTRY_EVENTS,
}

#: Default per-kind wait deadlines, seconds (validated data; see
#: `validated_wait_deadlines`). Input waits on a human, hence the longest.
DEFAULT_WAIT_DEADLINES_S: dict[str, float] = {
    WAIT_DEPENDENCY: 3600.0,
    WAIT_INPUT: 86400.0,
    WAIT_REALM: 1800.0,
    WAIT_FOREIGN: 1800.0,
    WAIT_BUS: 600.0,
    WAIT_PLANE: 1800.0,
}


def _safe_str(value: object) -> str:
    try:
        return str(value)
    except Exception:  # noqa: BLE001 - exotic __str__ must not mask the contract error
        return f"<{type(value).__name__}>"


def _safe_repr(value: object) -> str:
    try:
        return repr(value)
    except Exception:  # noqa: BLE001
        return f"<{type(value).__name__}>"


def _validate_deadline_s(wait_kind: str, value: object) -> float:
    try:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            converted = None
        else:
            # Positivity/finiteness are checked on the converted plain
            # float, never on the caller's object: a subclass overriding
            # __le__/__lt__ to lie cannot smuggle a negative deadline in.
            converted = float(value)
            if not math.isfinite(converted) or converted <= 0:
                converted = None
    except Exception:  # noqa: BLE001 - exotic subclass / huge int must refuse as E_CONTRACT, never leak
        converted = None
    if converted is None:
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"wait deadline for {wait_kind!r} must be a positive finite number of seconds, got {_safe_repr(value)}",
                         wait_kind=wait_kind, deadline_s=_safe_str(value))
    return converted


def _canonical_wait_kind(value: object, *, allow_state: bool = True) -> str | None:
    """Canonical plain-str wait kind for `value`, or None when unknown/exotic.

    Cross-checks the caller's hash against the underlying plain str
    value (an exotic str subclass raising from its hash refuses, never
    leaks); the kind is then matched by the plain str value only -- the
    caller's `__eq__` is never consulted, so a subclass whose `__eq__`
    lies cannot alias another kind, whatever the check ordering (F-4).
    The result is always a canonical `WAIT_KINDS` plain str, safe to
    hash into the deadline tables."""
    try:
        if isinstance(value, RunState):
            return WAIT_KIND_OF_STATE.get(value) if allow_state else None
        if not isinstance(value, str):
            return None
        plain = str.__str__(value)
        value_hash = hash(value)
        if value_hash != hash(plain):
            return None
        # F-43: deterministic refusal -- a hash colliding with a *different*
        # kind refuses outright, even if that hash also matches `plain`
        # (plain-string hash collision), so ordering can never alias it.
        if any(cand != plain and value_hash == hash(cand) for cand in WAIT_KINDS):
            return None
        if (known := next((cand for cand in WAIT_KINDS if cand == plain), None)) is not None:
            return known
        if not allow_state:
            return None
        state = RunState(plain)
        if state.value == plain:
            return WAIT_KIND_OF_STATE.get(state)
        return None
    except Exception:  # noqa: BLE001 - exotic subclass dunders refuse as an unknown kind
        return None


def validated_wait_deadlines(overrides: object = None) -> dict[str, float]:
    """All six kind deadlines: defaults merged with validated `overrides`
    (kind -> positive seconds). Invalid config refuses loudly."""
    out = dict(DEFAULT_WAIT_DEADLINES_S)
    if overrides is None:
        return out
    if not isinstance(overrides, Mapping):
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"wait deadline overrides must be a mapping kind -> seconds, got {type(overrides).__name__}")
    try:
        items = list(overrides.items())
    except Exception as exc:  # noqa: BLE001 - a hostile mapping refuses loudly, never leaks its own error
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"wait deadline overrides mapping could not be read: {_safe_str(exc)}") from exc

    def override(kind: object, value: object) -> tuple[str, float]:
        canonical = _canonical_wait_kind(kind, allow_state=False)
        if canonical is None:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"unknown wait kind {_safe_repr(kind)} in deadline config; expected one of {list(WAIT_KINDS)}",
                             wait_kind=_safe_str(kind))
        return canonical, _validate_deadline_s(canonical, value)

    out.update(override(kind, value) for kind, value in items)
    return out


def wait_deadline_s(wait_kind: str | RunState, overrides: object = None) -> float:
    """Configured deadline (seconds) for a wait kind (`"bus"`), its run
    state enum, or that state's string value (`"waiting_bus"` — the form
    persisted states arrive in). Legacy unsorted `waiting` (enum or
    string) has no single deadline and refuses. Single-kind lookup
    skips override keys that do not canonicalise to the queried kind
    (exotic keys included); `validated_wait_deadlines` instead refuses
    any non-canonical key in the whole config (F-1)."""
    kind = _canonical_wait_kind(wait_kind)
    if kind is None:
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"unknown wait kind {_safe_repr(wait_kind)}; expected one of {list(WAIT_KINDS)} or a wait-kind run state",
                         wait_kind=_safe_str(wait_kind))
    if overrides is None:
        return DEFAULT_WAIT_DEADLINES_S[kind]
    if not isinstance(overrides, Mapping):
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"wait deadline overrides must be a mapping kind -> seconds, got {type(overrides).__name__}")
    # Single-kind lookup: canonicalise keys by iterating items (never
    # `overrides.get(kind)`, whose dict lookup can match a hostile
    # always-equal/unhashable-exotic key and return its value for this
    # kind, bypassing canonicalisation) -- an invalid override for an
    # unrelated kind must not fail a valid query for this one.
    try:
        items = list(overrides.items())
    except Exception as exc:  # noqa: BLE001 - a hostile mapping refuses loudly, never leaks its own error
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"wait deadline overrides mapping could not be read: {_safe_str(exc)}") from exc

    return next((_validate_deadline_s(kind, value) for raw_kind, value in items
                 if _canonical_wait_kind(raw_kind, allow_state=False) == kind),
                DEFAULT_WAIT_DEADLINES_S[kind])


#: Per-kind entry counter (U1): incremented in `next_state` on entry to a
#: wait-kind state. Process-local by design; `wait_kind_entry_counts` snapshots it.
_WAIT_KIND_ENTRY_COUNTS: dict[str, int] = {kind: 0 for kind in WAIT_KINDS}
_WAIT_KIND_COUNTS_LOCK = threading.Lock()


def wait_kind_entry_counts() -> dict[str, int]:
    """Snapshot copy of per-kind entry counts (all six kinds, zero-initialised)."""
    with _WAIT_KIND_COUNTS_LOCK:
        return dict(_WAIT_KIND_ENTRY_COUNTS)


def reset_wait_kind_entry_counts(counts: Mapping[str, int] | None = None) -> None:
    """Zero the per-kind entry counts, or restore a `wait_kind_entry_counts`
    snapshot into them. Restoration lets walks/replays (e.g. conformance
    random walks in the same process) leave the counters exactly as found
    instead of polluting production metrics; `next_state(count_entry=False)`
    avoids counting in the first place."""
    if counts is None:
        restored = {kind: 0 for kind in WAIT_KINDS}
    else:
        if not isinstance(counts, Mapping):
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"wait-kind entry count snapshot must be a mapping, got {type(counts).__name__}")
        try:
            items = list(counts.items())
        except Exception as exc:  # noqa: BLE001 - a hostile mapping refuses loudly, never leaks its own error
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"wait-kind entry count snapshot mapping could not be read: {_safe_str(exc)}") from exc

        def snapshot_row(kind: object, value: object) -> tuple[str, int]:
            # Canonicalise the key exactly as deadline config does: an
            # unhashable/always-equal str subclass must refuse as
            # E_CONTRACT (never leak TypeError hashing the raw key, never
            # insert a spurious non-canonical counter key).
            canonical = _canonical_wait_kind(kind, allow_state=False)
            try:
                if canonical is None or isinstance(value, bool) or not isinstance(value, int):
                    invalid, plain_value = True, 0
                else:
                    plain_value = int(value)
                    invalid = plain_value < 0
            except Exception:  # noqa: BLE001 - exotic subclass conversions refuse as E_CONTRACT
                invalid, plain_value = True, 0
            if invalid or canonical is None:
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"invalid wait-kind entry count {_safe_repr(kind)}={_safe_repr(value)} in snapshot",
                                 wait_kind=_safe_str(kind))
            return canonical, plain_value

        restored = {kind: 0 for kind in WAIT_KINDS}
        restored.update(snapshot_row(kind, value) for kind, value in items)
    with _WAIT_KIND_COUNTS_LOCK:
        _WAIT_KIND_ENTRY_COUNTS.update(restored)

#: E3: fsm-native projection of TRANSITIONS (state -> legal events), derived
#: programmatically so TRANSITIONS stays the single source of truth. It backs only the
#: pair-membership sub-check in can_transition; wait_kind gating and the SwarmError
#: contract in next_state are unchanged (require_legal raises ValueError and knows no
#: wait_kind, so it cannot serve as that guard).
_FSM_EVENT_TABLE: dict[RunState, frozenset[RunEvent]] = {
    st: frozenset(ev for (src, ev) in TRANSITIONS if src is st) for st in RunState
}


def _coerce_state(state: RunState | str) -> RunState:
    try:
        return RunState(state)
    except ValueError:
        raise SwarmError(ErrorCode.E_CONTRACT, f"unknown run state {state!r}; known: {[s.value for s in RunState]}",
                         state=str(state)) from None


def _coerce_event(event: RunEvent | str) -> RunEvent:
    try:
        return RunEvent(event)
    except ValueError:
        raise SwarmError(ErrorCode.E_CONTRACT, f"unknown run event {event!r}; known: {[e.value for e in RunEvent]}",
                         event=str(event)) from None


def _check_wait_kind(wait_kind: object) -> str | None:
    """Canonical plain-str wait kind (or None), refusing unknown/exotic
    values as SwarmError(E_CONTRACT) -- never leaking their __eq__/__hash__."""
    if wait_kind is None:
        return None
    canonical = _canonical_wait_kind(wait_kind, allow_state=False)
    if canonical is None:
        raise SwarmError(ErrorCode.E_CONTRACT, f"unknown wait_kind {_safe_repr(wait_kind)}; expected one of {list(WAIT_KINDS)} or None",
                         wait_kind=_safe_str(wait_kind))
    return canonical


def _resolution_refused(st: RunState, ev: RunEvent, wait_kind: str | None) -> bool:
    """True for a kind state's resolution event without that state's own kind: the gate is not opt-in by omission.
    The other exits of a kind state (cancel/deadline/finish_error) stay kind-agnostic, mirroring `waiting`."""
    kind_of_st = WAIT_KIND_OF_STATE.get(st)
    return kind_of_st is not None and ev is _RESOLUTION_EVENTS[kind_of_st] and wait_kind != kind_of_st


def allowed_events(state: RunState | str, *, wait_kind: str | None = None) -> list[RunEvent]:
    """Events legal from `state`, in table order. For `waiting`, kind-specific entry events are listed only with their
    matching `wait_kind` (F-58: `wait_kind=None` hides them, exactly as `can_transition` refuses them).
    Legacy `waiting` never lists a resolution event (F-16/F-24/F-40): refine via `await_*` first. For a wait-kind state
    the resolution is listed only with that state's own kind (None hides it): its kind is derivable from the state, so the
    enumerator must never advertise an event `can_transition` refuses for omission. From `running`, an `await_*` entry
    is listed only with its matching `wait_kind` (the kind must be bound explicitly, F-42)."""
    st = _coerce_state(state)
    wait_kind = _check_wait_kind(wait_kind)

    def listed(ev: RunEvent) -> bool:
        if st is RunState.WAITING:
            need = _WAIT_KIND_REQUIRED.get(ev)
            return need is None or wait_kind == need
        if st is RunState.RUNNING and ev in _ENTRY_EVENTS:
            return wait_kind == _ENTRY_EVENTS[ev]
        return not _resolution_refused(st, ev, wait_kind)

    return [ev for src, ev in TRANSITIONS if src is st and listed(ev)]


def can_transition(state: RunState | str, event: RunEvent | str, *, wait_kind: str | None = None) -> bool:
    """True when `event` is legal from `state`. Legacy `waiting` has NO direct resolution edges (F-16/F-24/F-40):
    refine via `await_*` into the kind state first, then its resolution event needs that state's kind explicitly.
    From `running`, an `await_*` entry likewise needs the matching `wait_kind` explicitly (None/currently bound
    by target state alone is not accepted, F-42); any other `wait_kind` (including None) makes them illegal."""
    try:
        st, ev = _coerce_state(state), _coerce_event(event)
        wait_kind = _check_wait_kind(wait_kind)
    except SwarmError:
        return False
    if not _fsm_allowed(_FSM_EVENT_TABLE, st, ev):
        return False
    if st is RunState.WAITING:
        need = _WAIT_KIND_REQUIRED.get(ev)
        if need is not None and wait_kind != need:
            return False
    elif st is RunState.RUNNING and ev in _ENTRY_EVENTS:
        # F-42: `running --await_*--> waiting_*` requires the matching
        # explicit wait_kind; omission/mismatch refuses instead of letting
        # a caller-asserted (or absent) kind park the run unsorted.
        if wait_kind != _ENTRY_EVENTS[ev]:
            return False
    elif _resolution_refused(st, ev, wait_kind):
        return False
    return True


def next_state(state: RunState | str, event: RunEvent | str, *, wait_kind: str | None = None,
               count_entry: bool = True) -> RunState:
    """The state after `event`, or `SwarmError(E_CONTRACT)` naming the state, the event and the allowed events.
    Landing in a wait-kind state counts as a per-kind entry unless
    `count_entry=False` (test walks / replays of the same transition)."""
    st, ev = _coerce_state(state), _coerce_event(event)
    wait_kind = _check_wait_kind(wait_kind)
    if not can_transition(st, ev, wait_kind=wait_kind):
        allowed = [e.value for e in allowed_events(st, wait_kind=wait_kind)]
        why = ""
        if st is RunState.WAITING and ev in _WAIT_KIND_REQUIRED and (st, ev) not in TRANSITIONS:
            why = " (direct resolution from legacy 'waiting' is illegal: refine via its await_* entry into the kind state first)"
        elif st is RunState.WAITING and ev in _WAIT_KIND_REQUIRED and (st, ev) in TRANSITIONS:
            why = f" (event requires wait_kind={_WAIT_KIND_REQUIRED[ev]!r}, got {wait_kind!r})"
        elif _resolution_refused(st, ev, wait_kind):
            why = f" (event from {st.value!r} requires wait_kind={WAIT_KIND_OF_STATE[st]!r}, got {wait_kind!r})"
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"illegal run transition: state {st.value!r} cannot handle event {ev.value!r}{why}; "
            f"allowed events: {allowed or 'none (terminal state)'}",
            state=st.value, event=ev.value, allowed=allowed, wait_kind=wait_kind,
        )
    target = TRANSITIONS[(st, ev)]  # F-40: no bypass -- can_transition above already refused every non-table pair
    kind = WAIT_KIND_OF_STATE.get(target)
    if kind is not None and count_entry:
        with _WAIT_KIND_COUNTS_LOCK:
            _WAIT_KIND_ENTRY_COUNTS[kind] += 1
    return target


def is_terminal(state: RunState | str) -> bool:
    return _coerce_state(state) in TERMINAL_STATES


_TASK_TO_RUN: dict[str, RunState] = {
    "CLAIMED": RunState.STARTING,
    "IN_PROGRESS": RunState.RUNNING,
    "IN_REVIEW": RunState.COMPLETED,
    "APPROVED": RunState.COMPLETED,
    "DONE": RunState.COMPLETED,
    "FAILED": RunState.FAILED,
    "ESCALATED": RunState.FAILED,
    "CANCELLED": RunState.CANCELLED,
    "BLOCKED": RunState.WAITING,
}


def _canonical_task_name(value: object) -> str | None:
    """Canonical plain-str task name, or None for exotic/non-str values (F-42).

    Mirrors `_canonical_wait_kind`: consults the caller's hash (an exotic
    str subclass raising from it refuses, never leaks) and returns the plain
    str, so a lying `__eq__` cannot alias another row."""
    try:
        if isinstance(value, Enum):
            value = value.value
        if not isinstance(value, str):
            return None
        plain = str.__str__(value)
        if hash(value) != hash(plain):
            return None
    except Exception:  # noqa: BLE001 - exotic subclass dunders refuse as unknown
        return None
    return plain


def from_task_state(task_state: str, *, deps_met: bool = True, wait_kind: str | None = None) -> RunState:
    """Project a Task Store state onto a `RunState`. PLANNED and RETRY are `queued` once dependencies are met, else
    `waiting`; every other state (CREATED, VALIDATED, CHANGES_REQUESTED, ...) is `waiting`.
    When the projection lands on legacy `waiting` and `wait_kind` is given, it refines to that kind's
    first-class state (the kind cannot be recovered from the task state alone, so snapshot/restore
    through the task layer must carry it — see `swarm.fsm_map.persist_state`)."""
    name = _canonical_task_name(task_state)
    if name is None:
        raise SwarmError(ErrorCode.E_CONTRACT, f"task_state must be a string, got {type(task_state).__name__}")
    wait_kind = _check_wait_kind(wait_kind)
    # F-56: unknown task states fail closed (as fsm_map does) instead of
    # projecting to legacy WAITING (no per-kind deadline) or, with an
    # asserted kind, to that kind's state.
    _known = set(_TASK_TO_RUN) | {"CREATED", "VALIDATED", "PLANNED", "RETRY", "CHANGES_REQUESTED"}
    if name not in _known:
        raise SwarmError(ErrorCode.E_CONTRACT, f"unknown task_state {_safe_repr(task_state)}; known: {sorted(_known)}")
    # F-57: PLANNED/RETRY with wait_kind='dependency' is its deps-unmet
    # waiting variant (as fsm_map._require_waiting_row allows), whatever
    # deps_met says; any other kind on them mismatches the bound kind.
    if name in ("PLANNED", "RETRY") and wait_kind is not None:
        if wait_kind != WAIT_DEPENDENCY:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"wait_kind {wait_kind!r} does not bind task_state {name!r}; its derivable kind is {WAIT_DEPENDENCY!r}",
                             wait_kind=wait_kind)
        return WAIT_KIND_STATES[wait_kind]
    if name == "PLANNED" or name == "RETRY":
        base = RunState.QUEUED if deps_met else RunState.WAITING
    else:
        base = _TASK_TO_RUN.get(name, RunState.WAITING)
    # F-49: kind-less callers keep the previous default by deriving the
    # bound kind (BLOCKED/CREATED/VALIDATED and PLANNED/RETRY-unmet ->
    # dependency, CHANGES_REQUESTED -> input) instead of raising; only
    # an unknown state with no derivable kind keeps legacy WAITING.
    _derivable = {"BLOCKED": WAIT_DEPENDENCY, "CREATED": WAIT_DEPENDENCY,
                  "VALIDATED": WAIT_DEPENDENCY, "CHANGES_REQUESTED": WAIT_INPUT}.get(name)
    if name in ("PLANNED", "RETRY") and not deps_met:
        _derivable = WAIT_DEPENDENCY
    if base is RunState.WAITING and wait_kind is None and _derivable is not None:
        wait_kind = _derivable
    if wait_kind is not None and base is not RunState.WAITING:
        # A valid kind on a non-waiting projection is a caller error, not a
        # no-op: fail closed (as fsm_map._require_waiting_row does) instead
        # of silently discarding the kind and masking the mismatch.
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"wait_kind {_safe_repr(wait_kind)} refines only a 'waiting' projection; "
                         f"task_state {name!r} projects to {base.value!r}",
                         wait_kind=_safe_str(wait_kind))
    if base is RunState.WAITING and wait_kind is not None:
        # F-31: derivable kinds bind outright (BLOCKED/PLANNED-unmet ->
        # dependency, CHANGES_REQUESTED -> input); a relabelled kind
        # refuses instead of yielding a bypassing kind state.
        _derivable = {"BLOCKED": WAIT_DEPENDENCY, "CREATED": WAIT_DEPENDENCY,
                      "VALIDATED": WAIT_DEPENDENCY, "CHANGES_REQUESTED": WAIT_INPUT}.get(name)
        if name in ("PLANNED", "RETRY") and not deps_met:
            _derivable = WAIT_DEPENDENCY
        if _derivable is not None and wait_kind != _derivable:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"wait_kind {wait_kind!r} does not bind task_state {name!r}; its derivable kind is {_derivable!r}",
                             wait_kind=wait_kind)
        return WAIT_KIND_STATES[wait_kind]
    return base
