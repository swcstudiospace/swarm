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

Workpool spans (E17, SPE-46160's trace-side half): workpool lifecycle
transitions are emitted by the Task Store in the same F1 envelope under
``table="swarm.workpool"`` (see ``swarm.workpool`` / ``create_workpool`` /
``transition_workpool``). :func:`pool_spans` assembles those records —
bare F1 events or the ``loop.transition`` runlog records wrapping them —
into spans on the ``swarm`` layer, one span per lifecycle transition,
ordered by the events' ledger ``seq``; :func:`trace_for_pool` is the
trace query over a real workpool run, folding the spans into the
five-layer trace as the pool's ``swarm``-layer entries. Span assembly is
a local projection over emitted records only: a span claims the
transition its source event records, nothing about the ledger chain
itself (the one-writer honesty rule of ``swarm.ledger_proof`` — Swarm
mints no chain, and no span here claims one).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from .errors import ErrorCode, SwarmError

__all__ = [
    "LAYERS",
    "SOURCE_DOCS",
    "WORKPOOL_TABLE",
    "pool_spans",
    "pool_spans_from_runlog",
    "trace_for_node",
    "trace_for_pool",
]

#: The five loop layers in canonical order (also the stable tiebreak order).
LAYERS: tuple[str, ...] = ("ultrathink", "swarm", "workbook", "realm", "pstack")

#: Where each layer's records live today; mirrored in the module docstring.
SOURCE_DOCS: dict[str, str] = {
    "ultrathink": "phase_state table (<swarm_dir>/tasks.db) via phase_state_store; "
    "FSM JSON files via stage_projection.read_fsm_state + derive_lifecycle",
    "swarm": "runlog events.jsonl loop.transition events (table swarm.lifecycle/swarm.workflow) "
    "via loop_contract.emit_transition; read via runlog.read_events; workpool lifecycle "
    "events (table swarm.workpool) assemble into spans via pool_spans / trace_for_pool",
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

#: The Loop Contract table the Task Store emits workpool lifecycle
#: transitions under (``swarm.workpool`` in the F1 registry).
WORKPOOL_TABLE = "swarm.workpool"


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
    records = {layer: _records_for(layer, supplied[layer]) for layer in LAYERS}
    order = {layer: i for i, layer in enumerate(LAYERS)}
    present = sorted(
        (_entry(layer, rec, i) for layer, recs in records.items() for i, rec in enumerate(recs)),
        key=lambda e: (e["seq"], order[e["layer"]]),
    )
    absent = [{"layer": layer, "absent": True, "reason": _ABSENT_REASONS[layer]} for layer, recs in records.items() if not recs]
    return present + absent


# ---- workpool spans (E17) -----------------------------------------------------------------


def _f1_event(rec: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The F1 transition event inside `rec`: the record itself when it is a
    bare event (it names a ``table``), else the ``payload`` of a runlog
    record wrapping one (``loop.transition`` via the default sink)."""
    if rec.get("table") is not None or rec.get("kind") == "transition":
        return rec
    payload = rec.get("payload")
    if isinstance(payload, Mapping) and (payload.get("table") is not None or payload.get("kind") == "transition"):
        return payload
    return None


def _pool_span(order: int, rec: Mapping[str, Any], pool_id: str | None) -> dict[str, Any] | None:
    """The span of one record at input position `order`; None when it is not a (wanted) workpool transition."""
    ev = _f1_event(rec)
    if ev is None or ev.get("table") != WORKPOOL_TABLE:
        return None
    entity = ev.get("entity")
    if not isinstance(entity, Mapping) or entity.get("kind") != "workpool":
        return None
    pid = entity.get("id")
    if not isinstance(pid, str) or not pid:
        return None
    if pool_id is not None and pid != pool_id:
        return None
    seq = ev.get("seq")
    ledger_backed = isinstance(seq, int) and not isinstance(seq, bool)
    span: dict[str, Any] = {
        "span_id": f"{pid}@{seq if ledger_backed else order}",
        "pool_id": pid,
        "layer": "swarm",
        "origin": WORKPOOL_TABLE,
        "event": ev.get("event"),
        "from": ev.get("from"),
        "state": ev.get("to"),
        "at": rec.get("ts") if rec is not ev else ev.get("at"),
        "seq": seq if ledger_backed else order,
        "correlation_id": ev.get("correlation_id"),
        "graph_id": ev.get("graph_id"),
    }
    if not ledger_backed:
        span["seq_proxy"] = True
    return span


def pool_spans(events: Any, *, pool_id: str | None = None) -> list[dict[str, Any]]:
    """Assemble workpool lifecycle spans from F1 transition records.

    `events` is one record or a list of records — bare F1 events as built
    by ``loop_contract.build_transition_event``, or runlog records
    (``{"type": "loop.transition", "payload": <event>, "ts": ...}``) as
    read back via ``runlog.read_events``. Only ``swarm.workpool`` events
    whose entity is a workpool are assembled (further narrowed to
    `pool_id` when given); every other record is ignored, never an error.

    One span per lifecycle transition, ordered by the event's ledger
    ``seq`` (records without an int ``seq`` keep input order as ``seq``
    with ``seq_proxy: True``, the ``trace_for_node`` convention). A span
    carries the pool id, the FSM ``event`` (``None`` on the entry span),
    ``from`` / ``state`` (the transition's endpoints; ``from`` is ``None``
    on the entry span), ``at`` (the wrapping runlog record's ``ts`` when
    there is one, else the event's own ``at``), and the correlation /
    graph ids the event cites — so consecutive spans chain:
    ``spans[i + 1]["from"] == spans[i]["state"]`` for a complete lifecycle.
    Spans are shaped as ``swarm``-layer records, so they feed
    :func:`trace_for_node` directly. Pure: no reads, no writes.
    """
    if events is None:
        raw: list[Mapping[str, Any]] = []
    elif isinstance(events, Mapping):
        raw = [events]
    elif isinstance(events, (list, tuple)):
        raw = [r for r in events if isinstance(r, Mapping)]
    else:
        raise SwarmError(ErrorCode.E_INPUT, "pool_spans: events must be a mapping or a list of mappings")
    spans = [
        span for order, rec in enumerate(raw) if (span := _pool_span(order, rec, pool_id)) is not None
    ]
    spans.sort(key=lambda s: s["seq"])
    return spans


def trace_for_pool(
    correlation_id: str,
    pool_id: str,
    *,
    events: Any = None,
    ultrathink: Any = None,
    workbook: Any = None,
    realm: Any = None,
    pstack: Any = None,
) -> dict[str, Any]:
    """The trace query over one workpool run: its lifecycle spans, folded
    into the five-layer trace.

    `events` is the run's record source for span assembly (see
    :func:`pool_spans`); the remaining layer arguments are
    :func:`trace_for_node`'s, for callers holding records for the pool's
    other layers. Returns ``{"correlation_id", "pool_id", "spans",
    "trace"}``: the spans in ledger order, and the five-layer trace whose
    ``swarm`` entries are exactly those spans (the pool is the traced
    entity, so the pool id is the trace's node id). Layers with no records
    — including ``swarm`` when the run emitted no pool events — appear as
    absent markers, never synthesized. Pure: no reads, no writes.
    """
    spans = pool_spans(events, pool_id=pool_id)
    trace = trace_for_node(
        correlation_id,
        pool_id,
        ultrathink=ultrathink,
        swarm=spans,
        workbook=workbook,
        realm=realm,
        pstack=pstack,
    )
    return {"correlation_id": correlation_id, "pool_id": pool_id, "spans": spans, "trace": trace}


def pool_spans_from_runlog(
    correlation_id: str,
    pool_id: str,
    *,
    root: str | Path | None = None,
    state_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """One pool's lifecycle spans, queried from the local runlog.

    Reads ``loop.transition`` records for `correlation_id` via
    ``runlog.read_events`` (the records the default F1 sink wrote when the
    pool transitioned) and assembles them with :func:`pool_spans`. This is
    a read of the local record only — the spans describe the emitted
    events; they are not a ledger-chain claim (see the module docstring).
    """
    from . import runlog  # lazy: runlog sits below this module in the import order

    records = runlog.read_events(
        correlation_id=correlation_id, event_type="loop.transition", root=root, state_dir=state_dir
    )
    return pool_spans(records, pool_id=pool_id)
