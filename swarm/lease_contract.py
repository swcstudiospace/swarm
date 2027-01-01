"""Frozen lease-client contract (`swarm-lease-contract.v1`, Phase 7.2/7.3).

This module is the shipped client surface for substrate graph leases. It has
no substrate imports and reads no environment: a :data:`Transport` callable is
injected, which keeps the client testable without a network and fail-closed
when the transport is unreachable.

Contract semantics:

- **Acquire** -- ``graph_claim``; TTL is validated (``int``, ``bool`` rejected)
  and clamped to [:data:`MIN_TTL_S`, :data:`MAX_TTL_S`] before any transport
  call. A non-``int`` TTL raises :class:`LeaseError` ``E-INPUT`` before the
  transport is touched. Fail-closed: an unreachable transport raises
  ``E-DEP`` and ``acquire`` never returns a lease it did not obtain. A reply
  without a usable ``lease_id`` (including a ``not-holder`` refusal) raises
  ``E-CONTRACT``.
- **Renew** -- ``graph_heartbeat`` carrying the held ``lease_id``; a refusal
  raises ``E-CONTRACT``, an unreachable transport ``E-DEP``.
- **Release / complete fencing** -- ``graph_release`` / ``graph_complete``
  send the held ``lease_id``; a reply ``{ok: false, reason: 'not-holder'}``
  (or any ``ok: false`` refusal) raises ``E-CONTRACT``.
- **Takeover** -- only via a fresh ``acquire`` once the prior lease has
  expired or been released/completed; ``force`` is never sent.

Error codes are restricted to ``E-INPUT`` (caller input), ``E-DEP``
(transport/dependency unreachable) and ``E-CONTRACT`` (reply violates the
contract or the caller is not the holder).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .continuum import kernel

CONTRACT_VERSION = "swarm-lease-contract.v1"

MIN_TTL_S = 30
MAX_TTL_S = 86400
DEFAULT_TTL_S = 900

_ERROR_CODES = frozenset({"E-INPUT", "E-DEP", "E-CONTRACT"})

__all__ = [
    "CONTRACT_VERSION",
    "MIN_TTL_S",
    "MAX_TTL_S",
    "DEFAULT_TTL_S",
    "Lease",
    "LeaseClient",
    "LeaseError",
    "Transport",
]


class LeaseError(Exception):
    """Lease failure carrying a taxonomy ``code``: ``E-INPUT``, ``E-DEP`` or ``E-CONTRACT``.

    Canonical construction is ``LeaseError("E-INPUT", "message")``; the
    ``code=`` keyword form (``LeaseError("message", code="E-DEP")``) is also
    accepted so call sites cannot silently end up with a codeless error.
    """

    def __init__(self, code_or_message: str = "E-CONTRACT", message: str = "", **kw: Any) -> None:
        code_kw = kw.pop("code", None)
        if kw:
            raise TypeError(f"LeaseError: unexpected keyword arguments {sorted(kw)}")
        if code_kw is not None:
            resolved = str(code_kw)
            text = str(message) if message else ("" if code_or_message in _ERROR_CODES else str(code_or_message))
        elif code_or_message in _ERROR_CODES:
            resolved, text = str(code_or_message), str(message or "")
        elif message in _ERROR_CODES:
            resolved, text = str(message), str(code_or_message)
        else:
            resolved, text = "E-CONTRACT", str(code_or_message or message or "")
        if resolved not in _ERROR_CODES:
            raise ValueError(f"LeaseError: code must be one of {sorted(_ERROR_CODES)}, got {resolved!r}")
        self.code = resolved
        self.message = text
        super().__init__(f"{resolved}: {text}" if text else resolved)


# A transport performs one named lease operation (``graph_claim``,
# ``graph_heartbeat``, ``graph_release``, ``graph_complete``) with a payload
# dict and returns the server reply dict. It raises ``ConnectionError`` when
# the lease service is unreachable.
Transport = Callable[[str, dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class Lease:
    """One held lease. ``lease_id`` is the fencing token for every later call."""

    lease_id: str
    node_id: str
    session_id: str
    ttl_seconds: int


def _validate_ttl(ttl_seconds: int) -> int:
    """Return ``ttl_seconds`` clamped to [MIN_TTL_S, MAX_TTL_S].

    Only a real ``int`` is accepted (``bool`` is rejected despite being an
    ``int`` subclass); anything else is ``E-INPUT``. Callers invoke this
    before any transport call.
    """
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
        raise LeaseError("E-INPUT", f"ttl_seconds must be an int number of seconds, got {ttl_seconds!r}")
    return max(MIN_TTL_S, min(MAX_TTL_S, ttl_seconds))


def _reply_lease_id(reply: dict[str, Any]) -> Any:
    lease_id = reply.get("lease_id")
    if lease_id is None and isinstance(reply.get("lease"), dict):
        lease_id = reply["lease"].get("lease_id")
    return lease_id


def _reply_ttl(reply: dict[str, Any], fallback: int) -> int:
    lease = reply.get("lease")
    candidates: tuple[object, object] = (
        reply.get("ttl_seconds"),
        lease.get("ttl_seconds") if isinstance(lease, dict) else None,
    )
    return next((ttl for ttl in candidates if isinstance(ttl, int) and not isinstance(ttl, bool) and ttl > 0), fallback)


class LeaseClient:
    """Lease client bound to the frozen contract by an injected transport."""

    def __init__(self, transport: Transport) -> None:
        if not callable(transport):
            raise LeaseError("E-INPUT", f"transport must be callable, got {transport!r}")
        self._transport = transport

    # -- transport plumbing -------------------------------------------------

    def _call(self, op: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            reply = self._transport(op, payload)
        except ConnectionError as exc:
            # Fail closed for every operation, acquire above all: an
            # unreachable lease service never yields a lease or a success.
            raise LeaseError("E-DEP", f"{op}: transport unreachable: {exc}") from exc
        if not isinstance(reply, dict):
            raise LeaseError("E-CONTRACT", f"{op}: reply must be a dict, got {type(reply).__name__}")
        return reply

    @staticmethod
    def _check_accepted(op: str, reply: dict[str, Any]) -> None:
        """Raise ``E-CONTRACT`` when the server refused the operation."""
        refused = reply.get("ok") is False or reply.get("claimed") is False
        if not refused and op == "graph_release" and reply.get("released") is False:
            refused = True
        if not refused and op == "graph_complete" and reply.get("completed") is False:
            refused = True
        if refused:
            reason = str(reply.get("reason") or "not-holder")
            raise LeaseError("E-CONTRACT", f"{op}: refused ({reason})")

    @staticmethod
    def _require_lease(lease: Lease) -> Lease:
        if not isinstance(lease, Lease):
            raise LeaseError("E-INPUT", f"lease must be a Lease, got {lease!r}")
        if not isinstance(lease.lease_id, str) or not lease.lease_id:
            raise LeaseError("E-INPUT", "lease must carry a non-empty lease_id")
        return lease

    # -- the four operations --------------------------------------------------

    def acquire(self, node_id: str, session_id: str, ttl_seconds: int = DEFAULT_TTL_S) -> Lease:
        """Claim ``node_id`` for ``session_id``; return the granted lease.

        TTL validation/clamping happens before any transport call. Raises
        ``E-INPUT`` (bad TTL), ``E-DEP`` (unreachable; no lease is returned)
        or ``E-CONTRACT`` (refused, or granted without a ``lease_id``).
        """
        ttl = _validate_ttl(ttl_seconds)
        reply = self._call(
            "graph_claim",
            {"node_id": node_id, "session_id": session_id, "ttl_seconds": ttl},
        )
        self._check_accepted("graph_claim", reply)
        lease_id = _reply_lease_id(reply)
        if not isinstance(lease_id, str) or not lease_id:
            raise LeaseError("E-CONTRACT", "graph_claim: granted without a lease_id")
        return Lease(
            lease_id=lease_id,
            node_id=node_id,
            session_id=session_id,
            ttl_seconds=_reply_ttl(reply, ttl),
        )

    def renew(self, lease: Lease) -> Lease:
        """Heartbeat the held lease; return the (possibly re-granted) lease."""
        held = self._require_lease(lease)
        reply = self._call(
            "graph_heartbeat",
            {
                "lease_id": held.lease_id,
                "node_id": held.node_id,
                "session_id": held.session_id,
                "ttl_seconds": held.ttl_seconds,
            },
        )
        self._check_accepted("graph_heartbeat", reply)
        lease_id = _reply_lease_id(reply)
        return Lease(
            lease_id=lease_id if isinstance(lease_id, str) and lease_id else held.lease_id,
            node_id=held.node_id,
            session_id=held.session_id,
            ttl_seconds=_reply_ttl(reply, held.ttl_seconds),
        )

    def release(self, lease: Lease) -> None:
        """Release the held lease, fenced on its ``lease_id``."""
        held = self._require_lease(lease)
        reply = self._call(
            "graph_release",
            {"lease_id": held.lease_id, "node_id": held.node_id, "session_id": held.session_id},
        )
        self._check_accepted("graph_release", reply)

    def complete(self, lease: Lease) -> None:
        """Complete the held lease's node, fenced on its ``lease_id``."""
        held = self._require_lease(lease)
        reply = self._call(
            "graph_complete",
            {"lease_id": held.lease_id, "node_id": held.node_id, "session_id": held.session_id},
        )
        self._check_accepted("graph_complete", reply)

    # -- optional substrate factory ------------------------------------------

    @classmethod
    def from_substrate(cls) -> "LeaseClient":
        """Build a client wrapping ``swarm.substrate_lease`` when possible.

        Thin and guarded: the import is lazy, no environment is read, and any
        failure -- the module being unavailable, or it exposing no generic
        ``(op, payload) -> dict`` transport (its calls need per-agent
        credentials this contract deliberately does not read) -- raises
        ``LeaseError`` ``E-DEP``. Inject a :data:`Transport` instead for
        real use.
        """
        try:
            import importlib

            module = importlib.import_module("swarm.substrate_lease")
        except Exception as exc:  # ImportError and any import-time failure
            raise LeaseError("E-DEP", f"swarm.substrate_lease is not importable: {exc}") from exc

        def client_from(attr: str) -> LeaseClient | None:
            factory = getattr(module, attr, None)
            if callable(factory):
                try:
                    transport = factory() if attr != "transport" else factory
                except Exception as exc:
                    raise LeaseError("E-DEP", f"swarm.substrate_lease.{attr} failed: {exc}") from exc
                if callable(transport):
                    return cls(transport)
            return None

        if (client := kernel.first(client_from, ("transport_factory", "make_transport", "transport"))) is not None:
            return client
        raise LeaseError(
            "E-DEP",
            "swarm.substrate_lease exposes no generic (op, payload) -> dict transport; "
            "inject a Transport instead",
        )
