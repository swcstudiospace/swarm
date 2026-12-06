"""Per-function store capability map (X1 store-aware degradation).

Sole owner of the ``FUNCTION`` -> state map used for store-aware
degradation planning. Functions and states come from the X1 PLAN:

- ``FUNCTIONS = ("index", "ledger", "cache", "memory", "docs",
  "embeddings", "anchor")`` with states ``up`` / ``degraded`` / ``down``
  / ``unknown``.
- :func:`refresh` parses a ``graph_health`` reply's per-store states
  when present, else records ``unknown``. It performs no calls itself:
  callers pass a reply they already hold (plan time), so this module
  never wakes on its own and never touches the network.
- :func:`report_outcome` folds one call outcome into its function's
  state: failures move ``up -> degraded -> down``; a success recovers
  straight to ``up``. Signals that say nothing about the store
  (``off`` / ``busy``) leave the map untouched.
- :func:`for_planning` / :func:`labels` / :func:`unavailable` render
  the map for scheduling, status lines and handovers.

Fail-open everywhere: unknown functions, unknown tokens and malformed
replies yield ``unknown`` and never raise. Standard library only.

SW-7 (F2 dual embedding plane): the ``embeddings`` function is served by
two planes, :data:`PLANES` (``vps-tei`` and ``mac``), tracked
independently in a per-plane map alongside the function map. A plane
outage is a map fact, not a lane failure: :func:`report_plane_outcome`
folds plane outcomes into the per-plane map and re-derives the
``embeddings`` function state from the planes (both up -> ``up``; one
serving -> ``degraded``; none serving -> ``down``). :func:`refresh`
parses per-plane states out of a health reply when the reach reports
them (an ``embedding_planes`` / ``planes`` mapping, or plane-named
entries); with no plane data the function map behaves exactly as
before.
"""

from __future__ import annotations

import threading
from typing import Any, Mapping

__all__ = [
    "FUNCTIONS",
    "STATES",
    "UP",
    "DEGRADED",
    "DOWN",
    "UNKNOWN",
    "refresh",
    "report_outcome",
    "for_planning",
    "labels",
    "unavailable",
    "get",
    "reset",
    "PLANES",
    "report_plane_outcome",
    "plane_states",
    "plane_labels",
    "planes_unavailable",
    "plane_get",
]

FUNCTIONS: tuple[str, ...] = ("index", "ledger", "cache", "memory", "docs", "embeddings", "anchor")
"""Capability functions, in plan order."""

STATES: tuple[str, ...] = ("up", "degraded", "down", "unknown")
"""Admissible per-function states."""

UP = "up"
DEGRADED = "degraded"
DOWN = "down"
UNKNOWN = "unknown"

_STORE_ALIASES: dict[str, str] = {
    "index": "index",
    "ledger": "ledger",
    "cache": "cache",
    "memory": "memory",
    "docs": "docs",
    "embeddings": "embeddings",
    "anchor": "anchor",
    # Backing products and surfaces named by the X1 PLAN store roles.
    "timescale": "index",
    "greptime": "ledger",
    "dragonfly": "cache",
    "redis": "cache",
    "hindsight": "memory",
    "lightrag": "docs",
    "recall": "docs",
    "tei": "embeddings",
    "embedding": "embeddings",
    "devnet": "anchor",
}

_UP_TOKENS = frozenset(
    {
        "up",
        "healthy",
        "ok",
        "ready",
        "available",
        "connected",
        "pass",
        "passing",
        "green",
        "serving",
    }
)
_DEGRADED_TOKENS = frozenset(
    {
        "degraded",
        "partial",
        "slow",
        "stale",
        "limited",
    }
)
_DOWN_TOKENS = frozenset(
    {
        "down",
        "unavailable",
        "unhealthy",
        "error",
        "fail",
        "failed",
        "failure",
        "critical",
        "disconnected",
        "refused",
        "timeout",
        "unreachable",
        "red",
    }
)

# Reply sections that may hold the per-store map (else the reply itself
# is scanned, e.g. a flat {"index": "up", ...} mapping).
_NESTED_KEYS = ("stores", "per_store", "perstore", "backends", "components", "checks", "services", "health")

# Outcome kinds that carry no signal about the store itself.
_NO_SIGNAL = frozenset({"off", "busy"})

_lock = threading.Lock()
_states: dict[str, str] = {fn: UNKNOWN for fn in FUNCTIONS}
_fail_streak: dict[str, int] = {fn: 0 for fn in FUNCTIONS}

# ---- SW-7: the two F2 embedding planes --------------------------------
PLANES: tuple[str, ...] = ("vps-tei", "mac")
"""The F2 embedding planes, primary first. ``vps-tei`` is the VPS TEI
endpoint; ``mac`` is the operator's Mac Mini endpoint. Both are reached
only through the governed embedding reach (the sibling SB-2 landing);
this map records their states, it never calls them."""

_PLANE_ALIASES: dict[str, str] = {
    "tei": "vps-tei",
    "vps": "vps-tei",
    "vpstei": "vps-tei",
    "mac": "mac",
    "macmini": "mac",
}

_plane_states: dict[str, str] = {plane: UNKNOWN for plane in PLANES}
_plane_fail_streak: dict[str, int] = {plane: 0 for plane in PLANES}


def _plane_key(raw: Any) -> str | None:
    try:
        key = "".join(ch for ch in str(raw).lower() if ch.isalnum())
    except Exception:
        return None
    return _PLANE_ALIASES.get(key)


def _fold_planes_locked() -> None:
    """Re-derive the ``embeddings`` function state from the plane map.

    Caller holds ``_lock``. No plane information (every plane
    ``unknown``) leaves the function state untouched, so pre-SW-7
    behaviour is preserved until the reach reports planes.
    """
    known = [state for state in _plane_states.values() if state != UNKNOWN]
    if not known:
        return
    ups = known.count(UP)
    if ups == len(known):
        _states["embeddings"] = UP
    elif ups > 0 or DEGRADED in known:
        _states["embeddings"] = DEGRADED
    else:
        _states["embeddings"] = DOWN


def _parse_planes(health_reply: Any) -> dict[str, str]:
    """Per-plane states parsed out of a health reply (may be partial).

    Accepts an ``embedding_planes`` / ``planes`` mapping anywhere the
    store map itself is read from, and plane-named entries (``tei`` /
    ``mac-mini`` / ...) inside it. Defensive like :func:`_parse_stores`:
    anything unclear is skipped, never raised.
    """
    try:
        if not isinstance(health_reply, Mapping):
            return {}
        section = _section(health_reply)
        parsed: dict[str, str] = {}
        maps: list[Any] = []
        if isinstance(section, Mapping):
            maps.append(section)
            for key in ("embedding_planes", "embeddingplanes", "planes"):
                for raw_key, value in section.items():
                    try:
                        norm = "".join(ch for ch in str(raw_key).lower() if ch.isalnum())
                    except Exception:
                        continue
                    if norm == key and isinstance(value, Mapping):
                        maps.append(value)
        elif isinstance(section, list):
            maps.extend(item for item in section if isinstance(item, Mapping))
        for mapping in maps:
            for name, value in mapping.items():
                try:
                    plane = _plane_key(name)
                except Exception:
                    continue
                if plane is not None:
                    parsed[plane] = _normalize_state(value)
        return parsed
    except Exception:
        return {}


def _words(raw: str) -> list[str]:
    return "".join(ch if ch.isalnum() else " " for ch in raw.lower()).split()


def _normalize_state(value: Any) -> str:
    """Best-effort state for one store value; ``unknown`` when unclear."""
    try:
        if isinstance(value, bool):
            return UP if value else DOWN
        if isinstance(value, Mapping):
            for key in ("status", "state", "health"):
                if value.get(key) is not None:
                    return _normalize_state(value.get(key))
            return UNKNOWN
        if isinstance(value, str):
            words = set(_words(value))
            if not words:
                return UNKNOWN
            if words & _DOWN_TOKENS:
                return DOWN
            if words & _DEGRADED_TOKENS:
                return DEGRADED
            if words & _UP_TOKENS:
                return UP
            return UNKNOWN
        return UNKNOWN
    except Exception:
        return UNKNOWN


def _alias_key(raw: Any) -> str | None:
    try:
        key = "".join(ch for ch in str(raw).lower() if ch.isalnum())
    except Exception:
        return None
    return _STORE_ALIASES.get(key)


def _section(reply: Mapping[str, Any]) -> Any:
    for key in _NESTED_KEYS:
        try:
            found = reply.get(key)
        except Exception:
            continue
        if isinstance(found, (Mapping, list)):
            return found
    return reply


def _parse_stores(health_reply: Any) -> dict[str, str]:
    """Per-function states parsed out of a health reply (may be partial)."""
    try:
        if not isinstance(health_reply, Mapping):
            return {}
        section = _section(health_reply)
        parsed: dict[str, str] = {}
        if isinstance(section, Mapping):
            items: Any = section.items()
        elif isinstance(section, list):
            items = section
        else:
            return {}
        nested_norm = frozenset("".join(ch for ch in key.lower() if ch.isalnum()) for key in _NESTED_KEYS)

        def _record(name: Any, state_value: Any) -> None:
            fn = _alias_key(name)
            if fn is not None:
                parsed[fn] = _normalize_state(state_value)
                return
            # One more level: a stores-like container holding the real map,
            # e.g. a frontier check {"health": {"stores": {"memory": "degraded"}}}
            # whose section is {"stores": {...}}.
            try:
                norm = "".join(ch for ch in str(name).lower() if ch.isalnum())
            except Exception:
                return
            if norm in nested_norm and isinstance(state_value, Mapping):
                for sub_name, sub_value in state_value.items():
                    try:
                        sub_fn = _alias_key(sub_name)
                    except Exception:
                        continue
                    if sub_fn is not None:
                        parsed[sub_fn] = _normalize_state(sub_value)

        for item in items:
            try:
                if isinstance(item, Mapping):
                    name = None
                    for key in ("name", "store", "function", "id", "key"):
                        if item.get(key) is not None:
                            name = item.get(key)
                            break
                    if name is None:
                        # e.g. a {"stores": {...}} entry inside a list section.
                        for key in _NESTED_KEYS:
                            try:
                                nested = item.get(key)
                            except Exception:
                                continue
                            if isinstance(nested, Mapping):
                                for sub_name, sub_value in nested.items():
                                    _record(sub_name, sub_value)
                        continue
                    state_value: Any = None
                    for key in ("status", "state", "health", "value"):
                        if item.get(key) is not None:
                            state_value = item.get(key)
                            break
                    _record(name, state_value)
                else:
                    name, state_value = item
                    _record(name, state_value)
            except Exception:
                continue
        return parsed
    except Exception:
        return {}


def refresh(env: Any = None, health_reply: Any = None) -> dict[str, str]:
    """Rebuild the whole map from ``health_reply``; missing means unknown.

    ``env`` is accepted (callers pass their environment through) and
    ignored: this function never calls out anywhere. Pass the
    ``graph_health`` reply itself or a record holding it under one of
    the known section keys (e.g. a frontier check's ``health`` entry).
    A reply with no per-store states resets every function to
    ``unknown``. Never raises.
    """
    _ = env
    try:
        parsed = _parse_stores(health_reply)
    except Exception:
        parsed = {}
    try:
        parsed_planes = _parse_planes(health_reply)
    except Exception:
        parsed_planes = {}
    with _lock:
        for fn in FUNCTIONS:
            state = parsed.get(fn, UNKNOWN)
            _states[fn] = state
            _fail_streak[fn] = {"up": 0, "degraded": 1, "down": 2}.get(state, 0)
        if parsed_planes:
            for plane in PLANES:
                state = parsed_planes.get(plane, UNKNOWN)
                _plane_states[plane] = state
                _plane_fail_streak[plane] = {"up": 0, "degraded": 1, "down": 2}.get(state, 0)
            # Plane facts outrank the reply's aggregate embeddings
            # state: the reach reporting per-plane states knows more.
            _fold_planes_locked()
        return dict(_states)


def report_outcome(function: Any, ok: Any, kind: Any = "") -> str:
    """Fold one call outcome into its function's state; return the state.

    ``function`` names one of :data:`FUNCTIONS`; anything else returns
    ``unknown`` and changes nothing. A truthy ``ok`` (or an ``"ok"``
    kind) recovers the function to ``up``. ``"off"`` / ``"busy"`` kinds
    carry no store signal and leave the map untouched. Any other
    failure advances the ladder ``up -> degraded -> down`` (consecutive
    failures accumulate; success resets the count). Never raises.
    """
    try:
        fn = str(function).strip().lower()
    except Exception:
        return UNKNOWN
    if fn not in FUNCTIONS:
        return UNKNOWN
    try:
        norm_kind = str(kind).strip().lower() if kind else ""
    except Exception:
        norm_kind = ""
    try:
        with _lock:
            if ok or norm_kind == "ok":
                _states[fn] = UP
                _fail_streak[fn] = 0
            elif norm_kind in _NO_SIGNAL:
                pass
            else:
                _fail_streak[fn] = _fail_streak.get(fn, 0) + 1
                _states[fn] = DOWN if _fail_streak[fn] >= 2 else DEGRADED
            return _states[fn]
    except Exception:
        return UNKNOWN


def get(function: Any) -> str:
    """Current state of one function; ``unknown`` for anything else."""
    try:
        fn = str(function).strip().lower()
    except Exception:
        return UNKNOWN
    with _lock:
        return _states.get(fn, UNKNOWN)


def for_planning() -> dict[str, str]:
    """A copy of the function -> state map for scheduling decisions."""
    with _lock:
        return dict(_states)


def labels() -> dict[str, str]:
    """One ``"<function>: <state>"`` label per function for status lines."""
    with _lock:
        return {fn: "%s: %s" % (fn, _states[fn]) for fn in FUNCTIONS}


def unavailable() -> dict[str, str]:
    """Functions currently ``degraded`` or ``down`` (empty when none)."""
    with _lock:
        return {fn: state for fn, state in _states.items() if state in (DEGRADED, DOWN)}


def reset() -> dict[str, str]:
    """Restore every function (and plane) to ``unknown`` (plan start, tests)."""
    with _lock:
        for fn in FUNCTIONS:
            _states[fn] = UNKNOWN
            _fail_streak[fn] = 0
        for plane in PLANES:
            _plane_states[plane] = UNKNOWN
            _plane_fail_streak[plane] = 0
        return dict(_states)


# ---- SW-7: per-plane API ------------------------------------------------


def report_plane_outcome(plane: Any, ok: Any, kind: Any = "") -> str:
    """Fold one reach call outcome into a plane's state; return the state.

    Mirrors :func:`report_outcome`'s ladder for the named plane, then
    re-derives the ``embeddings`` function state from the planes.
    Unknown plane names return ``unknown`` and change nothing;
    ``"off"`` / ``"busy"`` kinds carry no plane signal. Never raises.
    """
    target = _plane_key(plane)
    if target is None:
        return UNKNOWN
    try:
        norm_kind = str(kind).strip().lower() if kind else ""
    except Exception:
        norm_kind = ""
    try:
        with _lock:
            if ok or norm_kind == "ok":
                _plane_states[target] = UP
                _plane_fail_streak[target] = 0
            elif norm_kind in _NO_SIGNAL:
                pass
            else:
                _plane_fail_streak[target] = _plane_fail_streak.get(target, 0) + 1
                _plane_states[target] = DOWN if _plane_fail_streak[target] >= 2 else DEGRADED
            _fold_planes_locked()
            return _plane_states[target]
    except Exception:
        return UNKNOWN


def plane_states() -> dict[str, str]:
    """A copy of the plane -> state map for the F2 embedding planes."""
    with _lock:
        return dict(_plane_states)


def plane_get(plane: Any) -> str:
    """Current state of one plane; ``unknown`` for anything else."""
    target = _plane_key(plane)
    if target is None:
        return UNKNOWN
    with _lock:
        return _plane_states.get(target, UNKNOWN)


def plane_labels() -> dict[str, str]:
    """One ``"embeddings/<plane>: <state>"`` label per plane for status lines."""
    with _lock:
        return {plane: "embeddings/%s: %s" % (plane, _plane_states[plane]) for plane in PLANES}


def planes_unavailable() -> dict[str, str]:
    """Planes currently ``degraded`` or ``down`` (empty when none)."""
    with _lock:
        return {plane: state for plane, state in _plane_states.items() if state in (DEGRADED, DOWN)}
