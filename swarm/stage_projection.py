"""FSM stage projection (FSM wins).

Landed source: claude-ultrathink ``src/workflow/phase-loop.ts`` — the
Ultrathink FSM record (``FSM_SCHEMA_VERSION=2``), one JSON per runtimeId
(hex-encoded filename) written 0600 inside a 0700 state directory. The
harness lifecycle is derived from that ``PhaseLoopState`` record by the
upstream ``deriveLifecycle``; :func:`derive_lifecycle` ports that
derivation exactly. ``failed`` is never derived — it is the upstream
quarantine path (``PhaseLoopCorruptError`` / restore).

The minimal form ``{'stage': <str>}`` is still accepted as-is: a mapping or
a JSON file holding one is projected by its ``stage`` value unchanged. A
full record (one carrying ``phaseOrder``) is projected by the lifecycle
derived from it. Anything beyond the selected stage is ignored.

The pool's ``workflow_stage_projection`` is a projection of that FSM
lifecycle: the FSM is the single source of truth. On disagreement the FSM
wins, the projection is corrected in place, and the drift is returned (and
can be evented via :func:`emit_drift`) so a reconciler can surface it.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .errors import ErrorCode, SwarmError

__all__ = ["project", "emit_drift", "read_fsm_state", "derive_lifecycle", "stage_of_record"]

_MISSING: Any = object()  # sentinel: no explicit checkpoint was supplied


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
        raise SwarmError(ErrorCode.E_INPUT, "FSM state JSON must be an object",
                         field="stage")
    return data


def derive_lifecycle(record: Mapping[str, Any], checkpoint: Any = None) -> str:
    """Derive the harness lifecycle from a ``PhaseLoopState`` record.

    Ports ``deriveLifecycle`` in claude-ultrathink
    ``src/workflow/phase-loop.ts`` exactly: ``cleanedUpAt`` present ->
    ``cleaned-up``; last phase ``Ship`` (closed) -> ``completed``;
    ``checkpoint`` not None -> ``paused``; any open human item ->
    ``awaiting-decision``; otherwise by last phase — missing -> ``ready``,
    Discuss -> ``discussing``, Plan -> ``planning``, Execute ->
    ``executing``, Verify -> ``verifying`` (or ``blocked`` when audits are
    fail-only), anything else -> ``blocked``. ``failed`` is never derived.
    A ``phaseOrder`` that is present but not a list (or a malformed
    ``humanItems`` / ``audits``) raises ``SwarmError`` with ``E_INPUT``.
    """
    if not isinstance(record, Mapping):
        raise SwarmError(ErrorCode.E_INPUT, "FSM state record must be a mapping", field="stage")
    phase_order = record.get("phaseOrder", [])
    if not isinstance(phase_order, list):
        raise SwarmError(ErrorCode.E_INPUT, "FSM state 'phaseOrder' must be a list", field="stage")
    if record.get("cleanedUpAt") is not None:
        return "cleaned-up"
    if phase_order and phase_order[-1] == "Ship":
        return "completed"
    if checkpoint is not None:
        return "paused"
    human_items = record.get("humanItems") or []
    if not isinstance(human_items, list):
        raise SwarmError(ErrorCode.E_INPUT, "FSM state 'humanItems' must be a list", field="stage")
    if any(isinstance(item, Mapping) and item.get("state") == "open" for item in human_items):
        return "awaiting-decision"
    if not phase_order:
        return "ready"
    last = phase_order[-1]
    if last == "Discuss":
        return "discussing"
    if last == "Plan":
        return "planning"
    if last == "Execute":
        return "executing"
    if last == "Verify":
        audits = record.get("audits") or []
        if not isinstance(audits, list):
            raise SwarmError(ErrorCode.E_INPUT, "FSM state 'audits' must be a list", field="stage")
        results = [audit.get("result") for audit in audits if isinstance(audit, Mapping)]
        if "fail" in results and "pass" not in results:
            return "blocked"
        return "verifying"
    return "blocked"


def stage_of_record(record: Mapping[str, Any], checkpoint: Any = _MISSING) -> str:
    """Project a ``PhaseLoopState`` record to its lifecycle stage.

    ``checkpoint`` defaults to ``record['checkpoint']``; pass it
    explicitly (including ``None`` to clear it) to override.
    """
    if not isinstance(record, Mapping):
        raise SwarmError(ErrorCode.E_INPUT, "FSM state must be a mapping", field="stage")
    if "phaseOrder" in record and not isinstance(record["phaseOrder"], list):
        raise SwarmError(ErrorCode.E_INPUT, "FSM state 'phaseOrder' must be a list", field="stage")
    if checkpoint is _MISSING:
        checkpoint = record.get("checkpoint")
    return derive_lifecycle(record, checkpoint=checkpoint)


def _stage_of(fsm_state: Mapping[str, Any]) -> str:
    if not isinstance(fsm_state, Mapping):
        raise SwarmError(ErrorCode.E_INPUT, "FSM state must be a mapping", field="stage")
    if "phaseOrder" in fsm_state:
        return stage_of_record(fsm_state)
    stage = fsm_state.get("stage")
    if not isinstance(stage, str) or not stage.strip():
        raise SwarmError(ErrorCode.E_INPUT, "FSM state 'stage' is missing or blank", field="stage")
    return stage.strip()


def project(pool: dict[str, Any], fsm_state: Mapping[str, Any] | str | Path) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Project the FSM stage onto ``pool`` (mutated in place, also returned).

    Returns ``(pool, None)`` when the projection already agrees with the
    FSM, otherwise ``(pool, {'from': current, 'to': stage})`` after setting
    ``pool['workflow_stage_projection']`` to the FSM stage (FSM wins).
    ``fsm_state`` is the ``{'stage': str}`` mapping, a full
    ``PhaseLoopState`` record (carrying ``phaseOrder``; its lifecycle is
    derived via :func:`derive_lifecycle`, reading ``record['checkpoint']``
    when present), or a JSON file holding either. A missing or blank stage,
    or a ``phaseOrder`` that is present but not a list, raises
    ``SwarmError`` with ``E_INPUT``.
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
