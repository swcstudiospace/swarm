"""Governed Substrate read/write for Swarm — the one client path (Phase 4 plumbing, SPE-47417).

Phase 4 of the Swarm 20-enhancement programme builds the shared patterns the
enhancements instantiate, once. This module is the governed client: every
Substrate read or write a swarm run makes through the plumbing layer goes
through :class:`GovernedClient`, so the governance rules live in exactly one
place instead of being re-derived (or skipped) per caller.

The laws it enforces:

* **Provenance-carrying memory writes.** A write through this client is
  impossible without a :class:`Provenance` — the run (correlation id), the
  task, and the verdict the write is downstream of (verdict id + the
  verdict record's sha256 digest, as produced by
  :mod:`swarm.ledger_gates`). A missing or malformed provenance raises
  ``SwarmError(E-INPUT)`` *before any transport call*: an unprovenanced
  write is refused, never sent and annotated later. The write itself goes
  through :func:`swarm.memory.memory_write`, so the run + task are bound
  into the write's idempotency identity by the existing machinery, and the
  client then records the write — provenance, idempotency key and outcome —
  as a ``fabric.write`` runlog record, so the write and its provenance sit
  on the same record chain, joinable by idempotency key and correlation id.
* **The closed event-kind vocabulary is respected.** Substrate's
  EVENT_KINDS is closed (see :mod:`swarm.substrate_tee`). This client never
  invents a kind: :meth:`GovernedClient.event_kind` resolves a swarm type
  through the tee's own map and refuses an unmapped type. New concepts
  ride the lawful way — as a ``payload.action`` value on an existing kind
  (the ``fabric.write`` record below carries ``action: "memory.write"``),
  with emissions made at literal call sites, as everywhere in this repo,
  so the tee's emit-site guard can see every type that can be emitted.
* **Reads stay fail-open, outcomes stay classified.** Reads delegate to
  :mod:`swarm.memory` (fail-open by its own contract); tool calls return
  the client's classified :class:`swarm.substrate_client.Outcome`, so a
  caller can tell "the server said no" from "no answer" — the distinction
  defect D-2 (the fail-open, non-load-bearing integration) erased.

The write side inherits :mod:`swarm.memory`'s honesty: a write counts as
done only when the returned outcome ``ok`` is true (accepted AND
verified-persisted); a ``denied`` outcome raises ``E-POLICY`` from the
memory layer, unchanged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from . import memory, runlog, substrate_client, substrate_tee
from .errors import ErrorCode, SwarmError

__all__ = ["Provenance", "GovernedWrite", "GovernedClient"]

_DIGEST_RE = re.compile(r"[0-9a-f]{64}")


def _require_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SwarmError(ErrorCode.E_INPUT, f"governed write provenance needs a non-empty {name}", field=name)
    return value


@dataclass(frozen=True)
class Provenance:
    """The provenance every governed write carries: run + verdict.

    ``run_id`` is the run's correlation id and ``task_id`` the task the
    write belongs to; together they bind the write into
    :func:`swarm.memory.idempotency_key`. ``verdict_id`` names the gate
    verdict (or verdict assessment) the write is downstream of and
    ``verdict_digest`` is that record's sha256 digest
    (:func:`swarm.ledger_gates.record_digest`) — the pair that lets a
    reader later verify the write's authorising verdict against the
    ledger instead of trusting the claim. ``surface`` optionally names
    the writing agent surface (one of the 30 swarm surfaces).
    """

    run_id: str
    task_id: str
    verdict_id: str
    verdict_digest: str
    surface: str | None = None

    def checked(self) -> Provenance:
        """Return self when every field is well-formed; raise E-INPUT otherwise."""
        _require_text(self.run_id, "run_id")
        _require_text(self.task_id, "task_id")
        _require_text(self.verdict_id, "verdict_id")
        if not isinstance(self.verdict_digest, str) or _DIGEST_RE.fullmatch(self.verdict_digest) is None:
            raise SwarmError(
                ErrorCode.E_INPUT,
                "governed write provenance needs verdict_digest as a sha256 hex digest",
                field="verdict_digest",
            )
        if self.surface is not None and self.surface not in memory.SWARM_SURFACES:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"governed write provenance surface must be one of the 30 swarm surfaces, got {self.surface!r}",
                field="surface",
            )
        return self

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "run_id": self.run_id,
            "task_id": self.task_id,
            "verdict_id": self.verdict_id,
            "verdict_digest": self.verdict_digest,
        }
        if self.surface is not None:
            out["surface"] = self.surface
        return out


@dataclass(frozen=True)
class GovernedWrite:
    """One governed write: the memory outcome plus its provenance and record state.

    ``recorded`` says whether the ``fabric.write`` runlog record was
    emitted; a write whose outcome is not ``ok`` is still recorded (the
    record is the provenance trail, not a success log).
    """

    outcome: memory.WriteOutcome
    provenance: Provenance
    recorded: bool

    @property
    def ok(self) -> bool:
        return self.outcome.ok

    @property
    def idempotency_key(self) -> str:
        return self.outcome.idempotency_key


class GovernedClient:
    """The one governed Substrate client path for a swarm run.

    ``env`` is the environment mapping the substrate client reads
    (``os.environ`` when omitted). ``root`` / ``state_dir`` locate the
    runlog the client's records are written to, exactly as in
    :mod:`swarm.runlog`.
    """

    def __init__(
        self,
        env: Mapping[str, str] | None = None,
        *,
        root: str | Path | None = None,
        state_dir: str | Path | None = None,
    ) -> None:
        self._env = env
        self._root = root
        self._state_dir = state_dir

    @property
    def root(self) -> str | Path | None:
        return self._root

    @property
    def state_dir(self) -> str | Path | None:
        return self._state_dir

    # --- writes -------------------------------------------------------------------

    def write_memory(
        self,
        kind: str,
        scope: str,
        text: str,
        *,
        provenance: Provenance | None,
        subject: str | None = None,
        graph_id: str | None = None,
        repo: str | None = None,
        surface: str | None = None,
        attempt: int = 1,
        expected_version: int | None = None,
    ) -> GovernedWrite:
        """One governed memory write. Refuses (E-INPUT) without full provenance.

        The refusal happens before any transport call. A server ``denied``
        raises ``E-POLICY`` from the memory layer, unchanged. Every other
        outcome — accepted, unverified, quarantined, conflict, unavailable —
        is returned in the :class:`GovernedWrite` with its provenance and
        is recorded as a ``fabric.write`` runlog record.
        """
        if provenance is None:
            raise SwarmError(
                ErrorCode.E_INPUT,
                "governed memory write requires provenance (run + verdict); an unprovenanced write is refused",
                field="provenance",
            )
        provenance = provenance.checked()
        writer_surface = surface or provenance.surface
        outcome = memory.memory_write(
            kind,
            scope,
            text,
            correlation_id=provenance.run_id,
            task_id=provenance.task_id,
            attempt=attempt,
            graph_id=graph_id,
            repo=repo,
            surface=writer_surface,
            subject=subject,
            expected_version=expected_version,
            env=self._env,
        )
        recorded = self._record_write(kind, scope, provenance, writer_surface, graph_id, repo, outcome)
        return GovernedWrite(outcome=outcome, provenance=provenance, recorded=recorded)

    def _record_write(
        self,
        kind: str,
        scope: str,
        provenance: Provenance,
        surface: str | None,
        graph_id: str | None,
        repo: str | None,
        outcome: memory.WriteOutcome,
    ) -> bool:
        """Emit the ``fabric.write`` record; False (never a raise) when the record could not be written."""
        try:
            resolved = memory.resolve_scope(scope, graph_id=graph_id, repo=repo, surface=surface)
        except Exception:  # noqa: BLE001 - the record names the scope as passed when it cannot be resolved here
            resolved = scope
        payload: dict[str, Any] = {
            "action": "memory.write",
            "kind": memory.KIND_MAP.get(kind, kind),
            "scope": resolved,
            "provenance": provenance.as_dict(),
            "idempotency_key": outcome.idempotency_key,
            "status": outcome.status,
            "ok": outcome.ok,
            "entry_id": outcome.entry_id,
            "version": outcome.version,
        }
        try:
            runlog.emit(
                "fabric.write",
                payload,
                source="fabric_client",
                correlation_id=provenance.run_id,
                task_id=provenance.task_id,
                root=self._root,
                state_dir=self._state_dir,
            )
            return True
        except Exception:  # noqa: BLE001 - a record failure never rewrites the write's outcome
            return False

    # --- reads ----------------------------------------------------------------------

    def read_memory(self, query: str, *, scope: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        """Governed read: ``memory_search`` through the memory door (fail-open, as the door is)."""
        return memory.memory_query(query, scope=scope, limit=limit, env=self._env)

    def run_context(self, repo: str | None = None, graph_id: str | None = None) -> str:
        """Run-start context (the substrate's ``memory_brief``), or ``''`` when absent (fail-open)."""
        return memory.run_start_context(repo, graph_id, env=self._env)

    def call_tool(
        self, name: str, arguments: dict[str, Any], *, surface: str | None = None
    ) -> substrate_client.Outcome:
        """One MCP tool call with its outcome classified (ok / refused / error / unreachable / busy / off)."""
        return substrate_client.mcp_call_outcome(name, arguments, self._env, surface=surface)

    # --- events ---------------------------------------------------------------------

    def event_kind(self, swarm_type: str) -> str:
        """The closed-vocabulary EVENT_KINDS value for ``swarm_type``; E-INPUT when unmapped.

        An unmapped type is refused, never downgraded: a new concept rides
        as a ``payload.action`` value on an existing kind (see
        :meth:`emit_event`), it does not become a new kind.
        """
        kind = substrate_tee.kind_for(swarm_type)
        if kind is None:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"swarm type {swarm_type!r} has no EVENT_KINDS mapping; new concepts ride as payload.action "
                "values on an existing kind, never as new kinds",
                field="swarm_type",
            )
        return kind
