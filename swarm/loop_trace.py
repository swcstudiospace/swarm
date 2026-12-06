"""Five-layer loop trace (X10 wave 1: X10Trace).

Pure assembly over passed-in records. No store writes, no I/O.

Where each layer persists today (surveyed read-only, 2026-12-06):

- ``ultrathink`` — Ultrathink phase records: the ``phase_state`` table in
  ``<swarm_dir>/tasks.db`` (``swarm.phase_state_store.PhaseStateStore``),
  plus the upstream FSM JSON files (one per runtimeId, hex-encoded
  filename, 0600 inside a 0700 state directory) read via
  ``swarm.stage_projection.read_fsm_state`` and projected via
  ``derive_lifecycle`` / ``stage_of_record``. W7.3 span events also ride
  the runlog. Callers pass the node's already-filtered phase records in.
- ``swarm`` — Swarm stage/run transitions: ``loop_contract.emit_transition``
  (``table="swarm.lifecycle"`` / ``"swarm.workflow"``) writes
  ``loop.transition`` records to the local runlog (``events.jsonl`` via the
  default sink; bounded in-memory ``_RING`` mirror) with a per-ledger
  ``seq`` from ``_next_seq``. Read back via ``runlog.read_events``.
  Callers pass the node's transition events in.
- ``workbook`` — Workbook step transitions: ``validate_workbook_steps``
  merges the result's ``workbook_steps`` list over the recorded task-notes
  ``workbook_steps`` dict (``{(digest:)?step_id: {...}}``; persisted in the
  Task Store task notes) and emits one ``loop.transition`` event per
  changed step (``table="swarm.workbook"``). Callers pass the node's step
  records (merged entries or transition events) in.
- ``realm`` — Realm poll records: ``realm.poll_lane_state`` returns its
  ``{"sandbox_id", "realm_state", "lane_state", ...}`` mapping only; it is
  never persisted anywhere (no runlog emit, no store write). Callers pass
  the poll dict(s) for the node in; with none, the layer is absent.
- ``pstack`` — pstack host states: no Swarm-readable source exists
  (``swarm.pstack_bundles`` only maps stage playbooks/bundles). The layer
  is absent unless the caller supplies host records explicitly.

``trace_for_node`` orders entries by ledger ``seq`` where the record is
ledger-backed (the X6 proof shape: an int ``seq`` on the record); records
without one keep their local runlog file order as ``seq`` and are labelled
``seq_proxy: True``. A layer with no source data appears as
``{"layer": ..., "absent": True, "reason": ...}`` — never synthesized.
"""

from __future__ import annotations

from typing import Any, Mapping

from .errors import ErrorCode, SwarmError

__all__ = ["LAYERS", "SOURCE_DOCS", "trace_for_node"]

#: The five loop layers in canonical order (also the stable tiebreak order).
LAYERS: tuple[str, ...] = ("ultrathink", "swarm", "workbook", "realm", "pstack")

#: Where each layer's records live today; mirrored in the module docstring.
SOURCE_DOCS: dict[str, str] = {
    "ultrathink": "phase_state table (<swarm_dir>/tasks.db) via phase_state_store; "
    "FSM JSON files via stage_projection.read_fsm_state + derive_lifecycle",
    "swarm": "runlog events.jsonl loop.transition events (table swarm.lifecycle/swarm.workflow) "
    "via loop_contract.emit_transition; read via runlog.read_events",
    "workbook": "task-notes workbook_steps dict merged by validate_workbook_steps; "
    "per-step loop.transition events (table swarm.workbook)",
    "realm": "not persisted: pass realm.poll_lane_state return dicts in explicitly",
    "pstack": "no Swarm-readable source: pass host records in explicitly, else absent",
}

_ABSENT_REASONS: dict[str, str] = {
    "ultrathink": "no phase records supplied (phase_state/FSM, see SOURCE_DOCS)",
    "swarm": "no stage/run transition events supplied (runlog loop.transition)",
    "workbook": "no workbook step records supplied (task-notes workbook_steps)",
    "realm": "no poll record supplied (poll_lane_state is return-only, never persisted)",
    "pstack": "no host records supplied (no Swarm-readable pstack host source)",
}


def _records_for(layer: str, recs: Any) -> list[Mapping[str, Any]]:
    if recs is None:
        return []
    if isinstance(recs, Mapping):
        return [recs]
    if isinstance(recs, (list, tuple)):
        return [r for r in recs if isinstance(r, Mapping)]
    raise SwarmError(ErrorCode.E_INPUT, f"trace_for_node: {layer} records must be a mapping or a list of mappings")


def _entry(layer: str, rec: Mapping[str, Any], proxy_seq: int) -> dict[str, Any]:
    seq = rec.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int):
        return {
            "layer": layer,
            "origin": rec.get("origin", rec.get("source", layer)),
            "state": rec.get("state", rec.get("to", rec.get("lane_state"))),
            "at": rec.get("at", rec.get("ts")),
            "seq": proxy_seq,
            "seq_proxy": True,
        }
    return {
        "layer": layer,
        "origin": rec.get("origin", rec.get("source", layer)),
        "state": rec.get("state", rec.get("to", rec.get("lane_state"))),
        "at": rec.get("at", rec.get("ts")),
        "seq": seq,
    }


def trace_for_node(
    correlation_id: str,
    node_id: str,
    *,
    ultrathink: Any = None,
    swarm: Any = None,
    workbook: Any = None,
    realm: Any = None,
    pstack: Any = None,
) -> list[dict[str, Any]]:
    """Assemble one node's five-layer trace in ledger order.

    Each layer argument is ``None`` (absent), one record mapping, or a list
    of record mappings for this node. A record carries ``state`` (or the
    ``to`` / ``lane_state`` shape of its source), ``at`` (or ``ts``),
    ``origin`` (or ``source``), and — when ledger-backed — an int ``seq``.
    Records without an int ``seq`` keep local file order as ``seq`` with
    ``seq_proxy: True``. Layers with no records yield one
    ``{"layer", "absent": True, "reason"}`` entry. Entries sort by
    ``(seq, layer order)``; absent markers sort after all present entries,
    in layer order. Pure: no reads, no writes.
    """
    if not isinstance(correlation_id, str) or not correlation_id.strip():
        raise SwarmError(ErrorCode.E_INPUT, "trace_for_node: correlation_id must be a non-empty string")
    if not isinstance(node_id, str) or not node_id.strip():
        raise SwarmError(ErrorCode.E_INPUT, "trace_for_node: node_id must be a non-empty string")
    supplied: dict[str, Any] = {
        "ultrathink": ultrathink,
        "swarm": swarm,
        "workbook": workbook,
        "realm": realm,
        "pstack": pstack,
    }
    present: list[dict[str, Any]] = []
    absent: list[dict[str, Any]] = []
    order = {layer: i for i, layer in enumerate(LAYERS)}
    for layer in LAYERS:
        recs = _records_for(layer, supplied[layer])
        if not recs:
            absent.append({"layer": layer, "absent": True, "reason": _ABSENT_REASONS[layer]})
            continue
        for i, rec in enumerate(recs):
            present.append(_entry(layer, rec, i))
    present.sort(key=lambda e: (e["seq"], order[e["layer"]]))
    return present + absent
