"""Workbook-first dispatch enforcement: dispatch ticket + tools-released claim state (Phase 5, E13 / SPE-47424).

Phase 5 enhancement E13 of the Swarm 20-enhancement programme (P-SPE-20).
It absorbs SPE-46132 (dispatch ticket) and SPE-46133 (tools-released claim
state) and completes the premise of SWU-2 parent SPE-46131.

The landed workbook machinery (:mod:`swarm.workbook`) resolves, fetches and
digest-verifies workbooks, stamps ``workbook_ref`` on planned tasks, renders
the verified steps into assignment prompts, and mechanically refuses an
IN_REVIEW result whose workbook read-proof digests do not match. What it
never did was *enforce* workbook-first dispatch:

* selection produced no dispatch ticket binding agent + archetype +
  workbook together, so "this run was dispatched against that workbook"
  was a claim in a brief, not a record; and
* no claim state gated tool release, so a result could be ingested for a
  workbook-bound task without anything ever having released its tools.

This module is that enforcement core, fail-closed on every path:

* :func:`issue_ticket` — selection-time. Verifies the workbook through
  :func:`swarm.workbook.verify_workbook` (digest-verified against the
  substrate registry / local fetch the landed machinery already uses) and
  stores a :class:`DispatchTicket` (agent + archetype + workbook binding)
  as a Task Store record (``notes.dispatch_ticket``). A missing workbook
  ref, an absent workbook, or a digest mismatch refuses with a typed
  finding — no ticket is stored.
* :func:`release_tools` — the one legal claim-state transition,
  ``ticketed -> tools-released``. Re-verifies the workbook digest against
  the ticket before releasing, so a workbook swapped after ticketing
  refuses instead of releasing.
* :func:`require_tools_released` — the ingest gate. A workbook-bound task
  (one carrying ``workbook_ref`` or a ticket) whose ticket is missing or
  still pre-release refuses with a typed :class:`DispatchRefused` finding;
  :mod:`swarm.results` applies it to IN_REVIEW ingest exactly where the
  workbook read-proof is checked. The runner
  (``scripts/swarm_run.py``) issues the ticket and releases tools at
  claim time, before any session spawns — a dispatch that cannot ticket
  fails the task instead of dispatching.

Ticket and claim-state records are Task Store records, and every issue /
release / refusal is also a runlog record teed on the closed substrate
vocabulary via ``substrate_tee.TYPE_KINDS`` (``workbook.ticket.issued``
and ``workbook.tools.released`` ride ``claim``; ``workbook.dispatch.refused``
rides ``warning``) — no new EVENT_KINDS are invented. Ledger discipline is
unchanged: records reach the ledger only downstream of these verified
events through the existing tee.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from . import runlog
from .errors import ErrorCode, SwarmError
from .workbook import WorkbookRef, parse_workbook_ref, verify_workbook

__all__ = [
    "CLAIM_STATES",
    "CLAIM_TRANSITIONS",
    "PRE_RELEASE",
    "TOOLS_RELEASED",
    "DispatchFinding",
    "DispatchRefused",
    "DispatchTicket",
    "transition_claim_state",
    "ticket_of",
    "issue_ticket",
    "release_tools",
    "require_dispatch_ticket",
    "require_tools_released",
    "workbook_bound",
]

#: Claim states of a dispatch ticket. A fresh ticket is pre-release: the
#: binding exists but no tools have been released against it.
PRE_RELEASE = "ticketed"
TOOLS_RELEASED = "tools-released"
CLAIM_STATES = (PRE_RELEASE, TOOLS_RELEASED)
CLAIM_TRANSITIONS: dict[str, tuple[str, ...]] = {
    PRE_RELEASE: (TOOLS_RELEASED,),
    TOOLS_RELEASED: (),
}


def transition_claim_state(claim_state_from: str, to: str) -> str:
    """Enforce the CLAIM_TRANSITIONS table; returns ``to`` when legal.

    Refusals are typed: E-INPUT for an unknown state, E-CONTRACT for an
    illegal pair. Pure: emits nothing, stores nothing.
    """
    if claim_state_from not in CLAIM_STATES:
        raise SwarmError(ErrorCode.E_INPUT, f"dispatch ticket: unknown claim state {claim_state_from!r}")
    if to not in CLAIM_STATES:
        raise SwarmError(ErrorCode.E_INPUT, f"dispatch ticket: unknown claim state {to!r}")
    if to not in CLAIM_TRANSITIONS[claim_state_from]:
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"dispatch ticket claim state {claim_state_from} -> {to} is not a legal transition",
        )
    return to


@dataclass(frozen=True)
class DispatchFinding:
    """One typed dispatch-enforcement finding.

    ``reason`` is a stable machine-readable token (``no-workbook``,
    ``workbook-absent``, ``digest-mismatch``, ``no-ticket``,
    ``pre-release``, ``illegal-transition``); ``claim_state`` is the
    ticket's claim state when a ticket exists, else None.
    """

    reason: str
    detail: str
    claim_state: str | None = None
    ticket_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "detail": self.detail,
            "claim_state": self.claim_state,
            "ticket_id": self.ticket_id,
            "action": "workbook.dispatch.refused",
        }


class DispatchRefused(SwarmError):
    """A workbook-first dispatch / ingest refusal, carrying its typed finding.

    E-CONTRACT for a binding or claim-state refusal; E-DEP when the
    workbook itself is absent (the dependency the ticket must bind did
    not answer).
    """

    def __init__(self, finding: DispatchFinding, *, code: ErrorCode = ErrorCode.E_CONTRACT) -> None:
        self.finding = finding
        super().__init__(
            code,
            f"workbook-first dispatch refused ({finding.reason}): {finding.detail}",
            reason=finding.reason,
            claim_state=finding.claim_state,
            ticket_id=finding.ticket_id,
        )


@dataclass(frozen=True)
class DispatchTicket:
    """The dispatch ticket: agent + archetype + workbook binding, digest-verified.

    Stored as a Task Store record in ``notes.dispatch_ticket``; the
    ``claim_state`` field is the tools-released claim state.
    """

    ticket_id: str
    task_id: str
    correlation_id: str
    agent_id: str
    archetype: str
    workbook_digest: str
    workbook_handle: str
    claim_state: str = PRE_RELEASE
    issued_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "task_id": self.task_id,
            "correlation_id": self.correlation_id,
            "agent_id": self.agent_id,
            "archetype": self.archetype,
            "workbook_digest": self.workbook_digest,
            "workbook_handle": self.workbook_handle,
            "claim_state": self.claim_state,
            "issued_at": self.issued_at,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "DispatchTicket | None":
        if not isinstance(raw, dict):
            return None
        try:
            return cls(
                ticket_id=str(raw["ticket_id"]),
                task_id=str(raw["task_id"]),
                correlation_id=str(raw.get("correlation_id") or ""),
                agent_id=str(raw["agent_id"]),
                archetype=str(raw.get("archetype") or ""),
                workbook_digest=str(raw["workbook_digest"]),
                workbook_handle=str(raw.get("workbook_handle") or ""),
                claim_state=str(raw.get("claim_state") or PRE_RELEASE),
                issued_at=str(raw.get("issued_at") or ""),
            )
        except (KeyError, TypeError, ValueError):
            return None


def ticket_of(task: Mapping[str, Any]) -> DispatchTicket | None:
    """The ticket stored on a task row (``notes.dispatch_ticket``), or None."""
    notes = task.get("notes_json") if isinstance(task, Mapping) else None
    if not isinstance(notes, Mapping):
        return None
    return DispatchTicket.from_dict(notes.get("dispatch_ticket"))


def workbook_bound(task: Mapping[str, Any]) -> bool:
    """True when a task is workbook-bound: it carries a workbook_ref or a ticket."""
    notes = task.get("notes_json") if isinstance(task, Mapping) else None
    if not isinstance(notes, Mapping):
        return False
    return bool(notes.get("workbook_ref") or notes.get("dispatch_ticket"))


def _emit_kwargs(store: Any, task: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "source": "workbook_dispatch",
        "correlation_id": str(task.get("correlation_id") or "") or None,
        "task_id": str(task.get("task_id") or "") or None,
        "state_dir": store.path.parent,
    }


def _emit_issued(store: Any, payload: dict[str, Any], task: Mapping[str, Any]) -> None:
    """Write the ticket-issued runlog record (teed on the closed vocabulary); never raises."""
    try:
        runlog.emit("workbook.ticket.issued", payload, **_emit_kwargs(store, task))
    except Exception:  # noqa: BLE001 - the record must never mask the enforcement outcome
        pass


def _emit_released(store: Any, payload: dict[str, Any], task: Mapping[str, Any]) -> None:
    """Write the tools-released runlog record (teed on the closed vocabulary); never raises."""
    try:
        runlog.emit("workbook.tools.released", payload, **_emit_kwargs(store, task))
    except Exception:  # noqa: BLE001 - the record must never mask the enforcement outcome
        pass


def _emit_refused(store: Any, payload: dict[str, Any], task: Mapping[str, Any]) -> None:
    """Write the refusal runlog record (teed on the closed vocabulary); never raises."""
    try:
        runlog.emit("workbook.dispatch.refused", payload, **_emit_kwargs(store, task))
    except Exception:  # noqa: BLE001 - the record must never mask the enforcement outcome
        pass


def _refuse(store: Any, task: Mapping[str, Any], finding: DispatchFinding,
            *, code: ErrorCode = ErrorCode.E_CONTRACT) -> DispatchRefused:
    _emit_refused(store, finding.as_dict(), task)
    return DispatchRefused(finding, code=code)


def _resolve_ref(task: Mapping[str, Any], workbook_ref: Any) -> WorkbookRef:
    raw = workbook_ref
    if raw is None:
        notes = task.get("notes_json") if isinstance(task, Mapping) else None
        raw = notes.get("workbook_ref") if isinstance(notes, Mapping) else None
    return parse_workbook_ref(raw)


def _verify(store: Any, task: Mapping[str, Any], ref: WorkbookRef,
            fetch: Callable[[WorkbookRef], Any] | None) -> None:
    """Digest-verify the workbook for ``ref``; refuse typed on mismatch / absence."""
    try:
        verified = verify_workbook(ref, fetch=fetch)
    except SwarmError as err:
        raise _refuse(
            store, task,
            DispatchFinding("digest-mismatch", str(err)),
        ) from err
    if verified is None:
        raise _refuse(
            store, task,
            DispatchFinding(
                "workbook-absent",
                f"workbook {ref.handle!r} (digest {ref.digest}) could not be fetched; "
                "a dispatch ticket cannot bind an unverifiable workbook",
            ),
            code=ErrorCode.E_DEP,
        )


def issue_ticket(store: Any, task: Mapping[str, Any], *, agent_id: str | None = None,
                 archetype: str | None = None, workbook_ref: Any = None,
                 fetch: Callable[[WorkbookRef], Any] | None = None) -> DispatchTicket:
    """Issue the dispatch ticket for one task at selection time.

    The workbook is fetched and digest-verified first; only a verified
    binding is ticketed. The ticket is stored on the task
    (``notes.dispatch_ticket``, claim state ``ticketed``) and a
    ``workbook.ticket.issued`` record is emitted. Re-issuing for the same
    agent + archetype + workbook binding is idempotent (the existing
    ticket, in whatever claim state, is returned); a stored ticket for a
    *different* binding refuses instead of silently rebinding.
    """
    tid = str(task.get("task_id") or "")
    agent = str(agent_id or task.get("agent_id") or "")
    if not agent:
        raise _refuse(store, task, DispatchFinding("no-agent", "a dispatch ticket needs an agent"))
    try:
        ref = _resolve_ref(task, workbook_ref)
    except SwarmError as err:
        raise _refuse(store, task, DispatchFinding("no-workbook", str(err))) from err
    arch = str(archetype or "")
    if not arch:
        notes = task.get("notes_json") if isinstance(task, Mapping) else None
        arch = str(notes.get("archetype") or "") if isinstance(notes, Mapping) else ""
    if not arch:
        from .cost_model import archetype_of

        arch = archetype_of(task)
    existing = ticket_of(task)
    if existing is not None:
        if (existing.agent_id == agent and existing.archetype == arch
                and existing.workbook_digest == ref.digest and existing.workbook_handle == ref.handle):
            return existing
        raise _refuse(
            store, task,
            DispatchFinding(
                "digest-mismatch",
                f"task {tid} already holds ticket {existing.ticket_id} binding agent "
                f"{existing.agent_id} / archetype {existing.archetype} / workbook "
                f"{existing.workbook_digest}; refusing to rebind to agent {agent} / "
                f"archetype {arch} / workbook {ref.digest}",
                claim_state=existing.claim_state, ticket_id=existing.ticket_id,
            ),
        )
    _verify(store, task, ref, fetch)
    ticket_id = hashlib.sha256(
        f"{tid}|{agent}|{arch}|{ref.digest}|{ref.handle}".encode("utf-8")
    ).hexdigest()[:32]
    ticket = DispatchTicket(
        ticket_id=ticket_id,
        task_id=tid,
        correlation_id=str(task.get("correlation_id") or ""),
        agent_id=agent,
        archetype=arch,
        workbook_digest=ref.digest,
        workbook_handle=ref.handle,
        claim_state=PRE_RELEASE,
        issued_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    )
    store.set_notes(tid, dispatch_ticket=ticket.as_dict())
    _emit_issued(store, ticket.as_dict(), task)
    return ticket


def release_tools(store: Any, task: Mapping[str, Any], *,
                  fetch: Callable[[WorkbookRef], Any] | None = None) -> DispatchTicket:
    """Move a task's ticket to the tools-released claim state.

    The workbook is re-verified against the ticket's digest before
    release: a workbook that no longer fetches, or whose bytes no longer
    hash to the ticketed digest, refuses and the claim state does not
    move. Releasing an already-released ticket is idempotent.
    """
    ticket = ticket_of(task)
    if ticket is None:
        raise _refuse(
            store, task,
            DispatchFinding("no-ticket", f"task {task.get('task_id')} holds no dispatch ticket; "
                                         "tools cannot be released before a ticket is issued"),
        )
    if ticket.claim_state == TOOLS_RELEASED:
        return ticket
    try:
        transition_claim_state(ticket.claim_state, TOOLS_RELEASED)
    except SwarmError as err:
        raise _refuse(
            store, task,
            DispatchFinding("illegal-transition", str(err),
                            claim_state=ticket.claim_state, ticket_id=ticket.ticket_id),
        ) from err
    _verify(store, task, WorkbookRef(digest=ticket.workbook_digest, handle=ticket.workbook_handle), fetch)
    released = DispatchTicket(
        ticket_id=ticket.ticket_id, task_id=ticket.task_id, correlation_id=ticket.correlation_id,
        agent_id=ticket.agent_id, archetype=ticket.archetype,
        workbook_digest=ticket.workbook_digest, workbook_handle=ticket.workbook_handle,
        claim_state=TOOLS_RELEASED, issued_at=ticket.issued_at,
    )
    store.set_notes(ticket.task_id, dispatch_ticket=released.as_dict())
    _emit_released(store, released.as_dict(), task)
    return released


def require_dispatch_ticket(task: Mapping[str, Any]) -> DispatchTicket:
    """The task's dispatch ticket, or a typed no-ticket refusal (dispatch gate)."""
    ticket = ticket_of(task)
    if ticket is None:
        raise DispatchRefused(DispatchFinding(
            "no-ticket",
            f"task {task.get('task_id')} has no dispatch ticket; workbook-first dispatch "
            "requires a ticket issued against a digest-verified workbook before dispatch",
        ))
    return ticket


def require_tools_released(task: Mapping[str, Any]) -> DispatchTicket:
    """The task's ticket in the tools-released claim state, or a typed refusal.

    Refuses ``no-ticket`` when no ticket is stored, ``digest-mismatch``
    when the stored ticket no longer binds the task's current
    ``workbook_ref`` digest, and ``pre-release`` while the claim state is
    still ``ticketed``. Pure: emits nothing, stores nothing — the caller
    (ingest) owns the refusal record, exactly like the workbook
    read-proof check beside it.
    """
    ticket = require_dispatch_ticket(task)
    notes = task.get("notes_json") if isinstance(task, Mapping) else None
    ref_raw = notes.get("workbook_ref") if isinstance(notes, Mapping) else None
    if ref_raw:
        try:
            ref = parse_workbook_ref(ref_raw)
        except SwarmError as err:
            raise DispatchRefused(DispatchFinding(
                "digest-mismatch", str(err),
                claim_state=ticket.claim_state, ticket_id=ticket.ticket_id)) from err
        if ref.digest != ticket.workbook_digest or ref.handle != ticket.workbook_handle:
            raise DispatchRefused(DispatchFinding(
                "digest-mismatch",
                f"dispatch ticket {ticket.ticket_id} binds workbook {ticket.workbook_digest} "
                f"({ticket.workbook_handle}) but the task now names {ref.digest} ({ref.handle})",
                claim_state=ticket.claim_state, ticket_id=ticket.ticket_id))
    if ticket.claim_state != TOOLS_RELEASED:
        raise DispatchRefused(DispatchFinding(
            "pre-release",
            f"dispatch ticket {ticket.ticket_id} is in claim state {ticket.claim_state!r}; "
            "ingest is refused until the claim reaches 'tools-released'",
            claim_state=ticket.claim_state, ticket_id=ticket.ticket_id))
    return ticket
