"""Loop Contract (F1) adoption: registry, envelope, guard catalogue.

The Loop Contract is the stack's versioned GSPL contract — transition-
event envelope, FSM semantics, shared guard catalogue, five-layer trace
schema, state-mapping registry — authored from Ultrathink's reference
FSM and, once the Substrate program lands it, hosted by Substrate.
Until then the registry lives here, in-repo, as a versioned document
(``loop_contract_registry.json``) generated from the tables in code;
the hosted registry is a transport swap behind :func:`load_registry`,
not a redesign (program decision D1).

What this module owns:

- **Table extraction + digests.** Every Swarm FSM table — taskstore
  ``LEGAL_TRANSITIONS``, lifecycle ``TRANSITIONS``, scheduler_ports
  workflow ``LEGAL_TRANSITIONS``, workbook step states — normalised
  into one canonical form with a sha256 content digest, so the
  registry *names Swarm's table versions* as ``(version, digest)``
  pairs and any drift between code and registry is a red test.
- **The registry document.** Tables + the cross-FSM mapping (the data
  ``swarm.fsm_map`` used to hand-keep; it now loads from here) + the
  guard catalogue. ``scripts/_gen_loop_contract_registry.py``
  regenerates it; ``--check`` fails on drift.
- **The F1 transition-event envelope.** :func:`build_transition_event`
  / :func:`validate_event` / :func:`emit_transition`. Emission is
  fail-open: a broken sink never breaks a transition (drops are
  counted, see :func:`dropped_events`). The default sink forwards to
  ``swarm.runlog`` as ``loop.transition`` events and keeps a bounded
  in-memory ring (:func:`recent_events`) for status surfaces.

Pure stdlib + ``swarm.errors`` at import time; the table modules are
imported lazily inside the extraction functions so importing this
module never creates an import cycle.
"""
from __future__ import annotations

import copy
import hashlib
import itertools
import logging
import os
import re
import threading
import json
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any, Callable, Protocol, cast

from .errors import ErrorCode, SwarmError

__all__ = [
    "CONTRACT_NAME", "CONTRACT_VERSION", "REGISTRY_PATH", "TABLE_IDS",
    "TABLE_VERSIONS", "GUARD_CATALOGUE", "GUARD_PREDICATES", "EDGE_GUARDS",
    "REGISTRY_TRANSPORT_ENV", "RegistryTransport", "FileTransport",
    "DeferredTransport", "RegistryTransportDeferredError",
    "extract_tables", "build_registry", "load_registry", "table_entry",
    "build_transition_event", "validate_event", "emit_transition", "evaluate_guard",
    "apply_transition_event", "transition_dedupe_key", "transition_metrics",
    "resolve_replay_table", "resolve_replay_for_record",
    "resolve_guard", "evaluate_edge_guard", "simulate_walk",
    "set_sink", "recent_events", "dropped_events",
]

_LOG = logging.getLogger(__name__)

CONTRACT_NAME = "loop-contract"
CONTRACT_VERSION = "1"

REGISTRY_PATH = Path(__file__).with_name("loop_contract_registry.json")

#: The seven Swarm tables registered against the contract.
TABLE_IDS = ("swarm.taskstore", "swarm.lifecycle", "swarm.workflow", "swarm.workbook", "swarm.workpool",
             "swarm.tracker-sync", "swarm.sync-queue")

#: Registry version of each table. Bump when a table's *semantics*
#: change (a digest change alone is a content change, not a version).
TABLE_VERSIONS: dict[str, str] = {
    "swarm.taskstore": "1",
    # v2: the registry entry is re-pinned to the live
    # swarm.lifecycle.TRANSITIONS table; the waiting_*
    # registry-only states/events/edges shipped under v1 had no
    # corresponding lifecycle source change and are removed.
    "swarm.lifecycle": "2",
    "swarm.workflow": "1",
    # v2: STEP_STATES grew (pending/active/started-alias/waived-by-gate)
    # and STEP_TRANSITIONS + workbook.transition (with the waived-by-gate
    # gate-ref rule) replaced the inline successor table.
    "swarm.workbook": "2",
    # v1: the workpool lifecycle (SWU-1) — formed/dispatching/running/
    # joining/held + terminal completed/failed/cancelled.
    "swarm.workpool": "1",
    # v1 (U8): the TrackerSync record states (swarm.tracker_sync.TRANSITIONS).
    "swarm.tracker-sync": "1",
    # v1 (U8): the SyncQueue outbox + DLQ-entry states (swarm.sync_queue.TRANSITIONS).
    "swarm.sync-queue": "1",
}

#: The shared guard catalogue (F1): guards cited by name, with the code
#: that enforces each today. Steps and gates cite these names; the
#: registry is the definition (SW-8 builds the evaluation seam).
GUARD_CATALOGUE: dict[str, dict[str, Any]] = {
    "fsm.fail-closed": {
        "description":
            "Unknown states and unlisted (from, to) pairs are refused with no state "
            "change (swarm.fsm.allowed / require_legal; every table's callers).",
        "eval": None,
    },
    "lifecycle.wait-kind": {
        "description":
            "Events out of `waiting` require their wait_kind: deps_satisfied needs "
            "'dependency', input_received needs 'input' (swarm.lifecycle).",
        "eval": None,
    },
    "taskstore.gate-issuer-acceptance": {
        "description":
            "APPROVED requires every gate passing AND its result accepted by the "
            "issuer (swarm.taskstore.transition: missing_gates / unaccepted_gates).",
        "eval": None,
    },
    "taskstore.signing-key-required": {
        "description":
            "APPROVED fails closed when no signing key is configured "
            "(swarm.taskstore.transition).",
        "eval": None,
    },
    "taskstore.rework-cap": {
        "description":
            "CHANGES_REQUESTED beyond MAX_REWORK_LOOPS escalates instead of "
            "looping (swarm.taskstore.transition).",
        "eval": None,
    },
    "taskstore.max-attempts": {
        "description":
            "CLAIMED beyond the task's max_attempts is refused "
            "(swarm.taskstore.transition).",
        "eval": None,
    },
    "phase.evidence-digest-required": {
        "description":
            "Verdict `passed` requires evidence.verifier_digest (64 hex) "
            "(swarm.phase_state_store._check_guards).",
        "eval": {"rule": "evidence-digest", "field": "verifier_digest",
                 "pattern": "^[0-9a-f]{64}$", "applies_to_verdict": "passed"},
    },
    "phase.debt-requires-user-acceptance": {
        "description":
            "Verdict `passed_with_recorded_debt` requires non-empty debt[] with "
            "accepted_by='user' (swarm.phase_state_store._check_guards).",
        "eval": None,
    },
    "phase.human-needed-requires-awaiting": {
        "description":
            "Verdict `human_needed` requires awaiting{kind, detail} "
            "(swarm.phase_state_store._check_guards).",
        "eval": None,
    },
    "phase.hold-exit-requires-ruling": {
        "description":
            "Leaving blocked_hold / conflict_hold requires a ruling_ref "
            "(swarm.phase_state_store.transition_phase).",
        "eval": None,
    },
    "phase.held-never-runnable": {
        "description":
            "A phase carrying a held / blocked_hold / conflict_hold hold never "
            "transitions to executing (swarm.phase_state_store.transition_phase).",
        "eval": None,
    },
    "workbook.evidence-required": {
        "description":
            "A workbook step in a passing state (check-passed / evidence-attached) "
            "must carry evidence (swarm.workbook.validate_workbook_steps).",
        "eval": {"rule": "evidence-required",
                 "states": ["check-passed", "evidence-attached"]},
    },
    "workbook.sequential-order": {
        "description":
            "A workbook step cannot pass before every predecessor in the workbook "
            "order is passing (swarm.workbook.validate_workbook_steps).",
        "eval": {"rule": "sequential-order",
                 "pass_states": ["check-passed", "evidence-attached"]},
    },
    "workbook.waived-requires-gate-ref": {
        "description":
            "A workbook step moves to `waived-by-gate` only with a gate ref "
            "naming the waiving gate. No eval spec by design: this guard is "
            "not machine-readable (evaluate_guard returns not-evaluable) and "
            "is enforced by swarm.workbook.transition, which refuses a "
            "waiveless move with E-CONTRACT.",
        "eval": None,
    },
}

#: Named-predicate registry (U4): guard name -> pure predicate spec (the
#: catalogue entry's ``eval`` data, or ``None`` when the guard has no
#: machine-readable spec). Data only — no lambdas/callables are ever
#: stored in registry tables; :func:`evaluate_guard` interprets the spec.
GUARD_PREDICATES: dict[str, Any] = {
    name: copy.deepcopy(entry.get("eval")) for name, entry in GUARD_CATALOGUE.items()
}

#: Guards as data on edges (U4): table -> edge records
#: ``{"from", "to", "guard"}`` (plus ``"event"`` for event-transitions).
#: Carried in the registry as the additive per-table ``edge_guards``
#: field (present only where non-empty, so other tables' digests do not
#: churn); the entry digest covers it. ``extract_tables`` fails loud if
#: a record names an edge the live table does not list.
EDGE_GUARDS: dict[str, tuple[dict[str, Any], ...]] = {
    "swarm.workbook": (
        {"from": "active", "to": "check-passed", "guard": "workbook.evidence-required"},
        {"from": "started", "to": "check-passed", "guard": "workbook.evidence-required"},
        {"from": "active", "to": "evidence-attached", "guard": "workbook.evidence-required"},
        {"from": "started", "to": "evidence-attached", "guard": "workbook.evidence-required"},
        {"from": "pending", "to": "waived-by-gate", "guard": "workbook.waived-requires-gate-ref"},
        {"from": "active", "to": "waived-by-gate", "guard": "workbook.waived-requires-gate-ref"},
        {"from": "started", "to": "waived-by-gate", "guard": "workbook.waived-requires-gate-ref"},
        {"from": "check-failed", "to": "waived-by-gate", "guard": "workbook.waived-requires-gate-ref"},
        {"from": "check-passed", "to": "waived-by-gate", "guard": "workbook.waived-requires-gate-ref"},
        {"from": "evidence-attached", "to": "waived-by-gate", "guard": "workbook.waived-requires-gate-ref"},
    ),
    "swarm.lifecycle": (
        {"from": "waiting", "event": "deps_satisfied", "to": "queued", "guard": "lifecycle.wait-kind"},
        {"from": "waiting", "event": "input_received", "to": "running", "guard": "lifecycle.wait-kind"},
    ),
}


def _normalised_edges(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Every kind's transitions as ``{"from", "to", "event", "guard"}``
    rows (sorted). ``guard`` comes *only* from the entry's
    ``edge_guards`` records: a transition row's own ``guard`` key is
    ignored, so a caller-supplied row cannot add, remove, or swap a
    guard without going through the drift-checked ``edge_guards``."""
    guards = {
        (eg.get("from"), eg.get("to"), eg.get("event")): eg.get("guard")
        for eg in entry.get("edge_guards") or []
        if isinstance(eg, dict)
    }
    rows: list[dict[str, Any]] = []
    kind, transitions = entry.get("kind"), entry.get("transitions")
    normalised: list[dict[str, Any]] = []
    if kind == "state-successors" and isinstance(transitions, dict):
        normalised = [{"from": f, "to": t, "event": None}
                      for f, tos in transitions.items() for t in tos]
    elif kind == "state-pairs" and isinstance(transitions, list):
        normalised = [{"from": a, "to": b, "event": None} for a, b in transitions]
    elif kind == "event-transitions" and isinstance(transitions, list):
        normalised = [{"from": r["from"], "to": r["to"], "event": r.get("event")} for r in transitions]
    for row in normalised:
        row["guard"] = guards.get((row["from"], row["to"], row["event"]))
        rows.append(row)
    return sorted(rows, key=lambda r: (r["from"], r["to"], r["event"] or ""))


def _edge_guard_records(entry: dict[str, Any]) -> list[Any]:
    """Records for exact comparison (sorted): every key is kept, so a
    record carrying extra attacker-controlled keys mismatches the code
    record instead of comparing equal after normalisation. The one
    normalisation retained is ``event=None`` == absent (both mean an
    eventless edge); malformed records are kept verbatim."""
    records: list[Any] = []
    for eg in entry.get("edge_guards") or []:
        if isinstance(eg, dict):
            rec: dict[str, Any] = copy.deepcopy(eg)
            if rec.get("event") is None:
                rec.pop("event", None)
            records.append(rec)
        else:
            records.append(eg)
    return sorted(records, key=lambda r: _canon(r))


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(obj: Any) -> str:
    return hashlib.sha256(_canon(obj)).hexdigest()


def _val(x: Any) -> str:
    return x.value if hasattr(x, "value") else str(x)


def extract_tables() -> dict[str, dict[str, Any]]:
    """Normalise the seven Swarm FSM tables into canonical registry form.

    Lazy imports: the table modules must never import this module at
    module level (emission helpers are called from inside them).
    """
    from . import workbook
    from .lifecycle import TERMINAL_STATES, TRANSITIONS as LC_TRANSITIONS
    from .scheduler_ports import LEGAL_TRANSITIONS as WF_TRANSITIONS, WorkflowStage
    from .taskstore import LEGAL_TRANSITIONS as TS_TRANSITIONS
    from .workpool import TERMINAL_STATES as WP_TERMINAL, TRANSITIONS as WP_TRANSITIONS
    from .sync_queue import TERMINAL_STATES as SQ_TERMINAL, TRANSITIONS as SQ_TRANSITIONS
    from .tracker_sync import TERMINAL_STATES as TR_TERMINAL, TRANSITIONS as TR_TRANSITIONS

    ts_states = sorted(_val(s) for s in TS_TRANSITIONS)
    ts_transitions = {
        _val(frm): sorted(_val(t) for t in tos) for frm, tos in TS_TRANSITIONS.items()
    }
    ts_terminal = sorted(s for s, tos in ts_transitions.items() if not tos)

    lc_states = sorted({s.value for (s, _e) in LC_TRANSITIONS} | {s.value for s in LC_TRANSITIONS.values()})
    lc_events = sorted({e.value for (_, e) in LC_TRANSITIONS})
    lc_transitions = sorted(
        ({"from": frm.value, "event": ev.value, "to": to.value}
         for (frm, ev), to in LC_TRANSITIONS.items()),
        key=lambda r: (r["from"], r["event"], r["to"]),
    )
    lc_terminal = sorted(s.value for s in TERMINAL_STATES)

    wf_pairs = sorted((str(a), str(b)) for (a, b) in WF_TRANSITIONS)
    wf_states = sorted({s.value for s in WorkflowStage} | {p for pair in wf_pairs for p in pair})
    wf_transitions = [[a, b] for (a, b) in wf_pairs]

    wp_states = sorted({s.value for (s, _e) in WP_TRANSITIONS} | {s.value for s in WP_TRANSITIONS.values()})
    wp_events = sorted({e.value for (_, e) in WP_TRANSITIONS})
    wp_transitions = sorted(
        ({"from": frm.value, "event": ev.value, "to": to.value}
         for (frm, ev), to in WP_TRANSITIONS.items()),
        key=lambda r: (r["from"], r["event"], r["to"]),
    )
    wp_terminal = sorted(s.value for s in WP_TERMINAL)

    wb_states = list(workbook.STEP_STATES)
    # Step protocol, modelled from swarm.workbook: a step enters at
    # `pending`/`active` (W2-legacy alias `started`), its checks resolve
    # to check-passed / check-failed, a passed step may attach evidence,
    # a failed step returns to `active`/`started`, and any non-terminal
    # step may be waived by a gate (`waived-by-gate`, gate ref required —
    # enforced by swarm.workbook.transition, not by validate_workbook_steps).
    # The table below is the live STEP_TRANSITIONS, not a copy: the seam
    # (evaluate_guard) and the registry both read this module's source.
    wb_transitions = {frm: list(tos) for frm, tos in workbook.STEP_TRANSITIONS.items()}
    wb_terminal = list(workbook.TERMINAL_STATES)

    tables: dict[str, dict[str, Any]] = {
        "swarm.taskstore": {
            "version": TABLE_VERSIONS["swarm.taskstore"],
            "kind": "state-successors",
            "states": ts_states,
            "transitions": ts_transitions,
            "terminal": ts_terminal,
        },
        "swarm.lifecycle": {
            "version": TABLE_VERSIONS["swarm.lifecycle"],
            "kind": "event-transitions",
            "states": lc_states,
            "events": lc_events,
            "transitions": lc_transitions,
            "terminal": lc_terminal,
        },
        "swarm.workflow": {
            "version": TABLE_VERSIONS["swarm.workflow"],
            "kind": "state-pairs",
            "states": wf_states,
            "transitions": wf_transitions,
        },
        "swarm.workbook": {
            "version": TABLE_VERSIONS["swarm.workbook"],
            "kind": "state-successors",
            "states": wb_states,
            "pass_states": list(workbook.PASS_STATES),
            "transitions": wb_transitions,
            "terminal": wb_terminal,
        },
        "swarm.workpool": {
            "version": TABLE_VERSIONS["swarm.workpool"],
            "kind": "event-transitions",
            "states": wp_states,
            "events": wp_events,
            "transitions": wp_transitions,
            "terminal": wp_terminal,
        },
        # U8 (additive): TrackerSync records, state-successors pinned in
        # swarm.tracker_sync.TRANSITIONS (no terminal states).
        "swarm.tracker-sync": {
            "version": TABLE_VERSIONS["swarm.tracker-sync"],
            "kind": "state-successors",
            "states": sorted(TR_TRANSITIONS),
            "transitions": {frm: sorted(tos) for frm, tos in TR_TRANSITIONS.items()},
            "terminal": sorted(s.value for s in TR_TERMINAL),
        },
        # U8 (additive): SyncQueue outbox + DLQ-entry states, pinned in
        # swarm.sync_queue.TRANSITIONS.
        "swarm.sync-queue": {
            "version": TABLE_VERSIONS["swarm.sync-queue"],
            "kind": "state-successors",
            "states": sorted(SQ_TRANSITIONS),
            "transitions": {frm: sorted(tos) for frm, tos in SQ_TRANSITIONS.items()},
            "terminal": sorted(SQ_TERMINAL),
        },
    }
    for table_id, records in EDGE_GUARDS.items():
        if not records:
            continue
        legal = {(r["from"], r["to"], r["event"]) for r in _normalised_edges(tables[table_id])}
        attached = []
        for rec in records:
            key = (rec.get("from"), rec.get("to"), rec.get("event"))
            if key not in legal:
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"edge guard {rec!r} names an edge {table_id} does not list",
                                 guard=str(rec.get("guard")), table=table_id)
            attached.append(copy.deepcopy(rec))
        tables[table_id]["edge_guards"] = sorted(
            attached, key=lambda r: (r["from"], r["to"], r.get("event") or ""))
    for entry in tables.values():
        body = {k: v for k, v in entry.items() if k != "digest"}
        entry["digest"] = _digest(body)
    return tables


def build_registry(mapping: dict[str, Any] | None = None) -> dict[str, Any]:
    """Assemble the full registry document from the live tables.

    ``mapping`` is the cross-FSM mapping section (authored data). When
    omitted it is carried over from the registry document on disk —
    the generator refreshes tables and guards from code and preserves
    the mapping; the mapping's own consistency is checked by
    :func:`validate_registry`.
    """
    if mapping is None:
        mapping = load_registry()["mapping"]
    doc: dict[str, Any] = {
        "contract": CONTRACT_NAME,
        "contract_version": CONTRACT_VERSION,
        "project": "agent-swarm",
        "tables": extract_tables(),
        "mapping": mapping,
        "guards": dict(GUARD_CATALOGUE),
    }
    doc["digest"] = _digest({k: v for k, v in doc.items() if k != "digest"})
    return doc


# ---------------------------------------------------------------------------
# Registry transport (D1): the hosted registry is a transport swap
# behind load_registry, not a redesign. The external Substrate registry
# service is deferred (UNKNOWN-02 / DECISION-D10 pattern, as in U34's
# DeferredSubstrateTransport): DeferredTransport is the typed placeholder
# and no live call is made from this module.
# ---------------------------------------------------------------------------

#: Env switch selecting the registry transport: unset/empty or "file"
#: (default, in-repo document) or "deferred" (typed E-DEP placeholder).
REGISTRY_TRANSPORT_ENV = "SWARM_LOOP_REGISTRY_TRANSPORT"


class RegistryTransportDeferredError(SwarmError):
    """The registry transport is deferred (D1/DECISION-D10); no live call was attempted."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.E_DEP, message)


def _require_known_registry(name: str, version: str) -> None:
    if (name, version) != (CONTRACT_NAME, CONTRACT_VERSION):
        raise SwarmError(ErrorCode.E_INPUT,
                         f"unknown loop contract registry {(name, version)!r}; "
                         f"known: {(CONTRACT_NAME, CONTRACT_VERSION)!r}")


class RegistryTransport(Protocol):
    """Fetch the registry document for ``(name, version)`` or raise a
    typed SwarmError. No implementation in this repo performs a live
    external call."""

    def fetch(self, name: str, version: str) -> dict[str, Any]:
        ...


class FileTransport:
    """RegistryTransport over the in-repo document: today's behavior."""

    def __init__(self, path: str | Path = REGISTRY_PATH) -> None:
        self.path = Path(path)

    def fetch(self, name: str, version: str) -> dict[str, Any]:
        _require_known_registry(name, version)
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SwarmError(ErrorCode.E_INPUT, f"cannot load loop contract registry {self.path}: {exc}") from exc
        return cast("dict[str, Any]", doc)


class DeferredTransport:
    """RegistryTransport placeholder: external Substrate hosting is
    deferred per program decision D1 (DECISION-D10 / UNKNOWN-02)."""

    def fetch(self, name: str, version: str) -> dict[str, Any]:
        raise RegistryTransportDeferredError(
            f"loop contract registry transport for {(name, version)!r} is deferred "
            "(program decision D1, DECISION-D10/UNKNOWN-02): the hosted Substrate "
            "registry is not wired yet; fall back to the in-repo document via the "
            f"file transport (unset {REGISTRY_TRANSPORT_ENV} or set it to 'file')"
        )


def _selected_transport() -> RegistryTransport:
    raw = (os.environ.get(REGISTRY_TRANSPORT_ENV) or "").strip().lower()
    if raw in ("", "file"):
        return FileTransport()
    if raw == "deferred":
        return DeferredTransport()
    raise SwarmError(ErrorCode.E_INPUT,
                     f"unknown {REGISTRY_TRANSPORT_ENV}={raw!r}; expected 'file' (default) or 'deferred'")


def load_registry(name: str = CONTRACT_NAME, version: str = CONTRACT_VERSION,
                  transport: RegistryTransport | None = None) -> dict[str, Any]:
    """Load the registry document through the selected transport.

    Default (no env pin, no ``transport``) is :class:`FileTransport` over
    ``REGISTRY_PATH`` — identical to the pre-transport behavior. Raises
    SwarmError(E_INPUT) when the document is missing, malformed, or names
    an unknown registry — the registry is load-bearing for fsm_map, so
    absence fails loudly here, never silently. Docs fetched through a
    non-file transport are untrusted until they validate: contract/version
    match, top-level digest recompute, and :func:`validate_registry`
    must all pass before the doc is returned.
    """
    chosen: RegistryTransport = transport if transport is not None else _selected_transport()
    doc = chosen.fetch(name, version)
    if not isinstance(doc, dict) or doc.get("contract") != name:
        raise SwarmError(ErrorCode.E_INPUT, f"loop contract registry fetched via {type(chosen).__name__} is not a {name!r} document")
    if doc.get("contract_version") != version:
        raise SwarmError(ErrorCode.E_INPUT, f"loop contract registry fetched via {type(chosen).__name__} is not version {version!r}")
    if not isinstance(chosen, FileTransport):
        expected = _digest({k: v for k, v in doc.items() if k != "digest"})
        if doc.get("digest") != expected:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"registry digest drift: fetched digest {doc.get('digest')!r} != recomputed {expected!r}; "
                             "regenerate with scripts/_gen_loop_contract_registry.py")
        validate_registry(doc)
    return doc


def table_entry(table_id: str, registry: dict[str, Any] | None = None) -> dict[str, Any]:
    # The table set is closed (TABLE_IDS, hardcoded in extract_tables):
    # a caller-supplied registry cannot introduce a custom table with
    # no code ground truth to drift-check against.
    if table_id not in TABLE_IDS:
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"unknown loop-contract table {table_id!r}; known: {sorted(TABLE_IDS)}",
                         table=table_id)
    reg = registry if registry is not None else load_registry()
    entry = (reg.get("tables") or {}).get(table_id)
    if not isinstance(entry, dict):
        raise SwarmError(ErrorCode.E_CONTRACT, f"unknown loop-contract table {table_id!r}; known: {sorted(reg.get('tables') or {})}",
                         table=table_id)
    return cast("dict[str, Any]", entry)


def validate_registry(registry: dict[str, Any] | None = None) -> None:
    """Fail closed (SwarmError E_CONTRACT) when the registry document
    disagrees with the live tables or its mapping names unknown states."""
    reg = registry if registry is not None else load_registry()
    fresh = extract_tables()
    if isinstance(reg.get("guards"), dict) and reg["guards"] != GUARD_CATALOGUE:
        raise SwarmError(ErrorCode.E_CONTRACT,
                         "registry guards drifted from the hardcoded GUARD_CATALOGUE; "
                         "regenerate with scripts/_gen_loop_contract_registry.py")
    for table_id, on_disk in (reg.get("tables") or {}).items():
        if table_id not in fresh:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"registry names unknown table {table_id!r}; known: {sorted(fresh)} "
                             "(custom caller-supplied tables have no code ground truth)",
                             table=table_id)
        for eg in (on_disk.get("edge_guards") or []) if isinstance(on_disk, dict) else []:
            if (not isinstance(eg, dict) or not isinstance(eg.get("guard"), str)
                    or eg["guard"] not in GUARD_CATALOGUE):
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"edge guard {eg!r} in table {table_id} names an unknown guard",
                                 guard=str(eg.get("guard")) if isinstance(eg, dict) else None,
                                 table=table_id)
            if table_id in fresh:
                legal = {(r["from"], r["to"], r["event"])
                         for r in _normalised_edges(fresh[table_id])}
                if (eg.get("from"), eg.get("to"), eg.get("event")) not in legal:
                    raise SwarmError(ErrorCode.E_CONTRACT,
                                     f"edge guard {eg!r} names an edge {table_id} does not list",
                                     guard=eg["guard"], table=table_id)
        if table_id in fresh and isinstance(on_disk, dict):
            # Completeness, fail-loud here: a subset (removal) must not pass
            # merely because every remaining record is individually legal.
            if _edge_guard_records(on_disk) != _edge_guard_records(fresh[table_id]):
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"edge_guards in registry table {table_id} drifted from code: "
                                 f"{on_disk.get('edge_guards')!r} != {fresh[table_id].get('edge_guards')!r}; "
                                 "regenerate with scripts/_gen_loop_contract_registry.py",
                                 table=table_id)
    for table_id, entry in fresh.items():
        on_disk = (reg.get("tables") or {}).get(table_id)
        if on_disk is None:
            raise SwarmError(ErrorCode.E_CONTRACT, f"registry is missing table {table_id}", table=table_id)
        # Exact entry equality, not just the digest/version *fields*:
        # a tampered entry can carry the correct digest string while
        # its transitions/states/terminal/edge_guards differ (e.g. a
        # row-level ``guard`` key), so the body itself must match code.
        if on_disk != entry:
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"registry table {table_id} drifted from code: registry (version={on_disk.get('version')}, "
                f"digest={on_disk.get('digest')}) != code (version={entry['version']}, digest={entry['digest']}); "
                "regenerate with scripts/_gen_loop_contract_registry.py",
                table=table_id,
            )
    mapping = reg.get("mapping") or {}
    rows = mapping.get("rows") or {}
    task_states = set(fresh["swarm.taskstore"]["states"])
    run_states = set(fresh["swarm.lifecycle"]["states"])
    stage_states = set(fresh["swarm.workflow"]["states"])
    for task, row in rows.items():
        if task not in task_states:
            raise SwarmError(ErrorCode.E_CONTRACT, f"mapping row names unknown task state {task!r}", table="mapping")
        if row.get("run") not in run_states:
            raise SwarmError(ErrorCode.E_CONTRACT, f"mapping row {task} names unknown run state {row.get('run')!r}", table="mapping")
        if row.get("stage") not in stage_states:
            raise SwarmError(ErrorCode.E_CONTRACT, f"mapping row {task} names unknown stage {row.get('stage')!r}", table="mapping")
    for combo in mapping.get("impossible") or []:
        if len(combo) != 4 or combo[0] not in task_states or combo[1] not in run_states or combo[2] not in stage_states:
            raise SwarmError(ErrorCode.E_CONTRACT, f"impossible combo {combo!r} names an unknown state", table="mapping")


# ---------------------------------------------------------------------------
# F1 transition-event envelope
# ---------------------------------------------------------------------------

_SEQ_LOCK = threading.Lock()
_SEQ_BY_LEDGER: dict[str, "itertools.count[int]"] = {}
#: Per-ledger high-water mark of seqs actually issued by _next_seq in
#: this process. apply_transition_event refuses seqs beyond it: such a
#: seq was never issued here, so accepting it would let a caller
#: pre-apply a crafted record bearing the victim ledger's predictable
#: next seq and suppress the legitimate emission for that seq.
_SEQ_ISSUED_MAX: dict[str, int] = {}


def _next_seq(ledger_key: str) -> int:
    """The next sequence number for one ledger. The sequence belongs to
    the ledger the event lands in, not to the process: two processes
    (or two in-process legs over copies of one store) writing the same
    logical ledger position produce the same seq, and one process
    serving two ledgers keeps two honest sequences."""
    with _SEQ_LOCK:
        counter = _SEQ_BY_LEDGER.get(ledger_key)
        if counter is None:
            counter = _SEQ_BY_LEDGER[ledger_key] = itertools.count(1)
        seq = next(counter)
        _SEQ_ISSUED_MAX[ledger_key] = seq
        return seq


def _ledger_key(root: str | Path | None = None, state_dir: str | Path | None = None) -> str:
    """The identity of the ledger the current sink writes to: the
    runlog events path for the default sink, the sink object for a
    replacement sink (tests, embeddings)."""
    if _sink is None or _sink is _default_sink:
        try:
            from .paths import swarm_dir

            if state_dir is not None:
                return f"runlog:{Path(state_dir) / 'events.jsonl'}"
            return f"runlog:{swarm_dir(root) / 'events.jsonl'}"
        except Exception:  # noqa: BLE001 - seq keying never breaks emission
            return "runlog:default"
    return f"sink:{id(_sink)}"
_RING: deque[dict[str, Any]] = deque(maxlen=512)
_sink: Callable[[dict[str, Any]], Any] | None = None
_dropped = 0
_APPLIED: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
#: Dedupe registry: every (ledger, dedupe-key) ever applied. Unlike the
#: bounded _APPLIED snapshot store above, this set is never evicted —
#: flooding >512 distinct events (from any ledger) must not make a
#: replay of an already-applied record look like a first apply.
_APPLIED_KEYS: set[tuple[str, str]] = set()
_APPLY_LOCK = threading.Lock()
_APPLIED_COUNT = 0
_DUPLICATE_COUNT = 0
_ORPHAN_COUNT = 0
_CORRELATED_COUNT = 0


def set_sink(fn: Callable[[dict[str, Any]], Any] | None) -> None:
    """Replace the emission sink (tests, status surfaces). ``None``
    restores the default runlog sink."""
    global _sink
    _sink = fn


def recent_events() -> list[dict[str, Any]]:
    return [copy.deepcopy(ev) for ev in _RING]


def dropped_events() -> int:
    return _dropped


_DEDUPE_FIELDS = ("contract", "contract_version", "kind", "table", "table_version",
                  "table_digest", "entity", "graph_id", "phase_id", "correlation_id",
                  "from", "to", "event", "guards", "seq")


def transition_dedupe_key(ev: dict[str, Any]) -> str:
    """Idempotent-apply identity of one transition record (U31): sha256
    of the canonical envelope identity, ``seq`` included — ``seq`` is
    the per-ledger cursor stamp (U11), so the same ledger record
    replayed collides while a fresh emission (new ``seq``) applies.
    Legacy seq-less records dedupe on the remaining content."""
    return _digest({k: ev.get(k) for k in _DEDUPE_FIELDS})


def _got_correlated(ev: dict[str, Any]) -> bool:
    """GoT parent correlation: a non-empty ``graph_id`` names the
    parent graph (U7 record). ``phase_id`` alone locates nothing."""
    graph_id = ev.get("graph_id")
    return isinstance(graph_id, str) and bool(graph_id)


def transition_metrics() -> dict[str, int]:
    """Snapshot of the apply counters (the ``dropped_events`` pattern):
    first-applies, duplicates suppressed, and the orphan/correlated
    split — orphans are applied transitions with no GoT parent."""
    with _APPLY_LOCK:
        return {"applied": _APPLIED_COUNT, "duplicates": _DUPLICATE_COUNT,
                "orphans": _ORPHAN_COUNT, "correlated": _CORRELATED_COUNT}


def apply_transition_event(ev: dict[str, Any], *, ledger_key: str | None = None) -> bool:
    """Apply one transition record idempotently; True when this record
    becomes effective, False when the same record was already applied.

    The registry is scoped by ledger identity (the same keying
    ``_next_seq`` uses): ``seq`` is only unique within its ledger, so
    one ledger's record never suppresses another's. First apply
    stores the record, appends it to the recent-events ring and
    counts it (orphan when no ``graph_id`` parent); a duplicate only
    increments the duplicate counter.
    """
    global _APPLIED_COUNT, _DUPLICATE_COUNT, _ORPHAN_COUNT, _CORRELATED_COUNT
    validate_event(ev)
    ledger = ledger_key or _ledger_key()
    seq = ev.get("seq")
    if seq is not None:
        with _SEQ_LOCK:
            issued_max = _SEQ_ISSUED_MAX.get(ledger, 0)
        if seq > issued_max:
            # Ledger-cursor check: this seq was never issued for this
            # ledger in this process, so the record cannot be a genuine
            # ledger record (e.g. a crafted pre-apply predicting the
            # next seq). Refuse it without marking anything applied, so
            # the legitimate emission for that seq still fires.
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"loop event seq {seq!r} is ahead of the issued cursor {issued_max} "
                f"for ledger {ledger!r}: record was never issued for this ledger",
                table=str(ev.get("table")),
            )
    key = (ledger, transition_dedupe_key(ev))
    # Snapshot before storing: the caller (and emit_transition's return
    # value, and any sink) keeps a reference to ``ev`` and may mutate
    # it after emission; the dedupe record and ring must not alias it.
    snapshot = copy.deepcopy(ev)
    with _APPLY_LOCK:
        if key in _APPLIED_KEYS:
            _DUPLICATE_COUNT += 1
            return False
        _APPLIED_KEYS.add(key)
        _APPLIED[key] = snapshot
        # Only the snapshot store is bounded; _APPLIED_KEYS above is
        # never evicted, so a flood cannot resurrect a deduped record.
        while len(_APPLIED) > 512:
            _APPLIED.popitem(last=False)
        _RING.append(snapshot)
        _APPLIED_COUNT += 1
        if _got_correlated(snapshot):
            _CORRELATED_COUNT += 1
        else:
            _ORPHAN_COUNT += 1
    return True


def _default_sink(event: dict[str, Any], *, root: str | Path | None = None,
                  state_dir: str | Path | None = None) -> None:
    try:
        from .runlog import emit as runlog_emit
    except ImportError:
        return
    runlog_emit("loop.transition", event, source="swarm.loop_contract",
                correlation_id=event.get("correlation_id") if isinstance(event.get("correlation_id"), str) else None,
                root=root, state_dir=state_dir)


def build_transition_event(*, table: str, entity_kind: str, entity_id: str,
                           frm: str | None, to: str, event: str | None = None,
                           graph_id: str | None = None, correlation_id: str | None = None,
                           guards: tuple[str, ...] | list[str] = (),
                           phase_id: str | None = None,
                           registry: dict[str, Any] | None = None,
                           ledger_key: str | None = None) -> dict[str, Any]:
    """Build one F1 transition event. ``frm=None`` is an entry event
    (creation, not a transition — the fsm.py convention). The event
    pins the table's ``(version, digest)`` from the registry so a
    consumer can tell exactly which table the transition was legal
    under."""
    entry = table_entry(table, registry)
    return {
        "contract": CONTRACT_NAME,
        "contract_version": CONTRACT_VERSION,
        "kind": "transition",
        "table": table,
        "table_version": entry["version"],
        "table_digest": entry["digest"],
        "entity": {"kind": entity_kind, "id": entity_id},
        "graph_id": graph_id,
        "correlation_id": correlation_id,
        "phase_id": phase_id,
        "from": frm,
        "to": to,
        "event": event,
        "guards": list(guards),
        "seq": _next_seq(ledger_key or _ledger_key()),
    }


def validate_event(ev: Any, registry: dict[str, Any] | None = None) -> None:
    """Fail closed (SwarmError E_CONTRACT) when ``ev`` is not a legal
    F1 transition event under the registry: required fields, known
    table, pinned version/digest, known states, and — for non-entry
    events — a transition the table actually lists."""
    if not isinstance(ev, dict):
        raise SwarmError(ErrorCode.E_CONTRACT, f"loop event must be a mapping, got {type(ev).__name__}")
    for key in ("contract", "contract_version", "kind", "table", "table_version", "table_digest", "entity", "to"):
        if key not in ev:
            raise SwarmError(ErrorCode.E_CONTRACT, f"loop event missing field {key!r}")
    if ev.get("phase_id") is not None and not isinstance(ev.get("phase_id"), str):
        raise SwarmError(ErrorCode.E_CONTRACT, f"loop event phase_id must be a string or null, got {ev.get('phase_id')!r}")
    seq = ev.get("seq")
    if seq is not None and (not isinstance(seq, int) or isinstance(seq, bool) or seq < 1):
        raise SwarmError(ErrorCode.E_CONTRACT, f"loop event seq must be a positive integer or null, got {seq!r}")
    if ev["contract"] != CONTRACT_NAME or ev["kind"] != "transition":
        raise SwarmError(ErrorCode.E_CONTRACT, f"not a {CONTRACT_NAME} transition event: {ev.get('contract')!r}/{ev.get('kind')!r}")
    entry = table_entry(str(ev["table"]), registry)
    if ev["table_version"] != entry["version"] or ev["table_digest"] != entry["digest"]:
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"loop event pins table {ev['table']} (version={ev['table_version']}, digest={ev['table_digest']}) "
            f"but the registry names (version={entry['version']}, digest={entry['digest']})",
            table=str(ev["table"]),
        )
    states = set(entry["states"])
    frm, to = ev.get("from"), ev.get("to")
    if to not in states:
        raise SwarmError(ErrorCode.E_CONTRACT, f"loop event names unknown 'to' state {to!r} for {ev['table']}", table=str(ev["table"]))
    if frm is None:
        return  # entry event: creation, not a transition
    if frm not in states:
        raise SwarmError(ErrorCode.E_CONTRACT, f"loop event names unknown 'from' state {frm!r} for {ev['table']}", table=str(ev["table"]))
    kind = entry["kind"]
    transitions = entry["transitions"]
    if kind == "state-successors":
        legal = to in (transitions.get(frm) or [])
    elif kind == "state-pairs":
        legal = [frm, to] in transitions
    elif kind == "event-transitions":
        legal = any(r["from"] == frm and r["to"] == to and (ev.get("event") is None or r["event"] == ev.get("event"))
                    for r in transitions)
    else:  # pragma: no cover - registry kinds are closed above
        legal = False
    if not legal:
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"illegal loop transition for {ev['table']}: from={frm!r} to={to!r} event={ev.get('event')!r}",
            table=str(ev["table"]),
        )


def emit_transition(*, table: str, entity_kind: str, entity_id: str,
                    frm: str | None, to: str, event: str | None = None,
                    graph_id: str | None = None, correlation_id: str | None = None,
                    guards: tuple[str, ...] | list[str] = (),
                    phase_id: str | None = None,
                    root: str | Path | None = None, state_dir: str | Path | None = None) -> dict[str, Any] | None:
    """Build, validate and emit one F1 transition event. Fail-open: any
    failure (bad registry, broken sink) is counted and ``None`` is
    returned — emission never breaks the transition it describes.

    `root` / `state_dir` steer the default runlog sink to the ledger
    of the store that made the transition (a store knows its own
    state directory; cwd-relative resolution would land the record in
    whatever directory the caller happens to run from). A replacement
    sink owns its destination and ignores them."""
    global _dropped, _DUPLICATE_COUNT
    try:
        ledger_key = _ledger_key(root, state_dir)
        ev = build_transition_event(table=table, entity_kind=entity_kind, entity_id=entity_id,
                                    frm=frm, to=to, event=event, graph_id=graph_id,
                                    correlation_id=correlation_id, guards=guards,
                                    phase_id=phase_id, ledger_key=ledger_key)
        validate_event(ev)
        with _APPLY_LOCK:
            duplicate = (ledger_key, transition_dedupe_key(ev)) in _APPLIED_KEYS
            if duplicate:
                _DUPLICATE_COUNT += 1
        if duplicate:
            return ev  # same ledger record replayed: already effective, sink not re-fired
    except Exception:  # noqa: BLE001 - fail-open by contract
        _dropped += 1
        return None
    try:
        if _sink is None:
            _default_sink(ev, root=root, state_dir=state_dir)
        else:
            _sink(ev)
    except Exception:  # noqa: BLE001 - fail-open by contract
        # The sink/downstream failed, so the emission was NOT delivered:
        # leave the record unapplied (no dedupe mark) so a retry/replay
        # of this same record can fire the sink instead of hitting the
        # duplicate branch and losing the emission permanently.
        _dropped += 1
        return ev
    try:
        apply_transition_event(ev, ledger_key=ledger_key)
    except Exception:  # noqa: BLE001 - fail-open by contract
        _dropped += 1
    return ev


def resolve_replay_table(table: str, table_version: str | None = None,
                         registry: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve ``(table, table_version)`` to the registry table entry
    a replay must walk (U3): the persisted stamp names the table the
    transition was legal under, so replay resolves by that pair, never
    by today's code alone.

    - Stamped and equal to the registry entry's version → that entry,
      ``inferred=False``.
    - Unstamped (``table_version is None`` — a legacy row read before
      the U3 backfill) → the current entry with ``inferred=True`` and a
      WARNING log: the inference is recorded, never silent.
    - Any other version → SwarmError(E_CONTRACT) naming the unknown
      version and the known one. Unknown versions are refused loudly,
      never guessed at.
    """
    entry = table_entry(table, registry)
    if table_version is None:
        _LOG.warning("replay of unstamped %s transition: inferring current table_version %r",
                     table, entry["version"])
        return {"table": table, "version": entry["version"], "entry": entry, "inferred": True}
    if table_version != entry["version"]:
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"unknown table_version {table_version!r} for {table!r}; known: {entry['version']!r}",
            table=table,
        )
    return {"table": table, "version": entry["version"], "entry": entry, "inferred": False}


def resolve_replay_for_record(table: str, record: Any,
                              registry: dict[str, Any] | None = None) -> dict[str, Any]:
    """Replay resolution for one persisted transition record (U3): a
    TaskStore audit row (``to_state``/``table_version``) or an F1
    envelope (``to``/``table_version``). Returns
    :func:`resolve_replay_table`'s dict plus ``state`` — the state half
    of the persisted ``(state, table_version)`` pair. A record without
    a stamp resolves as unstamped (current-table fallback, logged)."""
    if not isinstance(record, dict):
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"transition record for {table!r} is not a mapping: {record!r}",
                         table=table)
    resolved = resolve_replay_table(table, record.get("table_version"), registry)
    resolved["state"] = record.get("to_state", record.get("to"))
    return resolved


# ---------------------------------------------------------------------------
# Guard evaluation (SW-8): the registry is the definition
# ---------------------------------------------------------------------------

def evaluate_guard(name: str, context: dict[str, Any],
                   registry: dict[str, Any] | None = None) -> dict[str, Any]:
    """Evaluate one catalogue guard against ``context`` and return the
    verdict ``{"guard", "verdict", "reason"}``.

    The evaluation is *data-driven*: it interprets the guard's ``eval``
    spec from the registry (see GUARD_CATALOGUE), so any layer that
    interprets the same spec — Ultrathink's gate, Swarm's gate, a
    hosted evaluator — reaches the same verdict for the same context.
    Guards without an eval spec are enforced by their owning code
    paths, not here; they return ``verdict="not-evaluable"``. Unknown
    guard names fail closed (SwarmError E_CONTRACT).

    Contexts by rule:
    - ``evidence-required``: ``{"state", "evidence"}``.
    - ``sequential-order``: ``{"state", "prior_states": [...]}``.
    - ``evidence-digest``: ``{"verdict", "evidence": {...}}``.
    """
    entry = resolve_guard(name, registry)
    spec = entry.get("eval")
    if not spec:
        return {"guard": name, "verdict": "not-evaluable",
                "reason": "guard has no machine-readable eval spec; enforced by its owning code path"}
    rule = spec["rule"]
    if rule == "evidence-required":
        state = context.get("state")
        if state not in spec["states"]:
            return {"guard": name, "verdict": "pass",
                    "reason": f"state {state} does not require evidence"}
        if context.get("evidence"):
            return {"guard": name, "verdict": "pass", "reason": "evidence present"}
        return {"guard": name, "verdict": "fail",
                "reason": f"state {state} requires evidence"}
    if rule == "sequential-order":
        state = context.get("state")
        if state not in spec["pass_states"]:
            return {"guard": name, "verdict": "pass",
                    "reason": f"state {state} is not a passing state"}
        priors = context.get("prior_states") or []
        if all(s in spec["pass_states"] for s in priors):
            return {"guard": name, "verdict": "pass",
                    "reason": "all predecessors passing"}
        return {"guard": name, "verdict": "fail",
                "reason": "a predecessor is not in a passing state"}
    if rule == "evidence-digest":
        if context.get("verdict") != spec["applies_to_verdict"]:
            return {"guard": name, "verdict": "pass",
                    "reason": f"guard applies only to verdict {spec['applies_to_verdict']}"}
        evidence = context.get("evidence") or {}
        value = evidence.get(spec["field"])
        if isinstance(value, str) and re.match(spec["pattern"], value):
            return {"guard": name, "verdict": "pass",
                    "reason": f"evidence.{spec['field']} matches the required pattern"}
        return {"guard": name, "verdict": "fail",
                "reason": f"evidence.{spec['field']} missing or not matching the required pattern"}
    raise SwarmError(ErrorCode.E_CONTRACT, f"guard {name!r} names unknown eval rule {rule!r}",
                     guard=name)


def resolve_guard(name: str, registry: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return the catalogue/registry entry for guard ``name``.

    Unknown names fail loud (SwarmError E_CONTRACT) — guards are cited
    by name as data, so a dangling name is a contract error, never a
    silent pass."""
    # GUARD_CATALOGUE is the only definition: a caller-supplied registry
    # can neither redefine a known guard's spec nor introduce a
    # registry-only guard (e.g. a trivially-passing eval spec on a
    # custom table). ``registry`` is accepted for call compatibility
    # but never trusted for guard resolution.
    if name in GUARD_CATALOGUE:
        return copy.deepcopy(GUARD_CATALOGUE[name])
    raise SwarmError(ErrorCode.E_CONTRACT,
                     f"unknown guard {name!r}; known: {sorted(GUARD_CATALOGUE)}",
                     guard=name)


def evaluate_edge_guard(name: str, context: dict[str, Any],
                        registry: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve an edge's guard name through the registry, then evaluate
    it pure via :func:`evaluate_guard`. Unknown names raise SwarmError."""
    return evaluate_guard(name, context, registry)


def simulate_walk(table_id: str, start: str, context: dict[str, Any] | None = None, *,
                  steps: Any = None, registry: dict[str, Any] | None = None,
                  max_steps: int = 64) -> dict[str, Any]:
    """Pure simulation driver: walk ``table_id`` from ``start`` applying
    each edge's guard (data) to ``context``. Never mutates ``context``.

    ``steps`` is the intended walk: target states, or ``{"to", "event"}``
    dicts. Without ``steps``, walk greedily (successors sorted by
    ``(to, event)``, skipping visited states). A ``fail`` or
    ``not-evaluable`` guard verdict blocks the walk fail-closed (the
    owning code path still enforces not-evaluable guards for real).
    Illegal steps, unknown start/table/guard raise SwarmError.

    Returns ``{"table", "start", "path", "status", "final", "blocked_at",
    "guards"}``; ``blocked_at`` is ``{"state", "to", "guard", "verdict",
    "reason"}`` or ``None``. Status is ``completed`` (steps done),
    ``blocked``, ``terminal`` (greedy reached a terminal state), or
    ``incomplete`` (greedy stuck / ``max_steps``)."""
    if registry is not None:
        entry: dict[str, Any] = table_entry(table_id, registry)  # rejects non-TABLE_IDS
        fresh_entry = extract_tables().get(table_id)
        if fresh_entry is None:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"unknown loop-contract table {table_id!r}; known: {sorted(TABLE_IDS)}",
                             table=table_id)
        # Exact drift check: the whole entry body (transitions incl. any
        # row-level ``guard`` keys, states, terminal, edge_guards with
        # all keys) and the normalised edges must match code — keeping
        # the correct digest/version strings alone is not sufficient.
        if entry != fresh_entry or _normalised_edges(entry) != _normalised_edges(fresh_entry):
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"registry table {table_id} drifted from code (entry/edge_guards/transitions); "
                             "refusing to simulate against an unverified registry",
                             table=table_id)
    else:
        found = extract_tables().get(table_id)
        if found is None:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"unknown loop-contract table {table_id!r}; known: {sorted(TABLE_IDS)}",
                             table=table_id)
        entry = found
    if start not in (entry.get("states") or []):
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"unknown start state {start!r} for {table_id}",
                         table=table_id)
    ctx = dict(context or {})
    edges: dict[str, list[dict[str, Any]]] = {}
    for row in _normalised_edges(entry):
        edges.setdefault(row["from"], []).append(row)
    for rows in edges.values():
        rows.sort(key=lambda r: (r["to"], r["event"] or ""))
    path, guard_log = [start], []
    used_edges: set[tuple[Any, Any, Any]] = set()

    def take(edge: dict[str, Any]) -> dict[str, Any] | None:
        """Evaluate one edge; append + advance, or return blocked_at."""
        name = edge.get("guard")
        if name is not None:
            verdict = evaluate_edge_guard(
                name, {**ctx, "from": edge["from"], "state": edge["to"],
                       "to": edge["to"], "event": edge["event"]}, registry)
        else:
            verdict = {"guard": None, "verdict": "pass", "reason": "no guard on edge"}
        if verdict["verdict"] != "pass":
            return {"state": edge["from"], "to": edge["to"], "guard": name,
                    "verdict": verdict["verdict"], "reason": verdict["reason"]}
        # Only taken edges enter the audit log; blocked attempts surface
        # via blocked_at, so guards[i] always gated path[i+1].
        guard_log.append({"from": edge["from"], "to": edge["to"], "event": edge["event"],
                          "guard": name, "verdict": verdict["verdict"],
                          "reason": verdict["reason"]})
        used_edges.add((edge["from"], edge["to"], edge["event"]))
        path.append(edge["to"])
        return None

    def result(status: str, blocked_at: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"table": table_id, "start": start, "path": path, "status": status,
                "final": path[-1], "blocked_at": blocked_at, "guards": guard_log}

    if steps is not None:
        current = start
        for step in steps:
            to, event = (step.get("to"), step.get("event")) if isinstance(step, dict) else (step, None)
            to_edges = [e for e in edges.get(current, []) if e["to"] == to]
            # Fail loud whenever the step omits the event on an
            # event-bearing edge — including a mixed table where an
            # eventless edge to the same target exists. Never default
            # silently to the event=None edge.
            if event is None and to_edges and (
                    entry.get("kind") == "event-transitions"
                    or any(e["event"] is not None for e in to_edges)):
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"underspecified simulated step {current!r} -> {to!r} in {table_id}: "
                                 f"ambiguous event-transition (events={[e['event'] for e in to_edges]!r}); "
                                 "specify 'event' to disambiguate",
                                 table=table_id)
            candidates = [e for e in to_edges if e["event"] == event]
            if not candidates:
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"illegal simulated step {current!r} -> {to!r} "
                                 f"(event={event!r}) in {table_id}",
                                 table=table_id)
            if len(candidates) > 1:
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"ambiguous simulated step {current!r} -> {to!r} in {table_id}: "
                                 f"multiple edges match (events={[c['event'] for c in candidates]!r}); "
                                 "specify 'event' to disambiguate",
                                 table=table_id)
            blocked = take(candidates[0])
            if blocked is not None:
                return result("blocked", blocked)
            current = path[-1]
        return result("completed")

    terminal = set(entry.get("terminal") or [])
    while len(path) - 1 < max_steps:
        current = path[-1]
        if current in terminal:
            return result("terminal")
        # Revisits/self-transitions are legitimate: forbid re-taking an
        # *edge* already in this walk, not a state already in the path.
        # Candidates are grouped by destination: only the first edge
        # (sorted by (to, event)) per destination is considered this
        # step, so a guard-blocked event cannot be silently replaced
        # by a different event to the same destination.
        candidates = []
        seen_to: set[Any] = set()
        for e in edges.get(current, []):
            key = (e["from"], e["to"], e["event"])
            if key in used_edges or e["to"] in seen_to:
                continue
            seen_to.add(e["to"])
            candidates.append(e)
        if not candidates:
            return result("incomplete")
        first_blocked = None
        for cand in candidates:
            blocked = take(cand)
            if blocked is None:
                break
            if first_blocked is None:
                first_blocked = blocked
        else:
            return result("blocked", first_blocked)
    return result("terminal" if path[-1] in terminal else "incomplete")
