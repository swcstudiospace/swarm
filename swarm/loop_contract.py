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

import hashlib
import itertools
import re
import threading
import json
from collections import deque
from pathlib import Path
from typing import Any, Callable, cast

from .errors import ErrorCode, SwarmError

__all__ = [
    "CONTRACT_NAME", "CONTRACT_VERSION", "REGISTRY_PATH", "TABLE_IDS",
    "TABLE_VERSIONS", "GUARD_CATALOGUE",
    "extract_tables", "build_registry", "load_registry", "table_entry",
    "build_transition_event", "validate_event", "emit_transition", "evaluate_guard",
    "set_sink", "recent_events", "dropped_events",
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

def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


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


def load_registry() -> dict[str, Any]:
    """Load the registry document on disk. Raises SwarmError(E_INPUT)
    when it is missing or malformed — the registry is load-bearing for
    fsm_map, so absence fails loudly here, never silently."""
    try:
        doc = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SwarmError(ErrorCode.E_INPUT, f"cannot load loop contract registry {REGISTRY_PATH}: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("contract") != CONTRACT_NAME:
        raise SwarmError(ErrorCode.E_INPUT, f"loop contract registry {REGISTRY_PATH} is not a {CONTRACT_NAME} document")
    return doc


def table_entry(table_id: str, registry: dict[str, Any] | None = None) -> dict[str, Any]:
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
    for table_id, entry in fresh.items():
        on_disk = (reg.get("tables") or {}).get(table_id)
        if on_disk is None:
            raise SwarmError(ErrorCode.E_CONTRACT, f"registry is missing table {table_id}", table=table_id)
        if on_disk.get("digest") != entry["digest"] or on_disk.get("version") != entry["version"]:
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
                    root: str | Path | None = None, state_dir: str | Path | None = None) -> dict[str, Any] | None:
    """Build, validate and emit one F1 transition event. Fail-open: any
    failure (bad registry, broken sink) is counted and ``None`` is
    returned — emission never breaks the transition it describes.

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
                                    ledger_key=_ledger_key(root, state_dir))
        validate_event(ev)
    except Exception:  # noqa: BLE001 - fail-open by contract
        _dropped += 1
        return None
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

def evaluate_guard(name: str, context: dict[str, Any]) -> dict[str, Any]:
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
    entry = GUARD_CATALOGUE.get(name)
    if entry is None:
        raise SwarmError(ErrorCode.E_CONTRACT,
                         f"unknown guard {name!r}; known: {sorted(GUARD_CATALOGUE)}",
                         guard=name)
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
