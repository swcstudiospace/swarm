"""Core -> Swarm dispatch surface: the invoked entry for Core work orders (Phase 5, E15 / SPE-47424).

Phase 5 enhancement E15 of the Swarm 20-enhancement programme (P-SPE-20):
the Core -> Swarm half of the Core two-way surface.

Verify-first against the current trees (2026-12-19, Core gsd-pstack
origin/main 90b186c, agent-swarm origin/main 4eeb7ef3) found the Dec-11
spec framing overtaken on the Core side and still open on this side:

* Core HAS landed its registry + dispatch surfaces (P-SPE-19 Phase 4/5,
  plus Core 40 PRs #101-#105): ``omp-plugin/registry/tools.json`` (79
  tools, three of kind ``swarm``: ``quick-fanout``, ``fanout-dispatch``,
  ``workflow-stack``), match-scoring selection and dry-run work orders
  (``omp-plugin/scripts/dispatch_score.py``), and ``runner.dispatch``,
  which records the run BEFORE work and returns a *work order*
  (``run_id``, ``tool``, ``workbook``, ``kind``, ``workflow``,
  ``subagent``, ``skills``, ``entry_point``, ``verification``,
  ``termination``, ``failure``, ``state_dir``, ``record_path``).
* Core has NOT landed any code that hands a swarm-kind work order to
  Swarm: ``subagent_runner`` marks kind ``swarm`` HOST_ROUTED and
  refuses without an injected executor (no executor exists in the
  repo), and ``fanout_dispatch`` states it "does NOT spawn workers:
  spawning stays with the orchestrator". The host LLM is still the
  de-facto connector for this direction — register row 12's gap, in
  its current form.
* Swarm HAS the recording surfaces (Task Store, runlog + the closed
  substrate tee vocabulary) but no entry that consumes a Core work
  order: ``scripts/swarm_mcp.py`` is read-only (status / health /
  results), and ``swarm.gsd_server_client.swarm_dispatch`` targets
  Swarm's own Rust gsd-server, not gsd-pstack Core.

This module is the genuinely missing piece, built once, on the Swarm
side (the spec's named counterpart — the Core-side call site is a thin
adapter onto this entry; see docs/core-dispatch.md):

* :func:`parse_work_order` — fail-closed validation of a Core work
  order against the versioned contract ``core.work-order.v1``
  (``swarm/schemas/core.work-order.v1.json`` — the exact shape
  ``runner._work_order`` emits at Core 90b186c). Only ``kind ==
  "swarm"`` work orders are Swarm's to execute; any other kind, a
  missing field, or a malformed value refuses with a typed
  :class:`CoreDispatchRefused` finding — never a partial dispatch.
* :func:`dispatch_work_order` — records the dispatch in the Task
  Store as one task under a deterministic correlation
  (``core-<core run_id>``), assigned to A01 (the orchestrator is the
  receiving agent; the work order's ``subagent`` text is the Core
  suite's own staffing prose and is carried verbatim in the record,
  not parsed into a roster id). The task lands PLANNED — opened and
  assigned, exactly like the connector's ``swarm_dispatch`` — with
  the full Core binding in ``notes.core_dispatch`` (Core run id,
  tool, workbook reference, verification / termination / failure
  contracts carried by reference: the verdict remains Core's
  artefact, consumed by reference — that consumption is E16's).
  A caller prompt is recorded hash-only (sha256 + length), never in
  clear. Re-dispatching the same Core run id is idempotent (the
  existing record is returned); the same run id with a different
  binding refuses instead of silently rebinding.
* Every received dispatch emits ``core.dispatch.received`` and every
  refusal ``core.dispatch.refused`` through :mod:`swarm.runlog`,
  mapped onto the closed substrate vocabulary in
  ``substrate_tee.TYPE_KINDS`` (``claim`` / ``warning``) — no new
  EVENT_KINDS. Ledger discipline is unchanged: records reach the
  ledger only downstream of these verified events through the
  existing tee.

The CLI entry is ``scripts/core_dispatch.py`` — the stable code path
a Core suite entry (or a ``subagent_runner`` executor adapter in
gsd-pstack) invokes. No host session is in the loop.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any, Mapping

from . import runlog
from .correlation import validate_id
from .errors import ErrorCode, SwarmError
from .schema import load_schema, validate

__all__ = [
    "CONTRACT",
    "WORK_ORDER_SCHEMA",
    "RECEIVING_AGENT",
    "CoreFinding",
    "CoreDispatchRefused",
    "correlation_for",
    "task_id_for",
    "parse_work_order",
    "dispatch_work_order",
]

#: The work-order contract this surface consumes. Additive fields only
#: within v1; a breaking Core change bumps the version and the schema.
CONTRACT = "core.work-order.v1"
WORK_ORDER_SCHEMA = "core.work-order.v1"

#: The roster agent a Core dispatch lands with: A01, the orchestrator.
#: The work order's ``subagent`` field is Core suite prose (e.g.
#: "workpool of bound workers plus one join verifier"), not a roster
#: id, so it is carried in the record verbatim and never parsed.
RECEIVING_AGENT = "A01"

#: Work-order fields the v1 contract requires, all emitted by
#: ``runner._work_order`` in gsd-pstack at 90b186c.
REQUIRED_FIELDS = (
    "run_id", "tool", "workbook", "kind", "workflow", "subagent",
    "skills", "entry_point", "verification", "termination", "failure",
    "state_dir", "record_path",
)


@dataclass(frozen=True)
class CoreFinding:
    """One typed Core-dispatch finding.

    ``reason`` is a stable machine-readable token (``bad-shape``,
    ``not-swarm-kind``, ``binding-mismatch``); ``core_run_id`` /
    ``tool`` name the offending work order when they could be read.
    """

    reason: str
    detail: str
    core_run_id: str | None = None
    tool: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "detail": self.detail,
            "core_run_id": self.core_run_id,
            "tool": self.tool,
            "action": "core.dispatch.refused",
        }


class CoreDispatchRefused(SwarmError):
    """A Core work-order refusal, carrying its typed finding.

    E-INPUT for a malformed work order (the caller's input), E-CONTRACT
    for a well-formed order this surface must not take (a non-swarm
    kind, or a run id already bound to a different dispatch).
    """

    def __init__(self, finding: CoreFinding, *, code: ErrorCode = ErrorCode.E_INPUT) -> None:
        self.finding = finding
        super().__init__(
            code,
            f"core dispatch refused ({finding.reason}): {finding.detail}",
            reason=finding.reason,
            core_run_id=finding.core_run_id,
            tool=finding.tool,
        )


def correlation_for(core_run_id: str) -> str:
    """The swarm correlation a Core run's dispatch records live under."""
    return f"core-{core_run_id}"


def task_id_for(core_run_id: str) -> str:
    """The deterministic Task Store id for one Core run's dispatch.

    Derived from the Core run id alone, so a re-dispatch of the same
    Core run collides with its own record (idempotency / mismatch
    detection) instead of minting a second task.
    """
    return "CORE-" + hashlib.sha256(core_run_id.encode("utf-8")).hexdigest()[:12]


def parse_work_order(raw: Any) -> dict[str, Any]:
    """Validate one Core work order against ``core.work-order.v1``.

    Fail-closed: a non-mapping, a schema violation, an identifier
    outside the swarm id charset, or a ``kind`` other than ``swarm``
    raises :class:`CoreDispatchRefused`. Returns the order as a plain
    dict (the caller's object is never mutated). Pure: emits nothing,
    stores nothing — the caller owns the refusal record.
    """
    if not isinstance(raw, Mapping):
        raise CoreDispatchRefused(CoreFinding(
            "bad-shape", f"work order is not a mapping: {type(raw).__name__}"))
    order = dict(raw)
    errors = validate(order, load_schema(WORK_ORDER_SCHEMA))
    if errors:
        raise CoreDispatchRefused(CoreFinding(
            "bad-shape", f"work order violates {WORK_ORDER_SCHEMA}: {errors[0]}",
            core_run_id=str(order.get("run_id") or "") or None,
            tool=str(order.get("tool") or "") or None))
    run_id = order["run_id"]
    if validate_id(run_id, "core run_id") is None:
        raise CoreDispatchRefused(CoreFinding(
            "bad-shape", f"core run_id {run_id!r} is outside the swarm identifier charset",
            tool=str(order.get("tool") or "") or None))
    if validate_id(order["tool"], "core tool") is None:
        raise CoreDispatchRefused(CoreFinding(
            "bad-shape", f"core tool name {order['tool']!r} is outside the swarm identifier charset",
            core_run_id=run_id))
    if order["kind"] != "swarm":
        raise CoreDispatchRefused(CoreFinding(
            "not-swarm-kind",
            f"work order for tool {order['tool']!r} has kind {order['kind']!r}; "
            "only kind 'swarm' dispatches to Swarm — other kinds stay with their own executors",
            core_run_id=run_id, tool=order["tool"]),
            code=ErrorCode.E_CONTRACT)
    return order


def _emit_received(store: Any, payload: dict[str, Any],
                     *, correlation_id: str | None, task_id: str | None) -> None:
    """Write the dispatch-received runlog record (teed on the closed vocabulary); never raises."""
    try:
        runlog.emit("core.dispatch.received", payload, source="core_dispatch",
                    correlation_id=correlation_id, task_id=task_id,
                    state_dir=store.path.parent)
    except Exception:  # noqa: BLE001 - the record must never mask the dispatch outcome
        pass


def _emit_refused(store: Any, payload: dict[str, Any],
                    *, correlation_id: str | None, task_id: str | None) -> None:
    """Write the dispatch-refused runlog record (teed on the closed vocabulary); never raises."""
    try:
        runlog.emit("core.dispatch.refused", payload, source="core_dispatch",
                    correlation_id=correlation_id, task_id=task_id,
                    state_dir=store.path.parent)
    except Exception:  # noqa: BLE001 - the record must never mask the dispatch outcome
        pass


def _refuse(store: Any, finding: CoreFinding, *, code: ErrorCode = ErrorCode.E_INPUT,
            correlation_id: str | None = None, task_id: str | None = None) -> CoreDispatchRefused:
    _emit_refused(store, finding.as_dict(), correlation_id=correlation_id, task_id=task_id)
    return CoreDispatchRefused(finding, code=code)


def _binding_of(task: Mapping[str, Any]) -> dict[str, Any] | None:
    notes = task.get("notes_json") if isinstance(task, Mapping) else None
    if not isinstance(notes, Mapping):
        return None
    binding = notes.get("core_dispatch")
    return dict(binding) if isinstance(binding, Mapping) else None


def _record(binding: Mapping[str, Any], *, status: str, state: str) -> dict[str, Any]:
    return {
        "contract": CONTRACT,
        "status": status,
        "correlation_id": binding["correlation_id"],
        "task_id": binding["task_id"],
        "core_run_id": binding["core_run_id"],
        "tool": binding["tool"],
        "workbook": binding["workbook"],
        "agent_id": binding["agent_id"],
        "state": state,
    }


def dispatch_work_order(store: Any, raw: Any, *, prompt: str | None = None,
                        agent_id: str = RECEIVING_AGENT) -> dict[str, Any]:
    """Record one Core work order's dispatch into Swarm.

    Validates the order (:func:`parse_work_order`), then creates the
    dispatch task (CREATED -> VALIDATED -> PLANNED, agent assigned at
    creation) with the Core binding in ``notes.core_dispatch`` and
    emits ``core.dispatch.received``. Returns the dispatch record —
    the swarm run reference (correlation id + task id) a Core caller
    cites.

    Idempotent per Core run id: re-dispatching the same order returns
    the existing record with status ``already-dispatched`` and emits
    nothing new; the same run id carrying a different tool / workbook
    binding refuses ``binding-mismatch``. A malformed or non-swarm
    order refuses typed and is recorded as ``core.dispatch.refused``
    (when its run id could be read, under that run's correlation).
    """
    try:
        order = parse_work_order(raw)
    except CoreDispatchRefused as refused:
        finding = refused.finding
        correlation_id = correlation_for(finding.core_run_id) if finding.core_run_id else None
        if validate_id(correlation_id, "correlation_id") is None:
            correlation_id = None
        raise _refuse(store, finding, code=refused.code, correlation_id=correlation_id) from refused

    run_id = str(order["run_id"])
    correlation_id = correlation_for(run_id)
    task_id = task_id_for(run_id)

    existing: Mapping[str, Any] | None
    try:
        existing = store.get(task_id)
    except SwarmError:
        existing = None
    if existing is not None:
        existing_binding = _binding_of(existing)
        if existing_binding is not None:
            if (existing_binding.get("tool") == order["tool"]
                    and existing_binding.get("workbook") == order["workbook"]):
                return _record(existing_binding, status="already-dispatched",
                               state=str(existing.get("state") or ""))
            raise _refuse(
                store,
                CoreFinding(
                    "binding-mismatch",
                    f"core run {run_id} is already dispatched as tool "
                    f"{existing_binding.get('tool')!r} / workbook {existing_binding.get('workbook')!r}; "
                    f"refusing to rebind to tool {order['tool']!r} / workbook {order['workbook']!r}",
                    core_run_id=run_id, tool=str(order["tool"])),
                code=ErrorCode.E_CONTRACT, correlation_id=correlation_id, task_id=task_id)
        raise _refuse(
            store,
            CoreFinding(
                "binding-mismatch",
                f"task {task_id} already exists without a core_dispatch binding; "
                f"refusing to adopt it for core run {run_id}",
                core_run_id=run_id, tool=str(order["tool"])),
            code=ErrorCode.E_CONTRACT, correlation_id=correlation_id, task_id=task_id)

    verification = order["verification"] if isinstance(order["verification"], Mapping) else {}
    done_check = verification.get("done_check")
    binding: dict[str, Any] = {
        "contract": CONTRACT,
        "core_run_id": run_id,
        "task_id": task_id,
        "correlation_id": correlation_id,
        "tool": order["tool"],
        "kind": order["kind"],
        "workbook": order["workbook"],
        "workflow": order["workflow"],
        "subagent": order["subagent"],
        "skills": list(order["skills"]),
        "entry_point": dict(order["entry_point"]),
        "verification": dict(verification),
        "termination": order["termination"],
        "failure": order["failure"],
        "core_state_dir": order["state_dir"],
        "core_record_path": order["record_path"],
        "agent_id": agent_id,
        "prompt_sha256": (
            hashlib.sha256(prompt.encode("utf-8")).hexdigest() if prompt is not None else None),
        "prompt_chars": len(prompt) if prompt is not None else None,
        "received_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    store.create(
        task_id=task_id,
        correlation_id=correlation_id,
        capability="core.dispatch",
        agent_id=agent_id,
        title=f"Core dispatch: {order['tool']} ({order['workflow']})",
        acceptance=[done_check] if isinstance(done_check, str) and done_check else [],
        notes={"core_dispatch": binding},
    )
    store.transition(task_id, "VALIDATED", actor=agent_id,
                     reason=f"core work order {run_id} validated against {CONTRACT}")
    store.transition(task_id, "PLANNED", actor=agent_id,
                     reason=f"dispatched from Core run {run_id} (tool {order['tool']})")
    record = _record(binding, status="dispatched", state="PLANNED")
    _emit_received(store, {**record, "work_order_sha256":
                   hashlib.sha256(json.dumps(order, sort_keys=True).encode("utf-8")).hexdigest()},
                   correlation_id=correlation_id, task_id=task_id)
    return record
