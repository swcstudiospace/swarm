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
import datetime as _dt
import json
import logging
from collections import deque
from pathlib import Path
from typing import Any, Callable, cast

from .errors import ErrorCode, SwarmError

__all__ = [
    "CONTRACT_NAME", "CONTRACT_VERSION", "REGISTRY_PATH", "TABLE_IDS",
    "TABLE_VERSIONS", "GUARD_CATALOGUE", "GUARD_PREDICATES", "EDGE_GUARDS",
    "extract_tables", "build_registry", "load_registry", "table_entry",
    "REGISTRY_TRANSPORT_ENV", "RegistryTransport", "FileTransport",
    "DeferredTransport", "RegistryTransportDeferredError",
    "resolve_replay_table", "resolve_replay_for_record",
    "build_transition_event", "validate_event", "emit_transition", "evaluate_guard",
    "resolve_guard", "evaluate_edge_guard", "simulate_walk",
    "set_sink", "recent_events", "dropped_events",
    "evidence_attested", "gate_attested",
]

CONTRACT_NAME = "loop-contract"
CONTRACT_VERSION = "1"

REGISTRY_PATH = Path(__file__).with_name("loop_contract_registry.json")

#: The five Swarm tables registered against the contract.
TABLE_IDS = ("swarm.taskstore", "swarm.lifecycle", "swarm.workflow", "swarm.workbook", "swarm.workpool")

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
    try:
        guards: dict[tuple[Any, Any, Any], Any] = {}
        for eg in entry.get("edge_guards") or []:
            if not isinstance(eg, dict):
                continue
            key = (eg.get("from"), eg.get("to"), eg.get("event"))
            if key in guards:
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"duplicate edge guard for edge {key!r}: ambiguous guard definition")
            guards[key] = eg.get("guard")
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
    records: list[Any] = []
    try:
        for eg in entry.get("edge_guards") or []:
            if isinstance(eg, dict):
                rec: dict[str, Any] = copy.deepcopy(eg)
                if rec.get("event") is None:
                    rec.pop("event", None)
                records.append(rec)
            else:
                records.append(eg)
        return sorted(records, key=lambda r: _canon(r))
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
    """Normalise the five Swarm FSM tables into canonical registry form.

    Lazy imports: the table modules must never import this module at
    module level (emission helpers are called from inside them).
    """
    from . import workbook
    from .lifecycle import TERMINAL_STATES, TRANSITIONS as LC_TRANSITIONS
    from .scheduler_ports import LEGAL_TRANSITIONS as WF_TRANSITIONS, WorkflowStage
    from .taskstore import LEGAL_TRANSITIONS as TS_TRANSITIONS
    from .workpool import TERMINAL_STATES as WP_TERMINAL, TRANSITIONS as WP_TRANSITIONS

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
    }
    for table_id, records in EDGE_GUARDS.items():
        if not records:
            continue
        legal = {(r["from"], r["to"], r["event"]) for r in _normalised_edges(tables[table_id])}
        attached = []
        seen_keys: set[tuple[Any, Any, Any]] = set()
        for rec in records:
            key = (rec.get("from"), rec.get("to"), rec.get("event"))
            if key in seen_keys:
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"duplicate edge guard for edge {key!r} in {table_id}",
                                 guard=str(rec.get("guard")), table=table_id)
            seen_keys.add(key)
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


#: Env var selecting the registry transport (``file`` default, ``deferred``).
REGISTRY_TRANSPORT_ENV = "SWARM_LOOP_CONTRACT_TRANSPORT"

#: Legacy env var name, still honored when the current name is unset.
_LEGACY_REGISTRY_TRANSPORT_ENV = "SWARM_LOOP_REGISTRY_TRANSPORT"


class RegistryTransportDeferredError(SwarmError):
    """The hosted registry transport is deferred (D1/D10); no live call was made."""

    def __init__(self, message: str | None = None) -> None:
        super().__init__(ErrorCode.E_DEP, message or (
            "loop-contract registry transport deferred (D1/D10): the hosted "
            "Substrate registry is not available yet; use the file transport "
            "fallback (set SWARM_LOOP_CONTRACT_TRANSPORT=file)"))


class RegistryTransport:
    """Registry transport seam (D1): fetch a registry document by (name, version)."""

    def fetch(self, name: str, version: str) -> dict[str, Any]:
        raise RegistryTransportDeferredError(
            "loop-contract registry transport deferred (D1/D10): base transport "
            "fetches nothing; use the file transport fallback")


class FileTransport(RegistryTransport):
    """In-repo file registry transport (the default)."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else REGISTRY_PATH

    def fetch(self, name: str, version: str) -> dict[str, Any]:
        if (name, version) != (CONTRACT_NAME, CONTRACT_VERSION):
            raise SwarmError(ErrorCode.E_INPUT,
                             f"unknown loop-contract registry {(name, version)!r}; "
                             f"known: {(CONTRACT_NAME, CONTRACT_VERSION)!r}")
        return _load_file_registry(self.path)


class DeferredTransport(RegistryTransport):
    """Hosted-registry transport, deferred until the Substrate program lands it (D1/D10)."""

    def fetch(self, name: str, version: str) -> dict[str, Any]:
        raise RegistryTransportDeferredError()


def _load_file_registry(path: str | Path | None = None) -> dict[str, Any]:
    registry_path = Path(path) if path is not None else REGISTRY_PATH
    try:
        doc = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SwarmError(ErrorCode.E_INPUT, f"cannot load loop contract registry {registry_path}: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("contract") != CONTRACT_NAME:
        raise SwarmError(ErrorCode.E_INPUT, f"loop contract registry {registry_path} is not a {CONTRACT_NAME} document")
    return doc


def load_registry(name: str | None = None, version: str | None = None,
                  transport: RegistryTransport | None = None) -> dict[str, Any]:
    """Load the registry document. Raises SwarmError(E_INPUT) when it is
    missing or malformed — the registry is load-bearing for fsm_map, so
    absence fails loudly here, never silently.

    Compatibility shim: ``name``/``version`` pin the requested registry
    (only the current pair is known) and ``transport`` selects the fetch
    seam explicitly; without one, ``REGISTRY_TRANSPORT_ENV`` selects
    ``file`` (default) or ``deferred`` (E-DEP). An explicitly supplied
    transport's document is digest- and drift-checked before use."""
    name = CONTRACT_NAME if name is None else name
    version = CONTRACT_VERSION if version is None else version
    if (name, version) != (CONTRACT_NAME, CONTRACT_VERSION):
        raise SwarmError(ErrorCode.E_INPUT,
                         f"unknown loop-contract registry {(name, version)!r}; "
                         f"known: {(CONTRACT_NAME, CONTRACT_VERSION)!r}")
    explicit = transport is not None
    if transport is None:
        env = (os.environ.get(REGISTRY_TRANSPORT_ENV)
               or os.environ.get(_LEGACY_REGISTRY_TRANSPORT_ENV) or "").strip().lower()
        if env in ("", "file"):
            transport = FileTransport()
        elif env == "deferred":
            transport = DeferredTransport()
        else:
            raise SwarmError(ErrorCode.E_INPUT,
                             f"unknown loop-contract registry transport {env!r} "
                             f"(via {REGISTRY_TRANSPORT_ENV}); known: 'file', 'deferred'")
    doc = transport.fetch(name, version)
    if not isinstance(doc, dict) or doc.get("contract") != name:
        raise SwarmError(ErrorCode.E_INPUT,
                         f"loop-contract registry fetched via {type(transport).__name__} "
                         f"is not a {name} document")
    if doc.get("contract_version") != version:
        raise SwarmError(ErrorCode.E_INPUT,
                         f"loop-contract registry fetched via {type(transport).__name__} "
                         f"has contract_version {doc.get('contract_version')!r}, expected {version!r}")
    if explicit:
        expected_digest = _digest({k: v for k, v in doc.items() if k != "digest"})
        if doc.get("digest") != expected_digest:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"loop-contract registry digest mismatch: fetched digest "
                             f"{doc.get('digest')!r} != computed {expected_digest!r}", table=None)
        validate_registry(doc)
    return doc


def resolve_replay_table(table_id: str | None = None, version: str | None = None,
                         registry: dict[str, Any] | None = None, *,
                         table: str | None = None,
                         table_version: str | None = None) -> dict[str, Any]:
    # Compatibility shims for the former ``table=``/``table_version=`` names.
    if table_id is None:
        table_id = table
    if table_id is None:
        raise TypeError("resolve_replay_table requires a table id")
    if version is None:
        version = table_version
    """Resolve the table entry to replay a historical event under.

    A stamped ``version`` must match the registry's current version for
    the table (unknown versions fail loud with E-CONTRACT); legacy
    unstamped rows (``version=None``) resolve to the current version
    with the inference logged, never silent."""
    entry = table_entry(table_id, registry)
    if version is None:
        logging.getLogger(__name__).warning(
            "inferring current table_version %r for unstamped %s replay record",
            entry["version"], table_id)
        return {"table": table_id, "version": entry["version"], "entry": entry, "inferred": True}
    if version != entry["version"]:
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"unknown table_version {version!r} for {table_id}; "
                         f"registry names {entry['version']!r}",
                         table=table_id)
    return {"table": table_id, "version": entry["version"], "entry": entry, "inferred": False}


def resolve_replay_for_record(table_id: str | None = None, record: dict[str, Any] | None = None,
                              registry: dict[str, Any] | None = None, *,
                              table: str | None = None) -> dict[str, Any]:
    """Resolve replay for one stored record carrying an optional stamp."""
    if table_id is None:
        table_id = table
    if table_id is None:
        raise TypeError("resolve_replay_for_record requires a table id")
    if not isinstance(record, dict):
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"replay record must be a mapping, got {type(record).__name__}",
                         table=table_id)
    state = None
    for _state_key in ("to_state", "state", "to"):
        if _state_key in record:
            state = record[_state_key]
            break
    if _state_key in record and not state:
        # Present-but-falsy state (absent keys alone fall through): fail
        # loud rather than replaying under a substitute later key (F-37).
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"replay record carries a present-but-empty {_state_key!r} state; "
                         "refusing to replay under a substitute state",
                         table=table_id)
    resolved = resolve_replay_table(table_id, record.get("table_version"), registry)
    return {**resolved, "state": state}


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
    tables = reg.get("tables") if isinstance(reg.get("tables"), dict) else {}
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
                         f"registry contract/contract_version "
                         f"{(reg.get('contract'), reg.get('contract_version'))!r} != "
                         f"{(CONTRACT_NAME, CONTRACT_VERSION)!r}")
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
    for table_id, on_disk in tables.items():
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
            for eg in on_disk.get("edge_guards") or []:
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
        if isinstance(on_disk, dict):
            # Completeness, fail-loud here: a subset (removal) must not pass
            # merely because every remaining record is individually legal.
            if _edge_guard_records(on_disk) != _edge_guard_records(fresh[table_id]):
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 f"edge_guards in registry table {table_id} drifted from code: "
                                 f"{on_disk.get('edge_guards')!r} != {fresh[table_id].get('edge_guards')!r}; "
                                 "regenerate with scripts/_gen_loop_contract_registry.py",
                                 table=table_id)
    for table_id, entry in fresh.items():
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
    mapping = reg.get("mapping") or {}
    if not isinstance(mapping, dict):
        raise SwarmError(ErrorCode.E_CONTRACT, "registry mapping must be a mapping", table="mapping")
    rows = mapping.get("rows") or {}
    if not isinstance(rows, dict):
        raise SwarmError(ErrorCode.E_CONTRACT, "registry mapping rows must be a mapping", table="mapping")
    task_states = set(fresh["swarm.taskstore"]["states"])
    run_states = set(fresh["swarm.lifecycle"]["states"])
    stage_states = set(fresh["swarm.workflow"]["states"])
    for task, row in rows.items():
        if not isinstance(row, dict):
            raise SwarmError(ErrorCode.E_CONTRACT, f"mapping row {task} is not a mapping", table="mapping")
        if task not in task_states:
            raise SwarmError(ErrorCode.E_CONTRACT, f"mapping row names unknown task state {task!r}", table="mapping")
        if not isinstance(row.get("run"), str) or row.get("run") not in run_states:
            raise SwarmError(ErrorCode.E_CONTRACT, f"mapping row {task} names unknown run state {row.get('run')!r}", table="mapping")
        if not isinstance(row.get("stage"), str) or row.get("stage") not in stage_states:
            raise SwarmError(ErrorCode.E_CONTRACT, f"mapping row {task} names unknown stage {row.get('stage')!r}", table="mapping")
    _impossible = mapping.get("impossible") or []
    if not isinstance(_impossible, (list, tuple)):
        raise SwarmError(ErrorCode.E_CONTRACT, "registry mapping impossible must be a list", table="mapping")
    for combo in _impossible:
        if (not isinstance(combo, (list, tuple)) or len(combo) != 4
                or not all(isinstance(c, str) for c in combo)
                or combo[0] not in task_states or combo[1] not in run_states or combo[2] not in stage_states):
            raise SwarmError(ErrorCode.E_CONTRACT, f"impossible combo {combo!r} names an unknown state", table="mapping")


# ---------------------------------------------------------------------------
# F1 transition-event envelope
# ---------------------------------------------------------------------------

_SEQ_LOCK = threading.Lock()
_SEQ_BY_LEDGER: dict[str, "itertools.count[int]"] = {}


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
            _pin = (os.environ.get("SWARM_WAIT_KIND_KEY_FINGERPRINT") or "").strip().lower()
            if not _pin or not hmac.compare_digest(hashlib.sha256(key).hexdigest(), _pin):
                raise SwarmError(ErrorCode.E_CONTRACT,
                                 "SWARM_WAIT_KIND_KEY requires a matching "
                                 "SWARM_WAIT_KIND_KEY_FINGERPRINT (sha256 of key) pin; "
                                 "refusing to trust an unpinned env-supplied wait-kind key (F-62)")
            _WAIT_KIND_KEY = key
            return key
        try:
            from .paths import swarm_dir

            key_file = Path(os.environ["SWARM_WAIT_KIND_KEY_FILE"]) if os.environ.get("SWARM_WAIT_KIND_KEY_FILE") else swarm_dir() / "wait-kind.key"
            key_file.parent.mkdir(parents=True, exist_ok=True)
            for _ in range(50):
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
                                             "pre-existing wait-kind key file does not match the supplied "
                                             "SWARM_WAIT_KIND_KEY_FINGERPRINT (sha256 of key) pin; "
                                             "refusing to trust a mismatched same-uid key file")
                        _WAIT_KIND_KEY = key
                        return key
                    time.sleep(0.02)
                    continue
                try:
                    key = secrets.token_bytes(32)
                    view = memoryview(key.hex().encode("ascii"))
                    while view:
                        view = view[os.write(fd, view):]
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
                _WAIT_KIND_KEY = key
                return key
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"wait-kind key file {key_file} stayed empty/invalid; refusing ephemeral per-process wait-kind key fallback")
        except SwarmError:
            raise
        except Exception as exc:  # noqa: BLE001 - fail loud: divergent ephemeral keys break cross-process proofs
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"cannot load wait-kind key: {exc}") from exc


_WAIT_PROOF_MAX_AGE_S = 300.0
_CONSUMED_WAIT_NONCES: set[str] = set()
_PERSISTED_NONCE_CACHE: dict[str, tuple[int, int, set[str]]] = {}


_WAIT_KIND_INTERNAL = object()


def _wait_kind_digest_with_key(key: bytes, entity_id: Any, event: Any, wait_kind: Any, *,
                               issued_at: Any = None, nonce: Any = None,
                               episode: Any = None, attempt: Any = None,
                               _internal: Any = None) -> str:
    """Internal HMAC over an explicitly supplied key. Verification
    (:func:`_wait_attested`) and the authority-gated mint entry point
    (:func:`_wait_kind_digest`, after _require_mint_authority) are the
    only callers, via the module-private _WAIT_KIND_INTERNAL capability;
    a same-uid worker importing this helper with key material read from
    its env/key file but without that capability (and, for a usable
    proof, without a signed envelope -- see _wait_attested) is refused
    E-POLICY. This helper alone never mints an accepted proof."""
    if _internal is not _WAIT_KIND_INTERNAL:
        raise SwarmError(ErrorCode.E_POLICY,
                         "wait-kind digest helper requires internal mint/verify authority (F-62)")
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


def _wait_kind_digest(entity_id: Any, event: Any, wait_kind: Any, *,
                      issued_at: Any = None, nonce: Any = None,
                      episode: Any = None, attempt: Any = None) -> str:
    """Mint-side digest: requires owner authority (_require_mint_authority)
    exactly like _mint_wait_kind_proof, so a same-uid worker importing
    this private helper cannot compute fresh proofs bypassing the gate.
    Verifier-side _wait_attested uses _wait_kind_digest_with_key."""
    _require_mint_authority()
    return _wait_kind_digest_with_key(_load_wait_kind_key(), entity_id, event, wait_kind,
                                      issued_at=issued_at, nonce=nonce, episode=episode, attempt=attempt,
                                      _internal=_WAIT_KIND_INTERNAL)


def _wait_nonce_store_path() -> Path:
    raw = os.environ.get("SWARM_WAIT_KIND_CONSUMED_FILE") or ""
    if raw:
        return Path(raw)
    key_file_env = os.environ.get("SWARM_WAIT_KIND_KEY_FILE") or ""
    if key_file_env:
        return Path(key_file_env).parent / "wait-kind-consumed-nonces"
    from .paths import swarm_dir

    return swarm_dir() / "wait-kind-consumed-nonces"


def _persisted_consumed_wait_nonces() -> set[str]:
    """Cross-process consumed-nonce set (append-only file beside the key):
    replay protection must not end at the validating process's memory.
    Incremental: only bytes past the cached offset are parsed, and
    entries whose issued_at is older than the proof freshness window
    are pruned (such proofs are rejected on age regardless)."""
    path = _wait_nonce_store_path()
    ckey = str(path)
    try:
        st = path.stat()
    except OSError:
        _PERSISTED_NONCE_CACHE.pop(ckey, None)
        return set()
    ent = _PERSISTED_NONCE_CACHE.get(ckey)
    if ent is None or ent[0] != st.st_ino or st.st_size < ent[1]:
        offset, seen = 0, set()
    else:
        offset, seen = ent[1], ent[2]
    if st.st_size != offset:
        try:
            with open(path, "rb") as fh:
                fh.seek(offset)
                data = fh.read()
        except OSError:
            return seen
        if data and not data.endswith(b"\n"):
            cut = data.rfind(b"\n")
            data = data[: cut + 1] if cut >= 0 else b""
        offset += len(data)
        now = time.time()
        for line in data.decode("utf-8", errors="ignore").splitlines():
            parts = line.split()
            if not parts:
                continue
            expired = False
            if len(parts) > 1:
                try:
                    expired = (now - float(parts[1])) > _WAIT_PROOF_MAX_AGE_S
                except ValueError:
                    pass
            if expired:
                seen.discard(parts[0])
            else:
                seen.add(parts[0])
    _PERSISTED_NONCE_CACHE[ckey] = (st.st_ino, offset, seen)
    return seen


def _consume_wait_nonce(nonce: str, issued_at: Any = None) -> bool:
    """Burn a nonce in-process and in the shared append-only store.
    Returns False when already consumed (replay). A store write
    failure raises SwarmError (fail closed) rather than silently
    leaving cross-process replay open."""
    if nonce in _CONSUMED_WAIT_NONCES or nonce in _persisted_consumed_wait_nonces():
        return False
    _CONSUMED_WAIT_NONCES.add(nonce)
    try:
        path = _wait_nonce_store_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = f"{nonce} {issued_at if issued_at is not None else ''}\n".encode("utf-8")
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            view = memoryview(payload)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        _CONSUMED_WAIT_NONCES.discard(nonce)
        raise SwarmError(ErrorCode.E_DEP,
                         f"cannot persist consumed wait-kind nonce to {_wait_nonce_store_path()}: {exc}") from exc
    return True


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
    # Signed envelope (F-62): the HMAC digest alone is computable by any
    # same-uid holder of the shared wait-kind key, so an accepted proof
    # must also carry this owner-signed envelope binding the same fields.
    # Signing fails closed (E-POLICY) without a configured signing key.
    from . import envelope

    _env = envelope.build_envelope(source="swarm.wait-kind", target="swarm.lifecycle",
                                   msg_type="wait-kind.attested",
                                   payload={"entity_id": str(entity_id), "event": event,
                                            "wait_kind": wait_kind, "digest": dig,
                                            "issued_at": iat, "nonce": n,
                                            "episode": ep, "attempt": att})
    envelope.sign_envelope(_env, audit=False)
    return {"wait_kind": wait_kind, "digest": dig, "issued_at": iat,
            "nonce": n, "episode": ep, "attempt": att, "envelope": _env}


MAX_EVIDENCE_BYTES = 16 * 1024 * 1024


def _norm_attempt(attempt: Any) -> Any:
    """One consistent attempt default at every boundary: omitted
    (``None``) means attempt 0 (the first attempt); explicit values
    are validated strictly by the caller (int >= 0, bool refused)."""
    return 0 if attempt is None else attempt


def _require_mint_authority() -> None:
    """Minting requires owner authority: the process must carry
    SWARM_ATTESTATION_MINT_TOKEN (>=16 chars, verifier/gate/scheduler
    owner processes only — never worker task processes), and when a
    signing key is configured via SWARM_SIGNING_KEY the token must
    match that trusted secret (constant-time compare); an arbitrary
    self-set 16-char value does not satisfy the check. Minting also
    refuses without a configured signing key (see the mint fns)."""
    tok = os.environ.get("SWARM_ATTESTATION_MINT_TOKEN") or ""
    if len(tok) < 16:
        raise SwarmError(ErrorCode.E_POLICY,
                         "attestation mint requires owner authority: "
                         "SWARM_ATTESTATION_MINT_TOKEN is not configured in this process")
    _signing = os.environ.get("SWARM_SIGNING_KEY") or ""
    if _signing:
        if not hmac.compare_digest(tok, _signing):
            raise SwarmError(ErrorCode.E_POLICY,
                             "attestation mint requires owner authority: "
                             "SWARM_ATTESTATION_MINT_TOKEN does not match the configured signing key")
    else:
        # No SWARM_SIGNING_KEY: bind the caller token to a trusted secret
        # the caller did not merely self-assert (F-25). The token must
        # equal the provisioned HMAC signing secret when one is loaded
        # (env or owner-provisioned source). Never derive it from the
        # wait-kind key: that key is same-uid-readable by worker processes
        # (env or the shared 0600 key file, trusted without a fingerprint
        # pin by default), so deriving the mint token from it would let
        # the very workers the separation excludes compute the token and
        # mint proofs themselves (F-38). The global
        # real_key_configured() property alone authenticates no caller.
        from . import envelope

        _trusted: str | None = None
        _hmac_mat = envelope._signing_hmac()  # noqa: SLF001 - same-package custody
        if _hmac_mat is not None:
            _secret = _hmac_mat[0].decode("utf-8", "surrogateescape")
            if not envelope._is_public_dev_value(_secret):  # noqa: SLF001
                _trusted = _secret
        if _trusted is None or not hmac.compare_digest(tok, _trusted):
            raise SwarmError(ErrorCode.E_POLICY,
                             "attestation mint requires owner authority: "
                             "SWARM_ATTESTATION_MINT_TOKEN does not match a trusted "
                             "provisioned secret (a self-set token alone is insufficient)")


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
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_EVIDENCE_BYTES:
                return None
            h.update(chunk)
        return h.hexdigest()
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

    if envelope.signing_config_error() is not None or not envelope.real_key_configured():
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

    if envelope.signing_config_error() is not None or not envelope.real_key_configured():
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
    entity = ev.get("entity") if isinstance(ev.get("entity"), dict) else {}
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
    if nonce in _CONSUMED_WAIT_NONCES or nonce in _persisted_consumed_wait_nonces():
        return False
    try:
        age = time.time() - float(issued)
    except (TypeError, ValueError, OverflowError):
        return False
    if not (0.0 <= age <= _WAIT_PROOF_MAX_AGE_S):
        return False
    att = proof.get("attempt")
    if isinstance(att, bool) or not isinstance(att, int) or att < 0:
        return False
    # Episode and attempt are mandatory on the event (not bound only
    # when present): a proof minted for another waiting episode or
    # attempt must not replay into an event that omits them.
    ev_att = ev.get("attempt")
    if ev_att is None or isinstance(ev_att, bool) or not isinstance(ev_att, int) or ev_att != att:
        return False
    ev_ep = ev.get("episode")
    if ev_ep is None or ev_ep != episode:
        return False
    # F-62: a digest computed from the shared wait-kind key (readable by
    # same-uid workers) is not enough -- require the owner-signed envelope
    # minted by _mint_wait_kind_proof, bound to entity/event/kind/episode/
    # attempt/nonce/digest, verified against the signing key.
    _env = proof.get("envelope")
    if not isinstance(_env, dict) or _env.get("source") != "swarm.wait-kind" or _env.get("type") != "wait-kind.attested":
        return False
    _pl = _env.get("payload") if isinstance(_env.get("payload"), dict) else {}
    if (_pl.get("entity_id") != str(entity.get("id")) or _pl.get("event") != ev.get("event")
            or _pl.get("wait_kind") != required or _pl.get("nonce") != nonce
            or _pl.get("episode") != episode or _pl.get("attempt") != att
            or _pl.get("issued_at") != issued or _pl.get("digest") != proof.get("digest")):
        return False
    try:
        from . import envelope

        if not envelope.verify_envelope(_env):
            return False
    except Exception:  # noqa: BLE001 - a broken verifier attests nothing
        return False
    try:
        expected = _wait_kind_digest_with_key(_load_wait_kind_key(), entity.get("id"), ev.get("event"), required,
                                              issued_at=issued, nonce=nonce, episode=episode, attempt=att,
                                              _internal=_WAIT_KIND_INTERNAL)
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
    for key in ("contract", "contract_version", "kind", "table", "table_version", "table_digest", "entity", "to"):
        if key not in ev:
            raise SwarmError(ErrorCode.E_CONTRACT, f"loop event missing field {key!r}")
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
            _ent = ev.get("entity") if isinstance(ev.get("entity"), dict) else {}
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
        _matching_rows = [r for r in _normalised_edges(entry)
                          if r["from"] == frm and r["to"] == to]
        _matching = {r["event"] for r in _matching_rows}
        _guarded = sorted({r["guard"] for r in _matching_rows if r.get("guard")})
        if len(_matching) > 1 or _guarded:
            # An omitted event must not dodge a guarded edge (or pick
            # ambiguously among several events): refuse instead of
            # falling through with no guard enforced.
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"loop transition {frm!r} -> {to!r} in {ev['table']} requires an explicit "
                f"event (matching events={sorted(e for e in _matching if e)!r}, "
                f"guards={_guarded!r}); eventless validation refused",
                table=str(ev["table"]), guard=_guarded[0] if _guarded else None)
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
        _ent = ev.get("entity") if isinstance(ev.get("entity"), dict) else {}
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

        required_wait_kind = _WAIT_KIND_REQUIRED.get(effective_event)
        if (required_wait_kind is None or ev.get("wait_kind") != required_wait_kind
                or not _wait_attested(ev, required_wait_kind)):
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"loop transition {frm!r} -> {to!r} (event={ev.get('event')!r}) in {ev['table']} "
                f"requires wait_kind={required_wait_kind!r}, got {ev.get('wait_kind')!r} "
                f"(guard {edge_guard!r})",
                table=str(ev["table"]), guard=edge_guard,
            )
    if edge_guard == "workbook.waived-requires-gate-ref":
        gate_ref = ev.get("gate_ref")
        entity = ev.get("entity") if isinstance(ev.get("entity"), dict) else {}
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
    try:
        ev = build_transition_event(table=table, entity_kind=entity_kind, entity_id=entity_id,
                                    frm=frm, to=to, event=event, graph_id=graph_id,
                                    correlation_id=correlation_id, guards=guards,
                                    ledger_key=_ledger_key(root, state_dir), gate_ref=gate_ref,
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
    _evd = ev.get("evidence")
    if isinstance(_evd, dict) and isinstance(_evd.get("nonce"), str) and _evd.get("nonce"):
        # Burn the wait-kind nonce and never publish the bearer proof
        # (digest/nonce) to the ring/runlog audit trail (F-26).
        if not _consume_wait_nonce(_evd["nonce"], _evd.get("issued_at")):
            _dropped += 1
            raise SwarmError(ErrorCode.E_CONTRACT,
                             "wait-kind proof nonce already consumed; replay refused",
                             table=table)
        ev["evidence"] = {"wait_kind": _evd.get("wait_kind"), "redacted": True}
    _RING.append(ev)
    try:
        if _sink is None:
            _default_sink(ev, root=root, state_dir=state_dir)
        else:
            _sink(ev)
    except Exception:  # noqa: BLE001 - fail-open by contract
        _dropped += 1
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
    edges: dict[str, list[dict[str, Any]]] = {}
    for row in _normalised_edges(entry):
        edges.setdefault(row["from"], []).append(row)
    for rows in edges.values():
        rows.sort(key=lambda r: (r["to"], r["event"] or ""))
    path, guard_log, skipped_log = [start], [], []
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
        if name == "workbook.evidence-required":
            # Direct content check mirroring validate_event, never the
            # evaluate_guard state shortcut: a guarded edge must not
            # pass merely because its destination is outside the spec's
            # states list (e.g. ->evidence-attached without signed evidence).
            _entity_id = ctx.get("entity_id") or ctx.get("step_key")
            if not _entity_id and isinstance(ctx.get("entity"), dict):
                _entity_id = ctx["entity"].get("id")
            _ewb, _estep = _entity_gate_binding(_entity_id)
            if not evidence_attested(ctx.get("evidence"), entity_id=_entity_id,
                                     workbook_digest=_ewb, step_id=_estep, attempt=ctx.get("attempt")):
                verdict = {"guard": name, "verdict": "fail",
                           "reason": "guarded edge requires entity-bound signed evidence (direct check)"}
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
    while True:
        current = path[-1]
        if current in terminal:
            return result("terminal")
        if len(path) - 1 >= max_steps:
            return result("truncated")
        # Revisits/self-transitions are legitimate: forbid re-taking an
        # *edge* already in this walk, not a state already in the path.
        # Try candidates in sorted (to, event) order — including a
        # second event to the same destination — and take the first
        # whose guard passes. ``take`` only mutates path/guard_log on
        # success, so blocked attempts are side-effect free here.
        candidates = [e for e in edges.get(current, [])
                      if (e["from"], e["to"], e["event"]) not in used_edges]
        if not candidates:
            return result("incomplete")
        first_blocked = None
        blocked_dests: set[Any] = set()
        for cand in candidates:
            # Never fall back to an alternate edge to a destination whose
            # edge was just guard-blocked at this step: reaching that
            # destination via an unguarded event would report terminal/
            # completed for a destination the intended guarded edge
            # never proved. Other destinations may still be explored.
            if cand["to"] in blocked_dests:
                continue
            blocked = take(cand)
            if blocked is None:
                break
            skipped_log.append(blocked)
            blocked_dests.add(cand["to"])
            if first_blocked is None:
                first_blocked = blocked
        else:
            return result("blocked", first_blocked)
