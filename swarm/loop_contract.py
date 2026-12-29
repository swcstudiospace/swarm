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
  / :func:`validate_event` / :func:`emit_transition`. Emission sink
  failures are fail-open (drops are counted, see
  :func:`dropped_events`), but contract/guard validation failures are
  fail-closed: the specific ``SwarmError`` surfaces to the caller. The
  default sink forwards to
  ``swarm.runlog`` as ``loop.transition`` events and keeps a bounded
  in-memory ring (:func:`recent_events`) for status surfaces.

Pure stdlib + ``swarm.errors`` at import time; the table modules are
imported lazily inside the extraction functions so importing this
module never creates an import cycle.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import hmac
import itertools
import os
import re
import secrets
import stat
import threading
import time
import json
import logging
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol, cast

from .errors import ErrorCode, SwarmError
from .continuum import kernel

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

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

REGISTRY_TRANSPORT_ENV = "SWARM_LOOP_REGISTRY_TRANSPORT"

CONTRACT_NAME = "loop-contract"
CONTRACT_VERSION = "1"

REGISTRY_PATH = Path(__file__).with_name("loop_contract_registry.json")

#: The five Swarm tables registered against the contract.
TABLE_IDS = ("swarm.taskstore", "swarm.lifecycle", "swarm.workflow", "swarm.workbook", "swarm.workpool",
             "swarm.tracker-sync", "swarm.sync-queue")

#: Registry version of each table. Bump when a table's *semantics*
#: change (a digest change alone is a content change, not a version).
TABLE_VERSIONS: dict[str, str] = {
    "swarm.taskstore": "1",
    "swarm.lifecycle": "1",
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
            "Resolution events out of wait-kind states require the matching explicit "
            "wait_kind (swarm.lifecycle); legacy `waiting` resolves only via await_* refinement.",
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
        {"from": "waiting_dependency", "event": "deps_satisfied", "to": "queued", "guard": "lifecycle.wait-kind"},
        {"from": "waiting_input", "event": "input_received", "to": "running", "guard": "lifecycle.wait-kind"},
        {"from": "waiting_realm", "event": "realm_resolved", "to": "running", "guard": "lifecycle.wait-kind"},
        {"from": "waiting_foreign", "event": "foreign_resolved", "to": "running", "guard": "lifecycle.wait-kind"},
        {"from": "waiting_bus", "event": "bus_resolved", "to": "running", "guard": "lifecycle.wait-kind"},
        {"from": "waiting_plane", "event": "plane_resolved", "to": "running", "guard": "lifecycle.wait-kind"},
    ),
}


def _normalised_edges(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Every kind's transitions as ``{"from", "to", "event", "guard"}``
    rows (sorted). ``guard`` comes *only* from the entry's
    ``edge_guards`` records: a transition row's own ``guard`` key is
    ignored, so a caller-supplied row cannot add, remove, or swap a
    guard without going through the drift-checked ``edge_guards``."""
    try:
        guards: dict[tuple[Any, Any, Any], Any] = {}

        def register_guard(eg: Any) -> None:
            if not isinstance(eg, dict):
                return
            key = (eg.get("from"), eg.get("to"), eg.get("event"))
            if key in guards:
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"duplicate edge guard for edge {key!r}: ambiguous guard definition")
            guards[key] = eg.get("guard")

        kernel.each(register_guard, entry.get("edge_guards") or [])
        kind, transitions = entry.get("kind"), entry.get("transitions")
        normalised: list[dict[str, Any]] = []
        if kind == "state-successors" and isinstance(transitions, dict):
            normalised = [{"from": f, "to": t, "event": None}
                          for f, tos in transitions.items() for t in tos]
        elif kind == "state-pairs" and isinstance(transitions, list):
            normalised = [{"from": a, "to": b, "event": None} for a, b in transitions]
        elif kind == "event-transitions" and isinstance(transitions, list):
            normalised = [{"from": r["from"], "to": r["to"], "event": r.get("event")} for r in transitions]

        def attach_guard(row: dict[str, Any]) -> None:
            row["guard"] = guards.get((row["from"], row["to"], row["event"]))

        kernel.each(attach_guard, normalised)
        return sorted(normalised, key=lambda r: (r["from"], r["to"], r["event"] or ""))
    except SwarmError:
        raise
    except (TypeError, ValueError, KeyError) as exc:
        # Caller-supplied registries may carry unhashable/unorderable
        # values (e.g. list from/to); fail closed as a contract error,
        # never leak a bare TypeError to callers.
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"malformed registry entry edges: {exc}") from exc


def _edge_guard_records(entry: dict[str, Any]) -> list[Any]:
    """Records for exact comparison (sorted): every key is kept, so a
    record carrying extra attacker-controlled keys mismatches the code
    record instead of comparing equal after normalisation. The one
    normalisation retained is ``event=None`` == absent (both mean an
    eventless edge); malformed records are kept verbatim."""
    def comparable(eg: Any) -> Any:
        if not isinstance(eg, dict):
            return eg
        rec: dict[str, Any] = copy.deepcopy(eg)
        if rec.get("event") is None:
            rec.pop("event", None)
        return rec

    try:
        return sorted((comparable(eg) for eg in entry.get("edge_guards") or []), key=_canon)
    except SwarmError:
        raise
    except (TypeError, ValueError, AttributeError) as exc:
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"malformed edge_guards value: {exc}") from exc


def _canon(obj: Any) -> bytes:
    try:
        return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"registry value is not JSON-serializable: {exc}") from exc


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

    def attach_edge_guards(table_id: str, records: tuple[dict[str, Any], ...]) -> None:
        if not records:
            return
        legal = {(r["from"], r["to"], r["event"]) for r in _normalised_edges(tables[table_id])}

        def verified(rec: dict[str, Any]) -> dict[str, Any]:
            key = (rec.get("from"), rec.get("to"), rec.get("event"))
            if key not in legal:
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"edge guard {rec!r} names an edge {table_id} does not list",
                                 guard=str(rec.get("guard")), table=table_id)
            return copy.deepcopy(rec)

        tables[table_id]["edge_guards"] = sorted(
            (verified(rec) for rec in records), key=lambda r: (r["from"], r["to"], r.get("event") or ""))

    kernel.each_star(attach_edge_guards, EDGE_GUARDS.items())

    def seal(entry: dict[str, Any]) -> None:
        body = {k: v for k, v in entry.items() if k != "digest"}
        entry["digest"] = _digest(body)

    kernel.each(seal, tables.values())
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


def load_registry(
    name: str | None = None,
    version: str | None = None,
    transport: RegistryTransport | None = None,
) -> dict[str, Any]:
    """Load the registry document for ``(name, version)`` (defaulting to
    the in-repo contract) through the selected transport: an explicit
    ``transport`` wins, else ``REGISTRY_TRANSPORT_ENV`` selects
    file/deferred, else the file transport. Raises SwarmError(E_INPUT)
    for an unknown registry, a missing/malformed document, or an
    unknown transport pin — the registry is load-bearing for fsm_map,
    so absence fails loudly here, never silently. Documents fetched
    through an explicit (non-default-file) transport are validated
    against the live tables and their digest; the default file path
    keeps the historical unvalidated read for hot callers."""
    name = CONTRACT_NAME if name is None else name
    version = CONTRACT_VERSION if version is None else version
    _require_known_registry(name, version)
    explicit = transport is not None
    selected: RegistryTransport = transport if transport is not None else _selected_transport()
    doc = selected.fetch(name, version)
    if not isinstance(doc, dict) or doc.get("contract") != CONTRACT_NAME:
        raise SwarmError(ErrorCode.E_INPUT, f"loop contract registry {(name, version)!r} is not a {CONTRACT_NAME} document")
    if explicit or not isinstance(selected, FileTransport):
        validate_registry(doc)
        expected = _digest({k: v for k, v in doc.items() if k != "digest"})
        if doc.get("digest") != expected:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"loop contract registry digest mismatch: expected {expected}, got {doc.get('digest')!r}")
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
    if not isinstance(reg, dict):
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"loop-contract registry must be a mapping, got {type(reg).__name__}",
                         table=table_id)
    raw_tables = reg.get("tables")
    tables: dict[str, Any] = raw_tables if isinstance(raw_tables, dict) else {}
    entry = tables.get(table_id)
    if not isinstance(entry, dict):
        raise SwarmError(ErrorCode.E_CONTRACT, f"unknown loop-contract table {table_id!r}; known: {sorted(tables)}",
                         table=table_id)
    return cast("dict[str, Any]", entry)


def validate_registry(registry: dict[str, Any] | None = None) -> None:
    """Fail closed (SwarmError E_CONTRACT) when the registry document
    disagrees with the live tables or its mapping names unknown states."""
    reg = registry if registry is not None else load_registry()
    if not isinstance(reg, dict):
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"loop-contract registry must be a mapping, got {type(reg).__name__}")
    if reg.get("contract") != CONTRACT_NAME or reg.get("contract_version") != CONTRACT_VERSION:
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"loop-contract registry identity mismatch: "
                         f"{reg.get('contract')!r}/{reg.get('contract_version')!r}; "
                         f"known: {(CONTRACT_NAME, CONTRACT_VERSION)!r}")
    tables = reg.get("tables")
    if not isinstance(tables, dict):
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"loop-contract registry tables must be a mapping, got {type(tables).__name__}")
    fresh = extract_tables()
    if reg.get("guards") != GUARD_CATALOGUE:
        raise SwarmError(ErrorCode.E_CONTRACT,
                         "registry guards drifted from the hardcoded GUARD_CATALOGUE; "
                         "regenerate with scripts/_gen_loop_contract_registry.py")
    # Legal edges computed once per table (not per edge-guard record).
    legal_by_table = {
        tid: {(r["from"], r["to"], r["event"]) for r in _normalised_edges(fresh_entry)}
        for tid, fresh_entry in fresh.items()
    }

    def check_on_disk(table_id: Any, on_disk: Any) -> None:
        if table_id not in fresh:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"registry names unknown table {table_id!r}; known: {sorted(fresh)} "
                             "(custom caller-supplied tables have no code ground truth)",
                             table=table_id)
        if isinstance(on_disk, dict) and on_disk.get("edge_guards"):
            legal = legal_by_table[table_id]
            if not isinstance(on_disk.get("edge_guards"), list):
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"edge_guards in table {table_id} must be a list, got "
                                 f"{type(on_disk.get('edge_guards')).__name__}",
                                 table=table_id)

            def check_guard(eg: Any) -> None:
                if (not isinstance(eg, dict) or not isinstance(eg.get("guard"), str)
                        or eg["guard"] not in GUARD_CATALOGUE):
                    raise SwarmError(ErrorCode.E_CONTRACT,
                                     f"edge guard {eg!r} in table {table_id} names an unknown guard",
                                     guard=str(eg.get("guard")) if isinstance(eg, dict) else None,
                                     table=table_id)
                if not all(isinstance(eg.get(k), (str, type(None)))
                           for k in ("from", "to", "event")):
                    raise SwarmError(ErrorCode.E_CONTRACT,
                                     f"edge guard {eg!r} in table {table_id} has non-string edge fields",
                                     guard=eg["guard"], table=table_id)
                if (eg.get("from"), eg.get("to"), eg.get("event")) not in legal:
                    raise SwarmError(ErrorCode.E_CONTRACT,
                                     f"edge guard {eg!r} names an edge {table_id} does not list",
                                     guard=eg["guard"], table=table_id)

            kernel.each(check_guard, on_disk.get("edge_guards") or [])
        if isinstance(on_disk, dict):
            # Completeness, fail-loud here: a subset (removal) must not pass
            # merely because every remaining record is individually legal.
            if _edge_guard_records(on_disk) != _edge_guard_records(fresh[table_id]):
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"edge_guards in registry table {table_id} drifted from code: "
                                 f"{on_disk.get('edge_guards')!r} != {fresh[table_id].get('edge_guards')!r}; "
                                 "regenerate with scripts/_gen_loop_contract_registry.py",
                                 table=table_id)

    kernel.each_star(check_on_disk, tables.items())

    def check_fresh(table_id: str, entry: dict[str, Any]) -> None:
        on_disk = tables.get(table_id)
        if on_disk is not None and not isinstance(on_disk, dict):
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"registry table {table_id} drifted from code: registry entry is "
                f"{type(on_disk).__name__}, not a mapping (version=None, digest=None) != "
                f"code (version={entry['version']}, digest={entry['digest']}); "
                "regenerate with scripts/_gen_loop_contract_registry.py",
                table=table_id,
            )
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

    kernel.each_star(check_fresh, fresh.items())
    mapping = reg.get("mapping") or {}
    if not isinstance(mapping, dict):
        raise SwarmError(ErrorCode.E_CONTRACT, "registry mapping must be a mapping", table="mapping")
    rows = mapping.get("rows") or {}
    if not isinstance(rows, dict):
        raise SwarmError(ErrorCode.E_CONTRACT, "registry mapping rows must be a mapping", table="mapping")
    task_states = set(fresh["swarm.taskstore"]["states"])
    run_states = set(fresh["swarm.lifecycle"]["states"])
    stage_states = set(fresh["swarm.workflow"]["states"])

    def check_mapping_row(task: Any, row: Any) -> None:
        if not isinstance(row, dict):
            raise SwarmError(ErrorCode.E_CONTRACT, f"mapping row {task} is not a mapping", table="mapping")
        if task not in task_states:
            raise SwarmError(ErrorCode.E_CONTRACT, f"mapping row names unknown task state {task!r}", table="mapping")
        if not isinstance(row.get("run"), str) or row.get("run") not in run_states:
            raise SwarmError(ErrorCode.E_CONTRACT, f"mapping row {task} names unknown run state {row.get('run')!r}", table="mapping")
        if not isinstance(row.get("stage"), str) or row.get("stage") not in stage_states:
            raise SwarmError(ErrorCode.E_CONTRACT, f"mapping row {task} names unknown stage {row.get('stage')!r}", table="mapping")

    kernel.each_star(check_mapping_row, rows.items())
    _impossible = mapping.get("impossible") or []
    if not isinstance(_impossible, (list, tuple)):
        raise SwarmError(ErrorCode.E_CONTRACT, "registry mapping impossible must be a list", table="mapping")

    def check_combo(combo: Any) -> None:
        if (not isinstance(combo, (list, tuple)) or len(combo) != 4
                or not all(isinstance(c, str) for c in combo)
                or combo[0] not in task_states or combo[1] not in run_states or combo[2] not in stage_states):
            raise SwarmError(ErrorCode.E_CONTRACT, f"impossible combo {combo!r} names an unknown state", table="mapping")

    kernel.each(check_combo, _impossible)


# ---------------------------------------------------------------------------
# F1 transition-event envelope
# ---------------------------------------------------------------------------

_SEQ_LOCK = threading.RLock()
_SEQ_BY_LEDGER: dict[str, "itertools.count[int]"] = {}
_SEQ_HELD: dict[str, int] = {}  # ledger key -> the locked counter fd this process holds


@contextlib.contextmanager
def _ledger_lock(ledger_key: str) -> Iterator[int | None]:
    """Hold one run-log ledger's ``events.jsonl.seq`` counter under an exclusive flock, so that sequence allocation and
    the append it numbers are one step across processes. Yields None for a ledger with no counter file (a replacement
    sink, or a state directory that does not exist or cannot be written)."""
    prefix, _, path = ledger_key.partition(":")
    if prefix != "runlog" or path == "default":
        yield None
        return
    with _SEQ_LOCK:
        if ledger_key in _SEQ_HELD:
            yield _SEQ_HELD[ledger_key]
            return
        try:
            fd = os.open(f"{path}.seq", os.O_RDWR | os.O_CREAT, 0o666)
        except OSError:
            yield None
            return
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            _SEQ_HELD[ledger_key] = fd
            yield fd
        finally:
            _SEQ_HELD.pop(ledger_key, None)
            os.close(fd)


def _max_ledger_seq(log_file: Path) -> int:
    """The highest transition seq already in the ledger and its archives (0 for none)."""
    from .runlog import _iter_event_lines

    def seq_of(line: str) -> int:
        if '"loop.transition"' not in line:
            return 0
        try:
            seq = json.loads(line)["payload"]["seq"]
        except (ValueError, KeyError, TypeError):
            return 0
        return seq if isinstance(seq, int) else 0

    return max(itertools.chain((0,), map(seq_of, _iter_event_lines(log_file))))


def _next_seq(ledger_key: str) -> int:
    """The next sequence number for one ledger. The sequence belongs to
    the ledger the event lands in, not to the process: every script run
    continues the count kept beside a run log, copies of one store at the
    same position produce the same seq, and one process serving two
    ledgers keeps two honest sequences."""
    with _ledger_lock(ledger_key) as fd:
        if fd is not None:
            raw = os.pread(fd, 32, 0).strip()
            last = int(raw) if raw.isdigit() else _max_ledger_seq(Path(ledger_key.partition(":")[2]))
            digits = b"%d" % (last + 1)
            os.pwrite(fd, digits, 0)
            os.ftruncate(fd, len(digits))  # a longer unreadable value must not leave a tail
            return last + 1
    with _SEQ_LOCK:
        counter = _SEQ_BY_LEDGER.get(ledger_key)
        if counter is None:
            counter = _SEQ_BY_LEDGER[ledger_key] = itertools.count(1)
        return next(counter)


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


def set_sink(fn: Callable[[dict[str, Any]], Any] | None) -> None:
    """Replace the emission sink (tests, status surfaces). ``None``
    restores the default runlog sink."""
    global _sink
    _sink = fn


def recent_events() -> list[dict[str, Any]]:
    return list(_RING)


def dropped_events() -> int:
    return _dropped


def _default_sink(event: dict[str, Any], *, root: str | Path | None = None,
                  state_dir: str | Path | None = None, tee: bool = True) -> dict[str, Any] | None:
    try:
        from .runlog import emit as runlog_emit
    except ImportError:
        return None
    return runlog_emit("loop.transition", event, source="swarm.loop_contract",
                       correlation_id=event.get("correlation_id") if isinstance(event.get("correlation_id"), str) else None,
                       root=root, state_dir=state_dir, tee=tee)


_APPLIED: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
# F-36: dedupe keys are never evicted (only the payload cache above is
# bounded), so a replay older than the cache bound still dedupes
# instead of re-applying. Keys are (ledger identity, content digest)
# pairs -- small, and forgetting one would silently double-apply.
_APPLIED_KEYS: set[tuple[str, str]] = set()

_APPLIED_COUNT = 0

_DUPLICATE_COUNT = 0

_ORPHAN_COUNT = 0

_CORRELATED_COUNT = 0

_APPLY_LOCK = threading.Lock()

_DEDUPE_FIELDS = ("contract", "contract_version", "kind", "table", "table_version",
                  "table_digest", "entity", "graph_id", "phase_id", "correlation_id",
                  "from", "to", "event", "guards", "seq")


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


class RegistryTransport(Protocol):
    """Fetch the registry document for ``(name, version)`` or raise a
    typed SwarmError. No implementation in this repo performs a live
    external call."""

    def fetch(self, name: str, version: str) -> dict[str, Any]:
        ...


class RegistryTransportDeferredError(SwarmError):
    """The registry transport is deferred (D1/DECISION-D10); no live call was attempted."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.E_DEP, message)


def _got_correlated(ev: dict[str, Any]) -> bool:
    """GoT parent correlation: a non-empty ``graph_id`` names the
    parent graph (U7 record). ``phase_id`` alone locates nothing."""
    graph_id = ev.get("graph_id")
    return isinstance(graph_id, str) and bool(graph_id)


def _require_known_registry(name: str, version: str) -> None:
    if (name, version) != (CONTRACT_NAME, CONTRACT_VERSION):
        raise SwarmError(ErrorCode.E_INPUT,
                         f"unknown loop contract registry {(name, version)!r}; "
                         f"known: {(CONTRACT_NAME, CONTRACT_VERSION)!r}")


def _selected_transport() -> RegistryTransport:
    raw = (os.environ.get(REGISTRY_TRANSPORT_ENV) or "").strip().lower()
    if raw in ("", "file"):
        return FileTransport()
    if raw == "deferred":
        return DeferredTransport()
    raise SwarmError(ErrorCode.E_INPUT,
                     f"unknown {REGISTRY_TRANSPORT_ENV}={raw!r}; expected 'file' (default) or 'deferred'")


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
    key = (ledger_key or _ledger_key(), transition_dedupe_key(ev))
    with _APPLY_LOCK:
        if key in _APPLIED_KEYS:
            _DUPLICATE_COUNT += 1
            return False
        _APPLIED_KEYS.add(key)
        _APPLIED[key] = ev

        def evict_oldest(_: int) -> None:
            _APPLIED.popitem(last=False)

        kernel.each(evict_oldest, range(len(_APPLIED) - 512))
        _RING.append(ev)
        _APPLIED_COUNT += 1
        if _got_correlated(ev):
            _CORRELATED_COUNT += 1
        else:
            _ORPHAN_COUNT += 1
    return True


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


def transition_dedupe_key(ev: dict[str, Any]) -> str:
    """Idempotent-apply identity of one transition record (U31): sha256
    of the canonical envelope identity, ``seq`` included — ``seq`` is
    the per-ledger cursor stamp (U11), so the same ledger record
    replayed collides while a fresh emission (new ``seq``) applies.
    Legacy seq-less records dedupe on the remaining content."""
    return _digest({k: ev.get(k) for k in _DEDUPE_FIELDS})


def transition_metrics() -> dict[str, int]:
    """Snapshot of the apply counters (the ``dropped_events`` pattern):
    first-applies, duplicates suppressed, and the orphan/correlated
    split — orphans are applied transitions with no GoT parent."""
    with _APPLY_LOCK:
        return {"applied": _APPLIED_COUNT, "duplicates": _DUPLICATE_COUNT,
                "orphans": _ORPHAN_COUNT, "correlated": _CORRELATED_COUNT}


def build_transition_event(*, table: str, entity_kind: str, entity_id: str,
                           frm: str | None, to: str, event: str | None = None,
                           graph_id: str | None = None, correlation_id: str | None = None,
                           guards: tuple[str, ...] | list[str] = (),
                           phase_id: str | None = None,
                           registry: dict[str, Any] | None = None,
                           ledger_key: str | None = None,
                           gate_ref: str | None = None,
                           evidence: Any = None,
                           wait_kind: str | None = None,
                           attempt: Any = None, episode: Any = None) -> dict[str, Any]:
    """Build one F1 transition event. ``frm=None`` is an entry event
    (creation, not a transition — the fsm.py convention). The event
    pins the table's ``(version, digest)`` from the registry so a
    consumer can tell exactly which table the transition was legal
    under. ``gate_ref`` names the waiving gate for edges guarded by
    ``workbook.waived-requires-gate-ref`` (enforced in
    :func:`validate_event`); it is carried only when supplied."""
    entry = table_entry(table, registry)
    ev: dict[str, Any] = {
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
    if gate_ref is not None:
        ev["gate_ref"] = gate_ref
    if evidence is not None:
        ev["evidence"] = evidence
    if wait_kind is not None:
        ev["wait_kind"] = wait_kind
    if attempt is not None:
        ev["attempt"] = attempt
    if episode is not None:
        ev["episode"] = episode
    return ev


_KNOWN_GATES = frozenset({"review", "quality", "security", "release"})


def _digest64(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", value.strip()))


# Wait-kind verification key custody: shared across processes via
# SWARM_WAIT_KIND_KEY (hex) or a 0600 key file (SWARM_WAIT_KIND_KEY_FILE
# or <swarm_dir>/wait-kind.key, created O_EXCL so racers converge on one
# key). This module exposes no public mint callable, so a direct
# emit_transition caller cannot forge a proof from (entity,event,kind).
_WAIT_KIND_KEY: bytes | None = None
_WAIT_KIND_KEY_LOCK = threading.Lock()


def _register_wait_kind_key(key: bytes) -> None:
    global _WAIT_KIND_KEY
    key = bytes(key)
    with _WAIT_KIND_KEY_LOCK:
        if _WAIT_KIND_KEY is None:
            _WAIT_KIND_KEY = key
        elif not hmac.compare_digest(_WAIT_KIND_KEY, key):
            raise SwarmError(ErrorCode.E_CONTRACT,
                             "wait-kind key custody conflict: a different key is already registered in this process")


def _load_wait_kind_key() -> bytes:
    global _WAIT_KIND_KEY
    if _WAIT_KIND_KEY is not None:
        return _WAIT_KIND_KEY
    with _WAIT_KIND_KEY_LOCK:
        if _WAIT_KIND_KEY is not None:
            return _WAIT_KIND_KEY
        raw = os.environ.get("SWARM_WAIT_KIND_KEY") or ""
        if raw:
            try:
                key = bytes.fromhex(raw.strip())
            except ValueError as exc:
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 "SWARM_WAIT_KIND_KEY is not valid hex; refusing ephemeral wait-kind key fallback") from exc
            if len(key) < 16:
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 "SWARM_WAIT_KIND_KEY is too short (<16 bytes); refusing ephemeral wait-kind key fallback")
            _WAIT_KIND_KEY = key
            return key
        try:
            from .paths import swarm_dir

            key_file = Path(os.environ["SWARM_WAIT_KIND_KEY_FILE"]) if os.environ.get("SWARM_WAIT_KIND_KEY_FILE") else swarm_dir() / "wait-kind.key"
            key_file.parent.mkdir(parents=True, exist_ok=True)

            def claim_or_read(_: int) -> bytes | None:
                try:
                    fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    _kst = key_file.stat()
                    if (not stat.S_ISREG(_kst.st_mode) or (_kst.st_mode & 0o077)
                            or (hasattr(os, "geteuid") and _kst.st_uid != os.geteuid())):
                        raise SwarmError(ErrorCode.E_CONTRACT,
                                         "wait-kind key file has insecure ownership/permissions; refusing to trust it")
                    try:
                        txt = key_file.read_text(encoding="utf-8").strip()
                        key = bytes.fromhex(txt)
                    except (OSError, ValueError):
                        key = b""
                    if len(key) >= 16:
                        # Racer loser (or later process): converge on the
                        # O_EXCL-created key after the 0600/ownership checks
                        # above. A supplied fingerprint pin, when present,
                        # must still match.
                        pin = (os.environ.get("SWARM_WAIT_KIND_KEY_FINGERPRINT") or "").strip().lower()
                        actual = hashlib.sha256(key).hexdigest()
                        if pin and not hmac.compare_digest(actual, pin):
                            raise SwarmError(ErrorCode.E_CONTRACT,
                                             "pre-existing wait-kind key file does not match "
                                             "SWARM_WAIT_KIND_KEY_FINGERPRINT (sha256 of key); "
                                             "refusing to trust it")
                        return key
                    time.sleep(0.02)
                    return None
                try:
                    key = secrets.token_bytes(32)
                    view = memoryview(key.hex().encode("ascii"))

                    def write_rest(rest: memoryview) -> memoryview | kernel.Land[None]:
                        if not rest:
                            return kernel.Land(None)
                        return rest[os.write(fd, rest):]

                    kernel.drive(write_rest, view)
                    os.fsync(fd)
                except OSError as exc:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    try:
                        key_file.unlink()
                    except OSError:
                        pass
                    raise SwarmError(ErrorCode.E_CONTRACT,
                                     f"cannot create wait-kind key file {key_file}: {exc}") from exc
                else:
                    os.close(fd)
                return key

            found = kernel.first(claim_or_read, range(50))
            if found is not None:
                _WAIT_KIND_KEY = found
                return found
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"wait-kind key file {key_file} stayed empty/invalid; refusing ephemeral per-process wait-kind key fallback")
        except SwarmError:
            raise
        except Exception as exc:  # noqa: BLE001 - fail loud: divergent ephemeral keys break cross-process proofs
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"cannot load wait-kind key: {exc}") from exc


_WAIT_PROOF_MAX_AGE_S = 300.0


def _wait_kind_digest(entity_id: Any, event: Any, wait_kind: Any, *,
                      issued_at: Any = None, nonce: Any = None,
                      episode: Any = None, attempt: Any = None) -> str:
    key = _load_wait_kind_key()
    body: dict[str, Any] = {"entity_id": entity_id, "event": event, "wait_kind": wait_kind}
    if issued_at is not None:
        body["issued_at"] = issued_at
    if nonce is not None:
        body["nonce"] = nonce
    if episode is not None:
        body["episode"] = episode
    if attempt is not None:
        body["attempt"] = attempt
    try:
        msg = json.dumps(body, sort_keys=True).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"wait-kind proof inputs are not JSON-serializable: {exc}") from exc
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def _mint_wait_kind_proof(entity_id: Any, event: Any, wait_kind: Any, *,
                          episode: Any, attempt: Any = 0,
                          issued_at: float | None = None, nonce: str | None = None) -> dict[str, Any]:
    """Owner-side wait-kind proof bound to entity/event/kind plus the
    waiting *episode*, attempt, issue time and a nonce, so a proof
    harvested from runlog/recent_events cannot replay into a later
    waiting episode. Verifier-side freshness is in :func:`_wait_attested`."""
    _require_mint_authority()
    iat = time.time() if issued_at is None else float(issued_at)
    n = nonce or secrets.token_hex(16)
    ep = episode
    att = 0 if attempt is None else attempt
    dig = _wait_kind_digest(entity_id, event, wait_kind, issued_at=iat, nonce=n, episode=ep, attempt=att)
    return {"wait_kind": wait_kind, "digest": dig, "issued_at": iat,
            "nonce": n, "episode": ep, "attempt": att}


MAX_EVIDENCE_BYTES = 16 * 1024 * 1024


def _norm_attempt(attempt: Any) -> Any:
    """One consistent attempt default at every boundary: omitted
    (``None``) means attempt 0 (the first attempt); explicit values
    are validated strictly by the caller (int >= 0, bool refused)."""
    return 0 if attempt is None else attempt


def _require_mint_authority() -> None:
    """Delegate to envelope's owner-authority check (single home for
    the mint-token rule; kept here for existing callers)."""
    from . import envelope

    envelope._require_mint_authority()


def _bounded_file_digest(path: Any) -> str | None:
    """Streaming sha256 of a regular file, bounded: non-regular files
    (/dev/zero, fifos, devices) and files over MAX_EVIDENCE_BYTES are
    refused before any unbounded read. Deliberately uncached: a
    same-size overwrite with restored mtime must not attest stale
    content, so pre-check + emit each re-read the (bounded) file."""
    if not path:
        return None
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except (OSError, ValueError, TypeError):
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_EVIDENCE_BYTES:
            return None
        h = hashlib.sha256()

        def absorb_chunk(total: int) -> int | kernel.Land[str | None]:
            chunk = os.read(fd, 65536)
            if not chunk:
                return kernel.Land(h.hexdigest())
            total += len(chunk)
            if total > MAX_EVIDENCE_BYTES:
                return kernel.Land(None)
            h.update(chunk)
            return total

        return kernel.drive(absorb_chunk, 0)
    except (OSError, ValueError, TypeError):
        return None
    finally:
        os.close(fd)


def _file_digest_matches(path: Any, dig: Any) -> bool:
    if not path or not dig or not _digest64(dig):
        return False
    actual = _bounded_file_digest(path)
    if actual is None:
        return False
    return hmac.compare_digest(actual, str(dig).strip().removeprefix("sha256:").lower())


def _mint_evidence_attestation(entity_id: Any, path: Any, *, step_id: Any = None,
                              verifier_digest: Any = None, workbook_digest: Any = None,
                              attempt: Any = 0) -> dict[str, Any]:
    """Owner-side mint: signed evidence envelope binding entity/step to
    the file's sha256. Signing refuses without a configured signing key
    and without owner authority (SWARM_ATTESTATION_MINT_TOKEN)."""
    _require_mint_authority()
    attempt = _norm_attempt(attempt)
    from . import envelope

    if envelope.signing_config_error() is not None or not (envelope.real_key_configured() or envelope.insecure_dev_key()):
        raise SwarmError(ErrorCode.E_POLICY, "evidence attestation mint requires a configured signing key (owner capability)")

    if verifier_digest:
        if not _digest64(verifier_digest):
            raise SwarmError(ErrorCode.E_INPUT, "evidence verifier_digest must be 64 hex chars")
        dig = str(verifier_digest).strip().removeprefix("sha256:").lower()
        _actual = _bounded_file_digest(path) if path else None
        if _actual is None or _actual != dig:
            raise SwarmError(ErrorCode.E_INPUT, "evidence verifier_digest does not match the file at path; refusing to mint")
    else:
        dig_or_none = _bounded_file_digest(path)
        if dig_or_none is None:
            raise SwarmError(ErrorCode.E_INPUT,
                             f"evidence path {path!r} is not a regular file within {MAX_EVIDENCE_BYTES} bytes; refusing to mint")
        dig = dig_or_none
    _wb_derived, _step_derived = _entity_gate_binding(entity_id)
    _wb = str(workbook_digest) if workbook_digest is not None else _wb_derived
    _step = str(step_id) if step_id is not None else (_step_derived or str(entity_id))
    payload: dict[str, Any] = {"entity_id": str(entity_id), "step_id": _step,
                               "path": str(path), "verifier_digest": dig}
    if _wb:
        payload["workbook_digest"] = _wb
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
        raise SwarmError(ErrorCode.E_INPUT, "evidence attestation mint requires an explicit integer attempt >= 0 (no shared default)")
    payload["attempt"] = attempt
    payload["issued_at"] = time.time()
    env = envelope.build_envelope(source="swarm.evidence", target="swarm.workbook",
                                  msg_type="evidence.attested", payload=payload)
    envelope.sign_envelope(env, audit=False)
    return {"path": str(path), "verifier_digest": dig, "envelope": env}


def evidence_attested(evidence: Any, entity_id: Any = None, *,
                      workbook_digest: Any = None, step_id: Any = None, attempt: Any = None,
                      now: float | None = None, max_age_s: float | None = None) -> bool:
    """Requires ``entity_id``: a signed evidence envelope bound to that
    entity/step whose (bounded) file digest matches — an
    attacker-supplied {path, sha256(file)} reusing a known file, or
    evidence copied from another step, attests nothing. Without an
    entity binding nothing attests (fail closed): a bare caller-supplied
    digest over a self-written file proves no verifier attested it."""
    if not isinstance(evidence, dict) or not entity_id:
        return False
    if entity_id is not None:
        env = evidence.get("envelope") if isinstance(evidence.get("envelope"), dict) else None
        if env is None or env.get("source") != "swarm.evidence":
            return False
        payload = env.get("payload") if isinstance(env.get("payload"), dict) else {}
        _dwb, _dstep = _entity_gate_binding(entity_id)
        _exp_wb = str(workbook_digest) if workbook_digest is not None else _dwb
        _exp_step = str(step_id) if step_id is not None else _dstep
        _exact = str(payload.get("entity_id") or "") == str(entity_id)
        if not _exact:
            return False
        if _exp_wb is not None and str(payload.get("workbook_digest") or "") != _exp_wb:
            return False
        if _exp_step is not None and payload.get("step_id") is not None and str(payload.get("step_id")) != _exp_step:
            return False
        if _exp_step is not None and not _exact and str(payload.get("step_id") or "") != _exp_step:
            return False
        attempt = _norm_attempt(attempt)
        if (isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0
                or isinstance(payload.get("attempt"), bool) or not isinstance(payload.get("attempt"), int)
                or payload.get("attempt") != attempt):
            return False
        try:
            from . import envelope

            if not envelope.verify_envelope(env):
                return False
        except Exception:  # noqa: BLE001
            return False
        # Freshness only after signature verification, and never from
        # the unsigned outer ttl_s (see _gate_fresh).
        if not _gate_fresh(env, payload, now, max_age_s):
            return False
        if evidence.get("verifier_digest") and payload.get("verifier_digest") and str(evidence.get("verifier_digest")).removeprefix("sha256:").lower() != str(payload.get("verifier_digest")).removeprefix("sha256:").lower():
            return False
        return _file_digest_matches(evidence.get("path") or evidence.get("file") or payload.get("path"),
                                    payload.get("verifier_digest"))
    return False  # entity_id is required (checked above); no content-only path


def _mint_gate_attestation(gate: str, verdict: str, entity_id: Any = None, *,
                          workbook_digest: Any = None, step_id: Any = None,
                          from_state: Any = None, attempt: Any = 0,
                          issued_at: Any = None) -> dict[str, Any]:
    """Owner-side mint: a signed gate-verdict envelope (swarm.envelope)
    bound to ``entity_id``, workbook digest, step, from-state and attempt.
    Signing refuses without a configured signing key and without owner
    authority (SWARM_ATTESTATION_MINT_TOKEN)."""
    _require_mint_authority()
    attempt = _norm_attempt(attempt)
    if gate not in _KNOWN_GATES or verdict not in ("waive", "pass"):
        raise SwarmError(ErrorCode.E_INPUT, f"gate attestation names unknown gate/verdict {gate!r}/{verdict!r}")
    from . import envelope

    if envelope.signing_config_error() is not None or not (envelope.real_key_configured() or envelope.insecure_dev_key()):
        raise SwarmError(ErrorCode.E_POLICY, "gate attestation mint requires a configured signing key (owner capability)")

    payload: dict[str, Any] = {"gate": gate, "verdict": verdict}
    _dwb, _dstep = _entity_gate_binding(entity_id)
    _wb = str(workbook_digest) if workbook_digest is not None else _dwb
    _step = str(step_id) if step_id is not None else (_dstep or (str(entity_id) if entity_id is not None else None))
    if entity_id is not None:
        payload["task_id"] = str(entity_id)
        payload["entity_id"] = str(entity_id)
    if _wb:
        payload["workbook_digest"] = _wb
    if _step is not None:
        payload["step_id"] = _step
    if from_state is not None:
        payload["from_state"] = str(from_state)
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
        raise SwarmError(ErrorCode.E_INPUT, "gate attestation mint requires an explicit integer attempt >= 0 (no shared default)")
    payload["attempt"] = attempt
    payload["issued_at"] = issued_at if issued_at is not None else time.time()
    env = envelope.build_envelope(source="swarm.gate", target="swarm.workbook",
                                  msg_type="gate.verdict", payload=payload)
    envelope.sign_envelope(env, audit=False)
    return {"gate": gate, "verdict": verdict, "envelope": env}


def _entity_gate_binding(entity_id: Any) -> tuple[str | None, str | None]:
    """(workbook_digest, step_id) derived from a step_key '<digest>:<step>'."""
    if isinstance(entity_id, str) and ":" in entity_id:
        dig, _, step = entity_id.rpartition(":")
        return (dig or None, step or None)
    return (None, None)


def _gate_fresh(env: dict[str, Any], payload: dict[str, Any], now: float | None,
                max_age_s: float | None) -> bool:
    if isinstance(now, bool) or isinstance(max_age_s, bool):
        return False
    if not (isinstance(payload.get("issued_at"), (int, float)) and not isinstance(payload.get("issued_at"), bool)):
        return False
    try:
        now_f = time.time() if now is None else float(now)
        issued = float(payload["issued_at"])
        # Never trust the outer (unsigned) envelope ttl_s: only a
        # caller-supplied max_age_s or the code constant bounds age.
        limit = float(max_age_s) if max_age_s is not None else 300.0
    except (TypeError, ValueError, OverflowError):
        return False
    age = now_f - issued
    return 0.0 <= age <= limit


def gate_attested(gate_ref: Any, entity_id: Any = None, *,
                  workbook_digest: Any = None, step_id: Any = None,
                  from_state: Any = None, attempt: Any = None,
                  now: float | None = None, max_age_s: float | None = None) -> bool:
    """Signed gate-verdict envelope for a *waive* (a quality/verdict
    ``pass`` never waives a failure), fresh within its ttl, bound to
    entity_id and — when the attestation carries them / caller supplies
    them — workbook_digest, step_id, from_state and attempt, all checked
    in the signed payload (not merely the deterministic step_key)."""
    if not isinstance(gate_ref, dict):
        return False
    env = gate_ref.get("envelope") if isinstance(gate_ref.get("envelope"), dict) else (
        gate_ref if isinstance(gate_ref.get("payload"), dict) else None)
    if env is None or env.get("source") != "swarm.gate":
        return False
    payload = env.get("payload")
    if not isinstance(payload, dict):
        return False
    gate = gate_ref.get("gate") or payload.get("gate")
    verdict = gate_ref.get("verdict") or payload.get("verdict")
    if not isinstance(gate, str) or gate not in _KNOWN_GATES or verdict != "waive":
        return False
    if gate_ref.get("gate") and gate_ref.get("gate") != payload.get("gate"):
        return False
    if gate_ref.get("verdict") and gate_ref.get("verdict") != payload.get("verdict"):
        return False
    if not entity_id:
        return False
    _dwb, _dstep = _entity_gate_binding(entity_id)
    _exp_wb = str(workbook_digest) if workbook_digest is not None else _dwb
    _exp_step = str(step_id) if step_id is not None else _dstep
    if _exp_wb is None and payload.get("workbook_digest") is not None:
        return False
    if _exp_step is None and payload.get("step_id") is not None and str(payload.get("step_id")) != str(entity_id):
        return False
    _exact = str(payload.get("entity_id") or payload.get("task_id") or "") == str(entity_id)
    if not _exact:
        return False
    if _exp_wb is not None and str(payload.get("workbook_digest") or "") != _exp_wb:
        return False
    if _exp_step is not None and str(payload.get("step_id") or "") != _exp_step:
        return False
    if payload.get("from_state") is None or (from_state is not None and str(payload.get("from_state")) != str(from_state)):
        return False
    attempt = _norm_attempt(attempt)
    if (isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0
            or isinstance(payload.get("attempt"), bool) or not isinstance(payload.get("attempt"), int)
            or payload.get("attempt") != attempt):
        return False
    try:
        from . import envelope

        if not envelope.verify_envelope(env):
            return False
    except Exception:  # noqa: BLE001 - a broken verifier attests nothing
        return False
    # Freshness only after signature verification (never from ttl_s).
    return _gate_fresh(env, payload, now, max_age_s)


def _wait_attested(ev: dict[str, Any], required: str) -> bool:
    proof = ev.get("evidence")
    _entity_raw = ev.get("entity")
    entity: dict[str, Any] = _entity_raw if isinstance(_entity_raw, dict) else {}
    if not isinstance(proof, dict) or proof.get("wait_kind") != required:
        return False
    # Episode-bound, fresh proofs only: a harvested deterministic digest
    # (legacy shape, no issued_at/nonce/episode) attests nothing, and a
    # proof from an earlier waiting episode cannot replay.
    issued = proof.get("issued_at")
    nonce = proof.get("nonce")
    episode = proof.get("episode")
    if (isinstance(issued, bool) or not isinstance(issued, (int, float))
            or not isinstance(nonce, str) or not nonce or episode is None):
        return False
    try:
        age = time.time() - float(issued)
    except (TypeError, ValueError, OverflowError):
        return False
    if not (0.0 <= age <= _WAIT_PROOF_MAX_AGE_S):
        return False
    att = proof.get("attempt", 0)
    if isinstance(att, bool) or not isinstance(att, int) or att < 0:
        return False
    # An event carrying an attempt must match the proof's attempt.
    ev_att = ev.get("attempt")
    if ev_att is not None and ev_att != att:
        return False
    # Bind to the current episode carried in the event (when present):
    # a proof minted for an earlier waiting episode must not replay.
    ev_ep = ev.get("episode")
    if ev_ep is not None and ev_ep != episode:
        return False
    try:
        expected = _wait_kind_digest(entity.get("id"), ev.get("event"), required,
                                     issued_at=issued, nonce=nonce, episode=episode, attempt=att)
    except Exception:  # noqa: BLE001 - unserializable attacker fields attest nothing
        return False
    digest = proof.get("digest")
    if not (bool(expected) and isinstance(digest, str)):
        return False
    try:
        return hmac.compare_digest(digest.encode("utf-8"), expected.encode("ascii"))
    except (UnicodeEncodeError, ValueError):
        return False


def validate_event(ev: Any, registry: dict[str, Any] | None = None) -> None:
    """Fail closed (SwarmError E_CONTRACT) when ``ev`` is not a legal
    F1 transition event under the registry: required fields, known
    table, pinned version/digest, known states, and — for non-entry
    events — a transition the table actually lists."""
    if not isinstance(ev, dict):
        raise SwarmError(ErrorCode.E_CONTRACT, f"loop event must be a mapping, got {type(ev).__name__}")

    required = ("contract", "contract_version", "kind", "table", "table_version", "table_digest", "entity", "to")
    missing = next((key for key in required if key not in ev), None)
    if missing is not None:
        raise SwarmError(ErrorCode.E_CONTRACT, f"loop event missing field {missing!r}")
    if ev.get("phase_id") is not None and not isinstance(ev.get("phase_id"), str):
        raise SwarmError(ErrorCode.E_CONTRACT, f"loop event phase_id must be a string or null, got {ev.get('phase_id')!r}")
    if ev["contract"] != CONTRACT_NAME or ev["kind"] != "transition":
        raise SwarmError(ErrorCode.E_CONTRACT, f"not a {CONTRACT_NAME} transition event: {ev.get('contract')!r}/{ev.get('kind')!r}")
    entry = table_entry(str(ev["table"]), registry)
    fresh_entry = extract_tables().get(str(ev["table"]))
    if fresh_entry is None:
        raise SwarmError(ErrorCode.E_CONTRACT, f"unknown table {ev['table']}", table=str(ev["table"]))
    if registry is not None and registry.get("guards") is not None and registry.get("guards") != GUARD_CATALOGUE:
        raise SwarmError(ErrorCode.E_CONTRACT, "registry guards drifted from GUARD_CATALOGUE", table=str(ev["table"]))
    if entry != fresh_entry:
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"registry table {ev['table']} drifted from code; refusing to validate",
                         table=str(ev["table"]))
    if ev["table_version"] != entry["version"] or ev["table_digest"] != entry["digest"]:
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"loop event pins table {ev['table']} (version={ev['table_version']}, digest={ev['table_digest']}) "
            f"but the registry names (version={entry['version']}, digest={entry['digest']})",
            table=str(ev["table"]),
        )
    states = set(entry["states"])
    frm, to = ev.get("from"), ev.get("to")
    if not isinstance(to, str) or to not in states:
        raise SwarmError(ErrorCode.E_CONTRACT, f"loop event names unknown 'to' state {to!r} for {ev['table']}", table=str(ev["table"]))
    if frm is None:
        # Entry event: creation is not a transition, but creation directly
        # into a guarded workbook state must still satisfy that state's
        # guard on the real emit path (F-76/F-78).
        if str(ev["table"]) == "swarm.workbook" and to in (entry.get("pass_states") or []):
            _ent_raw = ev.get("entity")
            _ent: dict[str, Any] = _ent_raw if isinstance(_ent_raw, dict) else {}
            _ewb, _estep = _entity_gate_binding(_ent.get("id"))
            if not evidence_attested(ev.get("evidence"), entity_id=_ent.get("id"), workbook_digest=_ewb, step_id=_estep, attempt=ev.get("attempt")):
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"loop entry into {to!r} in {ev['table']} requires "
                    f"entity-bound signed evidence (guard 'workbook.evidence-required')",
                    table=str(ev["table"]), guard="workbook.evidence-required",
                )
        if str(ev["table"]) == "swarm.workbook" and to == "waived-by-gate":
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                "loop entry directly into 'waived-by-gate' in swarm.workbook is illegal: "
                "a gate waives an existing step (guard 'workbook.waived-requires-gate-ref'), it does not create one waived",
                table=str(ev["table"]), guard="workbook.waived-requires-gate-ref",
            )
        return  # entry event: creation, not a transition
    if not isinstance(frm, str) or frm not in states:
        raise SwarmError(ErrorCode.E_CONTRACT, f"loop event names unknown 'from' state {frm!r} for {ev['table']}", table=str(ev["table"]))
    kind = entry["kind"]
    transitions = entry["transitions"]
    if kind == "state-successors":
        legal = to in (transitions.get(frm) or [])
    elif kind == "state-pairs":
        legal = [frm, to] in transitions
    elif kind == "event-transitions":
        legal = any(r["from"] == frm and r["to"] == to
                    and (ev.get("event") is None or r["event"] == ev.get("event"))
                    for r in transitions)
    else:  # pragma: no cover - registry kinds are closed above
        legal = False
    if not legal:
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"illegal loop transition for {ev['table']}: from={frm!r} to={to!r} event={ev.get('event')!r}",
            table=str(ev["table"]),
        )
    # Real-path edge-guard enforcement (not simulation-only): consult the
    # table's EDGE_GUARDS via its normalised edges with exact
    # (from, to, event) matching — an omitted/spoofed event can neither
    # dodge a guarded edge nor borrow another edge's guard. Eventless
    # tables normalise the event to None, so a spoofed event there
    # cannot bypass the guard either.
    if kind == "event-transitions" and ev.get("event") is None:
        _matching = {r["event"] for r in transitions if r["from"] == frm and r["to"] == to}
        effective_event = _matching.pop() if len(_matching) == 1 else None
    else:
        effective_event = ev.get("event") if kind == "event-transitions" else None
    edge_guard = next(
        (r["guard"] for r in _normalised_edges(entry)
         if r["from"] == frm and r["to"] == to and r["event"] == effective_event),
        None,
    )
    if edge_guard == "workbook.evidence-required":
        # Direct content check, not evaluate_guard(state=to): the guard's
        # state shortcut must never pass a guarded edge (e.g. ->evidence-
        # attached) whose target is outside the spec's states list.
        _ent_raw = ev.get("entity")
        _ent = _ent_raw if isinstance(_ent_raw, dict) else {}
        _ewb, _estep = _entity_gate_binding(_ent.get("id"))
        if not evidence_attested(ev.get("evidence"), entity_id=_ent.get("id"), workbook_digest=_ewb, step_id=_estep, attempt=ev.get("attempt")):
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"loop transition {frm!r} -> {to!r} in {ev['table']} requires "
                f"entity-bound signed evidence (guard {edge_guard!r})",
                table=str(ev["table"]), guard=edge_guard,
            )
    elif edge_guard == "lifecycle.wait-kind":
        from .lifecycle import _WAIT_KIND_REQUIRED

        required_wait_kind = _WAIT_KIND_REQUIRED.get(effective_event) if effective_event is not None else None
        _attested_ev = {**ev, "event": effective_event} if ev.get("event") is None and effective_event is not None else ev
        if (required_wait_kind is None or ev.get("wait_kind") != required_wait_kind
                or not _wait_attested(_attested_ev, required_wait_kind)):
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"loop transition {frm!r} -> {to!r} (event={ev.get('event')!r}) in {ev['table']} "
                f"requires wait_kind={required_wait_kind!r}, got {ev.get('wait_kind')!r} "
                f"(guard {edge_guard!r})",
                table=str(ev["table"]), guard=edge_guard,
            )
    if edge_guard == "workbook.waived-requires-gate-ref":
        gate_ref = ev.get("gate_ref")
        _entity_raw = ev.get("entity")
        entity: dict[str, Any] = _entity_raw if isinstance(_entity_raw, dict) else {}
        _wb_digest, _step_id = _entity_gate_binding(entity.get("id"))
        if not gate_attested(gate_ref, entity_id=entity.get("id"),
                             workbook_digest=_wb_digest, step_id=_step_id,
                             from_state=frm, attempt=ev.get("attempt")):
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"loop transition {frm!r} -> {to!r} in {ev['table']} requires a signed gate-verdict "
                f"attestation for a known gate (review/quality/security/release) bound to this entity, "
                f"got {gate_ref!r} (guard {edge_guard!r})",
                table=str(ev["table"]), guard=edge_guard,
            )


def emit_transition(*, table: str, entity_kind: str, entity_id: str,
                    frm: str | None, to: str, event: str | None = None,
                    graph_id: str | None = None, correlation_id: str | None = None,
                    guards: tuple[str, ...] | list[str] = (),
                    phase_id: str | None = None,
                    gate_ref: str | None = None,
                    evidence: Any = None,
                    wait_kind: str | None = None,
                    attempt: Any = None, episode: Any = None,
                    root: str | Path | None = None, state_dir: str | Path | None = None) -> dict[str, Any] | None:
    """Build, validate and emit one F1 transition event. Sink/registry
    build failures are fail-open (counted, ``None`` returned), but a
    contract/guard validation failure is fail-closed: the specific
    ``SwarmError`` from :func:`validate_event` surfaces to the caller
    (and is counted) instead of being silently dropped — a guarded
    transition without its gate ref / evidence / wait_kind must not
    pass indistinguishable from a sink outage.

    `root` / `state_dir` steer the default runlog sink to the ledger
    of the store that made the transition (a store knows its own
    state directory; cwd-relative resolution would land the record in
    whatever directory the caller happens to run from). A replacement
    sink owns its destination and ignores them."""
    global _dropped
    ledger_key = _ledger_key(root, state_dir)
    default_sink = _sink is None or _sink is _default_sink
    if default_sink:
        # The counter lives beside the run log, so its directory must exist before the first allocation.
        try:
            if state_dir is not None:
                Path(state_dir).mkdir(parents=True, exist_ok=True)
            else:
                from .paths import swarm_dir

                swarm_dir(root, create=True)
        except OSError:
            pass  # the sink below fails and counts the drop
    record: dict[str, Any] | None = None
    # Held from allocation to append: a later seq written first would make a cursor reader drop the earlier one.
    with _ledger_lock(ledger_key):
        try:
            ev = build_transition_event(table=table, entity_kind=entity_kind, entity_id=entity_id,
                                        frm=frm, to=to, event=event, graph_id=graph_id,
                                        correlation_id=correlation_id, guards=guards, phase_id=phase_id,
                                        ledger_key=ledger_key, gate_ref=gate_ref,
                                        evidence=evidence, wait_kind=wait_kind, attempt=attempt, episode=episode)
        except Exception as exc:  # noqa: BLE001
            _dropped += 1
            if guards or table in ("swarm.lifecycle", "swarm.workbook"):
                # Fail-closed for guarded transitions: a build failure must
                # not be silently dropped while the caller proceeds as if
                # the transition were audited (see Telemetry._apply).
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"loop transition event build failed for {table}: {exc}", table=table) from exc
            return None  # unguarded: fail-open (legacy contract), counted above.
        try:
            validate_event(ev)
        except SwarmError:
            _dropped += 1
            raise  # fail-closed: the specific contract/guard error surfaces
        except Exception as exc:  # noqa: BLE001 - validation faults fail closed, never silently dropped
            _dropped += 1
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"loop transition validation failed unexpectedly: {exc}", table=table) from exc
        if not apply_transition_event(ev, ledger_key=ledger_key):
            return ev  # replayed record: already effective, sink not re-fired
        try:
            if default_sink:
                record = _default_sink(ev, root=root, state_dir=state_dir, tee=False)
            else:
                assert _sink is not None
                _sink(ev)
        except Exception:  # noqa: BLE001 - fail-open by contract
            _dropped += 1
    if record is not None:  # outside the lock: the tee is a network call
        try:
            from .substrate_tee import tee

            tee(record, root)
        except Exception:  # noqa: BLE001 - the local log is the source of truth
            pass
    return ev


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
        if evidence_attested(context.get("evidence"),
                             entity_id=context.get("entity_id") or context.get("step_key"),
                             attempt=context.get("attempt")):
            return {"guard": name, "verdict": "pass", "reason": "evidence attested (digest/existing file)"}
        return {"guard": name, "verdict": "fail",
                "reason": f"state {state} requires digest-attested or existing-file evidence"}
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
    # (mirroring load_registry/validate_registry) but never trusted for
    # guard resolution — and the divergence is loud, not silent: a
    # supplied registry whose ``guards`` section differs from the
    # catalogue (or that is not a mapping) fails closed here instead
    # of being silently discarded. A legitimately regenerated registry
    # must therefore match the catalogue; new guards land in code first.
    if registry is not None:
        if not isinstance(registry, dict):
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"guard registry must be a mapping, got {type(registry).__name__}",
                             guard=name)
        supplied = registry.get("guards")
        if supplied is not None and supplied != GUARD_CATALOGUE:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             "registry guards drifted from the hardcoded GUARD_CATALOGUE; "
                             "refusing to evaluate against a divergent registry; "
                             "regenerate with scripts/_gen_loop_contract_registry.py",
                             guard=name)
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
    ``(to, event)``, skipping edges already taken): successors are
    attempted in sorted order and the first whose guard passes is
    taken; a guard-blocked successor is skipped for the rest of this
    step (including a second event to the same destination) so the
    walk can still explore terminal reachability. Only when every
    candidate from the current state is blocked does the walk stop,
    reporting the first blocked successor in ``blocked_at``. A
    ``fail`` or ``not-evaluable`` verdict never passes fail-closed
    (the owning code path still enforces not-evaluable guards for
    real). Illegal steps, unknown start/table/guard raise SwarmError.

    Returns ``{"table", "start", "path", "status", "final", "blocked_at",
    "guards", "skipped"}``; ``blocked_at`` is ``{"state", "to", "guard",
    "verdict", "reason"}`` or ``None``, and ``skipped`` records every
    guard-blocked edge the greedy walk passed over (so a greedy
    ``terminal`` arrived via an alternate edge is not proof the
    intended edge passed). Status is ``completed`` (steps done),
    ``blocked``, ``terminal`` (greedy reached a terminal state),
    ``incomplete`` (greedy stuck: no untaken edge), or ``truncated``
    (``max_steps`` exhausted at a non-terminal state)."""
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
    # _normalised_edges sorts by (from, to, event), so each group keeps successor order.
    edges: dict[str, list[dict[str, Any]]] = {
        frm: list(rows) for frm, rows in itertools.groupby(_normalised_edges(entry), key=lambda r: r["from"])
    }
    path, guard_log = [start], []
    skipped_log: list[Any] = []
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
                "final": path[-1], "blocked_at": blocked_at, "guards": guard_log,
                "skipped": skipped_log}

    if steps is not None:

        def follow(step: Any) -> dict[str, Any] | None:
            current = path[-1]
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
            return None if blocked is None else result("blocked", blocked)

        stopped = kernel.first(follow, steps)
        return result("completed") if stopped is None else stopped

    terminal = set(entry.get("terminal") or [])

    def walk(current: str) -> str | kernel.Land[dict[str, Any]]:
        if current in terminal:
            return kernel.Land(result("terminal"))
        if len(path) - 1 >= max_steps:
            return kernel.Land(result("truncated"))
        # Revisits/self-transitions are legitimate: forbid re-taking an
        # *edge* already in this walk, not a state already in the path.
        # Try candidates in sorted (to, event) order — including a
        # second event to the same destination — and take the first
        # whose guard passes. ``take`` only mutates path/guard_log on
        # success, so blocked attempts are side-effect free here.
        candidates = [e for e in edges.get(current, [])
                      if (e["from"], e["to"], e["event"]) not in used_edges]
        if not candidates:
            return kernel.Land(result("incomplete"))
        first_blocked = len(skipped_log)

        def try_edge(cand: dict[str, Any]) -> str | None:
            blocked = take(cand)
            if blocked is None:
                return path[-1]
            skipped_log.append(blocked)
            return None

        reached = kernel.first(try_edge, candidates)
        if reached is None:
            return kernel.Land(result("blocked", skipped_log[first_blocked]))
        return reached

    return kernel.drive(walk, start)
