"""Load-bearing fabric mode: gated tee + gated leases (Phase 5, E1 / SPE-47421).

Phase 5 enhancement E1 of the Swarm 20-enhancement programme (P-SPE-20).
It closes forensic defect D-2 for the two Swarm -> Substrate surfaces
that carry run truth:

* the event tee (:mod:`swarm.substrate_tee`) into Substrate's ``/events``
  door — the only lawful road to the GreptimeDB ledger (ADR 0004,
  one-writer rule; Swarm never holds a ledger client), and
* leases (:mod:`swarm.substrate_lease`) through Substrate's lease surface
  — the only lawful road to the TimescaleDB coordination index.

Today both surfaces are fail-open: ``substrate_client`` yields ``None``
on every failure, an unanswered lease request lets the task run
"unleased and says so", and a full graph can run with Substrate down
with no consequence beyond annotations. That is correct for an advisory
run. It is wrong for a run whose record is meant to be read as
load-bearing truth.

This module adds the missing mode. When fabric is *required* —
``SWARM_FABRIC_REQUIRED=1`` in the environment, or ``required=True``
passed explicitly — the same failures stop being annotations:

* an unacknowledged run-critical event **parks** the run, and
* an unanswered lease request **parks** the run,

each with a typed finding: a :class:`FabricParked` error (``E-DEP``)
carrying a structured :class:`FabricFinding`, plus a local
``fabric.parked`` runlog record (``warning`` on the closed vocabulary —
no new EVENT_KINDS are invented; the new swarm types ride
``TYPE_KINDS`` onto existing kinds, exactly as the law requires).

When fabric is not required, behaviour is the historic one, made
explicit: the event / claim proceeds annotated — a local
``fabric.annotated`` runlog record (``note``) names the degradation —
and nothing parks. Acknowledged events and held leases in either mode
emit ``fabric.acknowledged`` / proceed with no finding.

A server *refusal* is not an unanswered request: a lease ``DENIED`` or
``REFUSED`` already blocks dispatch in :mod:`swarm.substrate_lease`
(``Claim.dispatch`` is false) in every mode, and a tee refusal for a
run-critical event parks a gated run just as no-answer does — the
record did not reach the ledger either way. ``BUSY`` (local request
slots, nothing sent) is an unanswered request for gating purposes.

Ledger discipline is unchanged: this module only ever calls the tee;
ledger writes remain downstream of verified events via
:mod:`swarm.verified_ledger`, and Swarm still holds no ledger or index
client of its own.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from . import runlog, substrate_client, substrate_lease, substrate_tee
from .errors import ErrorCode, SwarmError

__all__ = [
    "FABRIC_REQUIRED_ENV",
    "FabricFinding",
    "FabricParked",
    "FabricGate",
    "TeeOutcome",
    "LeaseOutcome",
    "fabric_required",
]

FABRIC_REQUIRED_ENV = "SWARM_FABRIC_REQUIRED"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

# TeeFn mirrors substrate_tee.tee: (record, ctx_root, *, env) -> bool.
TeeFn = Callable[..., bool]
# ClaimFn mirrors substrate_lease.claim_node.
ClaimFn = Callable[..., tuple[substrate_lease.Claim, substrate_lease.Lease | None]]

# Lease claim statuses that mean "no answer decided this claim":
# the task would otherwise run unleased (UNLEASED/OFF) or wait on local
# slots (BUSY). DENIED/REFUSED are answers and block dispatch already.
UNANSWERED_LEASE_STATUSES = frozenset(
    {substrate_lease.UNLEASED, substrate_lease.OFF, substrate_lease.BUSY}
)


def fabric_required(env: Mapping[str, str] | None = None) -> bool:
    """True when ``SWARM_FABRIC_REQUIRED`` is set to a truthy value."""
    e = os.environ if env is None else env
    return (e.get(FABRIC_REQUIRED_ENV) or "").strip().lower() in _TRUTHY


@dataclass(frozen=True)
class FabricFinding:
    """One typed fabric finding: which surface, what happened, what it means.

    ``surface`` is ``"tee"`` or ``"lease"``; ``reason`` is a stable
    machine-readable token (``unacknowledged``, ``unanswered``,
    ``refused``, ``denied``, ``off``, ``busy``, ``unleased``);
    ``parked`` is True only in fabric-required mode.
    """

    surface: str
    reason: str
    detail: str
    parked: bool
    required: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "surface": self.surface,
            "reason": self.reason,
            "detail": self.detail,
            "parked": self.parked,
            "required": self.required,
            "action": "fabric.parked" if self.parked else "fabric.annotated",
        }


class FabricParked(SwarmError):
    """A fabric-required run parked on an unacknowledged / unanswered surface.

    Carries ``E-DEP`` (the fabric dependency did not answer) and the
    structured :class:`FabricFinding` in ``finding`` / ``details``.
    """

    def __init__(self, finding: FabricFinding) -> None:
        self.finding = finding
        super().__init__(
            ErrorCode.E_DEP,
            f"fabric-required run parked: {finding.surface} {finding.reason}: {finding.detail}",
            surface=finding.surface,
            reason=finding.reason,
            parked=True,
        )


@dataclass(frozen=True)
class TeeOutcome:
    """Result of offering one run-critical event through the gate."""

    acknowledged: bool
    parked: bool
    annotated: bool
    finding: FabricFinding | None = None


@dataclass(frozen=True)
class LeaseOutcome:
    """Result of requesting one lease through the gate."""

    claim: substrate_lease.Claim
    lease: substrate_lease.Lease | None
    parked: bool
    annotated: bool
    finding: FabricFinding | None = None

    @property
    def dispatch(self) -> bool:
        """Whether dispatch may proceed (never True when parked)."""
        return not self.parked and self.claim.dispatch


class FabricGate:
    """The fabric-required gate over the tee and lease surfaces for one run.

    ``required=None`` resolves the mode from the environment
    (:func:`fabric_required`); an explicit bool wins. ``tee_fn`` /
    ``claim_fn`` are injectable for tests and default to the real
    :func:`swarm.substrate_tee.tee` and
    :func:`swarm.substrate_lease.claim_node`.
    """

    def __init__(
        self,
        env: Mapping[str, str] | None = None,
        *,
        required: bool | None = None,
        root: str | Path | None = None,
        state_dir: str | Path | None = None,
        tee_fn: TeeFn | None = None,
        claim_fn: ClaimFn | None = None,
    ) -> None:
        self._env = env
        self.required = fabric_required(env) if required is None else bool(required)
        self._root = root
        self._state_dir = state_dir
        self._tee_fn = tee_fn
        self._claim_fn = claim_fn

    # -- record keeping ---------------------------------------------------

    def _settle(self, finding: FabricFinding, *, correlation_id: str | None, task_id: str | None) -> FabricFinding:
        """Emit the local finding record at a literal emit site; never raises, never teed itself."""
        try:
            if finding.parked:
                runlog.emit(
                    "fabric.parked",
                    finding.as_dict(),
                    source="fabric_mode",
                    correlation_id=correlation_id,
                    task_id=task_id,
                    root=self._root,
                    state_dir=self._state_dir,
                    tee=False,
                )
            elif finding.reason not in ("acknowledged", "held"):
                runlog.emit(
                    "fabric.annotated",
                    finding.as_dict(),
                    source="fabric_mode",
                    correlation_id=correlation_id,
                    task_id=task_id,
                    root=self._root,
                    state_dir=self._state_dir,
                    tee=False,
                )
        except Exception:  # noqa: BLE001 - the record must never mask the finding itself
            pass
        return finding

    # -- tee surface --------------------------------------------------------

    def tee_critical(self, record: Mapping[str, Any]) -> TeeOutcome:
        """Offer one run-critical runlog record to the tee, gated by mode.

        Acknowledged (tee returned True) proceeds in both modes.
        Unacknowledged parks a fabric-required run (typed finding,
        ``fabric.parked`` record) and annotates an ungated run
        (``fabric.annotated`` record). Never raises: callers that want
        the park as an exception use :meth:`require_tee`.
        """
        send = self._tee_fn if self._tee_fn is not None else substrate_tee.tee
        try:
            acknowledged = bool(send(record, self._root, env=self._env))
        except Exception:  # noqa: BLE001 - a foreign tee_fn may raise; that is still "not acknowledged"
            acknowledged = False
        corr = record.get("correlation_id") if isinstance(record.get("correlation_id"), str) else None
        task = record.get("task_id") if isinstance(record.get("task_id"), str) else None
        if acknowledged:
            return TeeOutcome(acknowledged=True, parked=False, annotated=False)
        if not substrate_client.enabled(self._env):
            reason = "off"
            detail = "substrate integration is off (no SUBSTRATE_URL / SUBSTRATE_DISABLED=1); the event was not teed"
        else:
            reason = "unacknowledged"
            detail = "the tee did not acknowledge the event (substrate down, unbound graph, or no token of its own)"
        finding = FabricFinding(
            surface="tee", reason=reason, detail=detail, parked=self.required, required=self.required
        )
        self._settle(finding, correlation_id=corr, task_id=task)
        return TeeOutcome(acknowledged=False, parked=finding.parked, annotated=not finding.parked, finding=finding)

    def require_tee(self, record: Mapping[str, Any]) -> TeeOutcome:
        """Like :meth:`tee_critical`, raising :class:`FabricParked` when a gated run parks."""
        outcome = self.tee_critical(record)
        if outcome.parked and outcome.finding is not None:
            raise FabricParked(outcome.finding)
        return outcome

    # -- lease surface ------------------------------------------------------

    def acquire_lease(
        self,
        agent_id: str,
        graph_id: str,
        node_id: str,
        *,
        ttl_s: int,
        workspace: str | Path | None = None,
    ) -> LeaseOutcome:
        """Request one lease through the gate.

        Held proceeds in both modes. DENIED / REFUSED are server answers
        that already block dispatch in every mode (returned, not parked
        by this gate — the claim itself carries the block). UNANSWERED
        statuses (UNLEASED / OFF / BUSY: no answer decided the claim)
        park a fabric-required run with a typed finding and annotate an
        ungated run, which then follows the historic fail-open dispatch
        semantics of the claim.
        """
        claim_fn = self._claim_fn if self._claim_fn is not None else substrate_lease.claim_node
        claim, lease = claim_fn(agent_id, graph_id, node_id, ttl_s=ttl_s, workspace=workspace, env=self._env)
        if claim.status == substrate_lease.HELD:
            return LeaseOutcome(claim=claim, lease=lease, parked=False, annotated=False)
        if claim.status in (substrate_lease.DENIED, substrate_lease.REFUSED):
            finding = FabricFinding(
                surface="lease",
                reason=claim.status,
                detail=claim.reason or f"lease {claim.status} by the substrate lease surface",
                parked=False,
                required=self.required,
            )
            self._settle(finding, correlation_id=None, task_id=node_id)
            return LeaseOutcome(claim=claim, lease=lease, parked=False, annotated=True, finding=finding)
        # Unanswered: no server decision stands behind this claim.
        finding = FabricFinding(
            surface="lease",
            reason=claim.status,
            detail=claim.reason or f"lease request unanswered (claim status {claim.status})",
            parked=self.required,
            required=self.required,
        )
        self._settle(finding, correlation_id=None, task_id=node_id)
        return LeaseOutcome(
            claim=claim, lease=lease, parked=finding.parked, annotated=not finding.parked, finding=finding
        )

    def require_lease(
        self,
        agent_id: str,
        graph_id: str,
        node_id: str,
        *,
        ttl_s: int,
        workspace: str | Path | None = None,
    ) -> LeaseOutcome:
        """Like :meth:`acquire_lease`, raising :class:`FabricParked` when a gated run parks."""
        outcome = self.acquire_lease(agent_id, graph_id, node_id, ttl_s=ttl_s, workspace=workspace)
        if outcome.parked and outcome.finding is not None:
            raise FabricParked(outcome.finding)
        return outcome
