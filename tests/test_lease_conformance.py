"""Lease-client conformance suite for ``swarm-lease-contract.v1``.

To conform an external implementation, provide lease_client_factory and run: pytest tests/test_lease_conformance.py

Swap point: replace :func:`lease_client_factory` below with a factory that
builds the implementation under test from a ``transport`` callable
(``transport(op, payload) -> dict``, raising ``ConnectionError`` when the
lease service is unreachable). Every ``conformance_*`` case then runs
unchanged against that implementation. The shipped surface under test is
the client (``LeaseClient``), driven against the in-test reference server
from :func:`make_reference_server`; each case is also collected by pytest
through a ``test_*`` alias so the command above executes the whole suite.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from swarm.lease_contract import (
    DEFAULT_TTL_S,
    MAX_TTL_S,
    MIN_TTL_S,
    Lease,
    LeaseClient,
    LeaseError,
)


def lease_client_factory(transport) -> LeaseClient:
    """Build the client under test from a transport. Swap this to conform another implementation."""
    return LeaseClient(transport)


class _FakeClock:
    """Deterministic clock: time only moves when a case advances it."""

    def __init__(self, start: float = 1_000.0) -> None:
        self._now = float(start)

    def now(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        assert seconds >= 0
        self._now += float(seconds)


class ReferenceLeaseServer:
    """In-test reference implementation of the lease contract semantics.

    Holds ``node_id -> lease`` rows against a fake clock:

    - ``graph_claim`` grants exclusivity: a second claim while the node is
      held and unexpired is refused ``{ok: false, reason: 'not-holder'}``;
      expiry frees the node, so the next claim after expiry wins.
    - ``graph_heartbeat`` extends the holder's expiry, fenced on ``lease_id``.
    - ``graph_release`` / ``graph_complete`` require the matching ``lease_id``.
    - Setting ``down`` simulates an unreachable service: every call raises
      ``ConnectionError``.
    """

    def __init__(self) -> None:
        self.clock = _FakeClock()
        self.down = False
        self.calls: list[tuple[str, dict]] = []
        self._leases: dict[str, dict] = {}
        self._seq = 0

    # Test controls ---------------------------------------------------------

    def advance(self, seconds: float) -> None:
        self.clock.advance(seconds)

    def set_down(self, down: bool = True) -> None:
        self.down = down

    # Transport surface -------------------------------------------------------

    def transport(self, op: str, payload: dict) -> dict:
        if self.down:
            raise ConnectionError("reference server is down")
        self.calls.append((op, dict(payload)))
        handler = {
            "graph_claim": self._claim,
            "graph_heartbeat": self._heartbeat,
            "graph_release": self._release,
            "graph_complete": self._complete,
        }.get(op)
        if handler is None:
            return {"ok": False, "reason": "unknown-op"}
        return handler(payload)

    __call__ = transport

    # Internals ---------------------------------------------------------------

    def _live_lease(self, node_id: str) -> dict | None:
        lease = self._leases.get(node_id)
        if lease is not None and self.clock.now() >= lease["expires_at"]:
            del self._leases[node_id]  # expiry frees the node
            return None
        return lease

    def _find_by_lease_id(self, payload: dict) -> tuple[str | None, dict | None]:
        node_id = payload.get("node_id")
        if isinstance(node_id, str) and node_id in self._leases:
            return node_id, self._live_lease(node_id)
        for candidate, lease in list(self._leases.items()):
            if lease["lease_id"] == payload.get("lease_id"):
                return candidate, self._live_lease(candidate)
        return (node_id if isinstance(node_id, str) else None), None

    def _claim(self, payload: dict) -> dict:
        node_id = payload["node_id"]
        if self._live_lease(node_id) is not None:
            return {"ok": False, "claimed": False, "reason": "not-holder"}
        ttl = payload.get("ttl_seconds")
        ttl = ttl if isinstance(ttl, int) and not isinstance(ttl, bool) and ttl > 0 else DEFAULT_TTL_S
        self._seq += 1
        lease = {
            "lease_id": f"lease-{self._seq}",
            "node_id": node_id,
            "session_id": payload.get("session_id"),
            "ttl_seconds": ttl,
            "expires_at": self.clock.now() + ttl,
        }
        self._leases[node_id] = lease
        return {
            "ok": True,
            "claimed": True,
            "lease_id": lease["lease_id"],
            "node_id": node_id,
            "session_id": lease["session_id"],
            "ttl_seconds": ttl,
        }

    def _heartbeat(self, payload: dict) -> dict:
        node_id, lease = self._find_by_lease_id(payload)
        if lease is None or lease["lease_id"] != payload.get("lease_id"):
            return {"ok": False, "reason": "not-holder"}
        ttl = payload.get("ttl_seconds")
        ttl = ttl if isinstance(ttl, int) and not isinstance(ttl, bool) and ttl > 0 else lease["ttl_seconds"]
        lease["ttl_seconds"] = ttl
        lease["expires_at"] = self.clock.now() + ttl
        return {"ok": True, "lease_id": lease["lease_id"], "node_id": node_id, "ttl_seconds": ttl}

    def _settle(self, payload: dict, done_key: str) -> dict:
        node_id, lease = self._find_by_lease_id(payload)
        if lease is None or lease["lease_id"] != payload.get("lease_id"):
            return {"ok": False, "reason": "not-holder"}
        del self._leases[node_id]
        return {"ok": True, done_key: True, "lease_id": lease["lease_id"], "node_id": node_id}

    def _release(self, payload: dict) -> dict:
        return self._settle(payload, "released")

    def _complete(self, payload: dict) -> dict:
        return self._settle(payload, "completed")


def make_reference_server() -> ReferenceLeaseServer:
    """Return a fresh reference server; pass ``server.transport`` to ``lease_client_factory``."""
    return ReferenceLeaseServer()


# --- conformance cases -------------------------------------------------------


def _fresh():
    server = make_reference_server()
    return server, lease_client_factory(server.transport)


def _assert_lease_error(code: str, fn, *args, **kwargs) -> LeaseError:
    with pytest.raises(LeaseError) as excinfo:
        fn(*args, **kwargs)
    assert excinfo.value.code == code
    return excinfo.value


def conformance_acquire_grants():
    server, client = _fresh()
    lease = client.acquire("node-1", "session-a")
    assert isinstance(lease, Lease)
    assert lease.lease_id
    assert lease.node_id == "node-1"
    assert lease.session_id == "session-a"
    assert lease.ttl_seconds == DEFAULT_TTL_S
    assert server.calls[0][0] == "graph_claim"


def conformance_second_acquire_refused_while_held():
    _server, client = _fresh()
    contender = lease_client_factory(_server.transport)
    client.acquire("node-1", "session-a", ttl_seconds=60)
    _assert_lease_error("E-CONTRACT", contender.acquire, "node-1", "session-b", ttl_seconds=60)


def conformance_heartbeat_renews():
    server, client = _fresh()
    contender = lease_client_factory(server.transport)
    lease = client.acquire("node-1", "session-a", ttl_seconds=MIN_TTL_S)
    server.advance(MIN_TTL_S - 10)
    client.renew(lease)  # extends expiry to now + MIN_TTL_S
    server.advance(MIN_TTL_S - 10)  # past the original expiry, inside the renewed one
    _assert_lease_error("E-CONTRACT", contender.acquire, "node-1", "session-b", ttl_seconds=MIN_TTL_S)
    server.advance(11)  # past the renewed expiry
    contender.acquire("node-1", "session-b", ttl_seconds=MIN_TTL_S)


def conformance_expired_lease_frees_node():
    server, client = _fresh()
    contender = lease_client_factory(server.transport)
    client.acquire("node-1", "session-a", ttl_seconds=MIN_TTL_S)
    server.advance(MIN_TTL_S + 1)
    lease = contender.acquire("node-1", "session-b", ttl_seconds=MIN_TTL_S)
    assert lease.session_id == "session-b"


def conformance_takeover_after_expiry_exactly_once():
    server, client = _fresh()
    contenders = [lease_client_factory(server.transport), lease_client_factory(server.transport)]
    client.acquire("node-1", "session-holder", ttl_seconds=MIN_TTL_S)
    server.advance(MIN_TTL_S + 1)
    wins: list[Lease] = []
    for contender, session in zip(contenders, ("session-a", "session-b")):
        try:
            wins.append(contender.acquire("node-1", session, ttl_seconds=MIN_TTL_S))
        except LeaseError as exc:
            assert exc.code == "E-CONTRACT"
    assert len(wins) == 1  # exactly one takeover wins


def conformance_killed_holder_takeover():
    server, client = _fresh()
    contenders = [lease_client_factory(server.transport), lease_client_factory(server.transport)]
    client.acquire("node-1", "session-killed", ttl_seconds=MIN_TTL_S)
    # Holder is killed: no release, no heartbeat. The lease lapses on its own.
    server.advance(MIN_TTL_S + 60)
    wins: list[Lease] = []
    for contender, session in zip(contenders, ("session-a", "session-b")):
        try:
            wins.append(contender.acquire("node-1", session, ttl_seconds=MIN_TTL_S))
        except LeaseError as exc:
            assert exc.code == "E-CONTRACT"
    assert len(wins) == 1  # takeover succeeds exactly once


def conformance_release_fencing_wrong_id_refused():
    _server, client = _fresh()
    contender = lease_client_factory(_server.transport)
    lease = client.acquire("node-1", "session-a", ttl_seconds=60)
    forged = replace(lease, lease_id="lease-forged")
    _assert_lease_error("E-CONTRACT", client.release, forged)
    # The forged release did not free the node.
    _assert_lease_error("E-CONTRACT", contender.acquire, "node-1", "session-b", ttl_seconds=60)
    # The real holder can still release, after which the node is free.
    client.release(lease)
    contender.acquire("node-1", "session-b", ttl_seconds=60)


def conformance_complete_fencing():
    _server, client = _fresh()
    contender = lease_client_factory(_server.transport)
    lease = client.acquire("node-1", "session-a", ttl_seconds=60)
    forged = replace(lease, lease_id="lease-forged")
    _assert_lease_error("E-CONTRACT", client.complete, forged)
    # The forged completion did not free the node.
    _assert_lease_error("E-CONTRACT", contender.acquire, "node-1", "session-b", ttl_seconds=60)
    # The real holder can still complete, after which the node is free.
    client.complete(lease)
    contender.acquire("node-1", "session-b", ttl_seconds=60)


def conformance_unreachable_acquire_fails_closed():
    server, client = _fresh()
    server.set_down(True)
    # No lease is returned: acquire raises E-DEP instead (proven by raises).
    _assert_lease_error("E-DEP", client.acquire, "node-1", "session-a")


def conformance_ttl_validation():
    server = make_reference_server()
    calls: list[tuple[str, dict]] = []

    def counting_transport(op: str, payload: dict) -> dict:
        calls.append((op, dict(payload)))
        return server.transport(op, payload)

    client = lease_client_factory(counting_transport)
    for bad_ttl in ("900", 90.0, True, False, None):
        calls.clear()
        _assert_lease_error("E-INPUT", client.acquire, "node-1", "session-a", ttl_seconds=bad_ttl)
        assert calls == [], f"ttl {bad_ttl!r} must be rejected before any transport call"
    # Clamping: below the floor is granted at MIN_TTL_S, above the cap at MAX_TTL_S.
    low = client.acquire("node-low", "session-a", ttl_seconds=1)
    assert low.ttl_seconds == MIN_TTL_S
    high = client.acquire("node-high", "session-a", ttl_seconds=MAX_TTL_S + 1)
    assert high.ttl_seconds == MAX_TTL_S
    assert client.acquire("node-default", "session-a").ttl_seconds == DEFAULT_TTL_S


# Pytest collection aliases: pytest collects ``test_*`` functions, so each
# named conformance case is aliased to run under the documented command.
test_conformance_acquire_grants = conformance_acquire_grants
test_conformance_second_acquire_refused_while_held = conformance_second_acquire_refused_while_held
test_conformance_heartbeat_renews = conformance_heartbeat_renews
test_conformance_expired_lease_frees_node = conformance_expired_lease_frees_node
test_conformance_takeover_after_expiry_exactly_once = conformance_takeover_after_expiry_exactly_once
test_conformance_killed_holder_takeover = conformance_killed_holder_takeover
test_conformance_release_fencing_wrong_id_refused = conformance_release_fencing_wrong_id_refused
test_conformance_complete_fencing = conformance_complete_fencing
test_conformance_unreachable_acquire_fails_closed = conformance_unreachable_acquire_fails_closed
test_conformance_ttl_validation = conformance_ttl_validation
