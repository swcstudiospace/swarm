"""Provisional stage-projection adapter (FSM wins).

PROVISIONAL ADAPTER SHAPE: the Ultrathink FSM's landed format is external
and unknown. This adapter does NOT invent FSM internals, transitions, or
state names. The only shape it assumes is a mapping ``{'stage': <str>}``
supplied as a dict, or as a JSON file containing such an object (see
:func:`read_fsm_state`). Anything beyond the ``stage`` value is ignored.

The pool's ``workflow_stage_projection`` is a projection of that FSM stage:
the FSM is the single source of truth. On disagreement the FSM wins, the
projection is corrected in place, and the drift is returned (and can be
evented via :func:`emit_drift`) so a reconciler can surface it.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .errors import ErrorCode, SwarmError

__all__ = ["project", "emit_drift", "read_fsm_state"]


def read_fsm_state(source: Mapping[str, Any] | str | Path) -> dict[str, Any]:
    """Return the FSM state mapping from a dict or a JSON file.

    A JSON file must contain an object; no FSM fields beyond the object
    itself are interpreted here.
    """
    if isinstance(source, Mapping):
        return dict(source)
    try:
        data = json.loads(Path(source).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SwarmError(ErrorCode.E_INPUT, f"cannot read FSM state from {source!r}: {exc}",
                         field="stage") from exc
    if not isinstance(data, dict):
        raise SwarmError(ErrorCode.E_INPUT, "FSM state JSON must be an object with a 'stage' field",
                         field="stage")
    return data


def _stage_of(fsm_state: Mapping[str, Any]) -> str:
    if not isinstance(fsm_state, Mapping):
        raise SwarmError(ErrorCode.E_INPUT, "FSM state must be a mapping with a 'stage' field",
                         field="stage")
    stage = fsm_state.get("stage")
    if not isinstance(stage, str) or not stage.strip():
        raise SwarmError(ErrorCode.E_INPUT, "FSM state 'stage' is missing or blank", field="stage")
    return stage.strip()


def project(pool: dict[str, Any], fsm_state: Mapping[str, Any] | str | Path) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Project the FSM stage onto ``pool`` (mutated in place, also returned).

    Returns ``(pool, None)`` when the projection already agrees with the
    FSM, otherwise ``(pool, {'from': current, 'to': stage})`` after setting
    ``pool['workflow_stage_projection']`` to the FSM stage (FSM wins).
    ``fsm_state`` is the ``{'stage': str}`` mapping, or a JSON file holding
    one. Missing or blank ``stage`` raises ``SwarmError`` with ``E_INPUT``.
    """
    state = fsm_state if isinstance(fsm_state, Mapping) else read_fsm_state(fsm_state)
    stage = _stage_of(state)
    current = pool.get("workflow_stage_projection")
    if current == stage:
        return pool, None
    pool["workflow_stage_projection"] = stage
    return pool, {"from": current, "to": stage}


def emit_drift(pool: Mapping[str, Any], drift: Mapping[str, Any] | None,
               emit: Callable[..., Any] | None = None) -> Any:
    """Emit one runlog-style ``stage.drift`` event for ``drift``.

    ``emit`` is a callable taking ``(event_type, payload)``; when it is not
    supplied, ``swarm.runlog.emit`` is used if importable (guarded import —
    a missing runlog means no event is emitted and the payload is returned).
    A ``None`` drift emits nothing and returns ``None``.
    """
    if drift is None:
        return None
    payload: dict[str, Any] = {"from": drift.get("from"), "to": drift.get("to"),
                               "pool_id": pool.get("pool_id"),
                               "correlation_id": pool.get("correlation_id"),
                               "workflow_stage_projection": drift.get("to")}
    if emit is not None:
        return emit("stage.drift", payload)
    try:
        from .runlog import emit as runlog_emit
    except ImportError:
        return payload
    return runlog_emit("stage.drift", payload, source="swarm.stage_projection",
                       correlation_id=pool.get("correlation_id")
                       if isinstance(pool.get("correlation_id"), str) else None)
