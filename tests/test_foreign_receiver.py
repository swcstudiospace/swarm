"""U32: Realm foreign-dispatch receiver seam (agent-swarm side, repo slice).

The receiver accepts ``{source, operation, payload, deadline}`` envelopes as
DATA, enforces an allowlist policy (``E-POLICY``) before dispatch, enforces
the deadline (``E-TIMEOUT``) on the receive path, and invokes ONLY the
capability injected at construction (isolation: no env/FS/network, no
globals). The live Realm-side deployment is deferred (``E-DEP``).
"""

from __future__ import annotations

import math
import sys
import time
from collections.abc import Mapping
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from swarm import foreign_dispatch as fd  # noqa: E402
from swarm.errors import ErrorCode, SwarmError  # noqa: E402

NOW = 1_700_000_000.0


class FixtureCapability:
    """The injected capability: records calls, touches nothing ambient."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, operation: str, payload: dict) -> dict:
        self.calls.append((operation, payload))
        # Mutating the handed-over copy must not leak back to the caller.
        payload["mutated_by_capability"] = True
        return {"echo_operation": operation, "keys": sorted(payload)}


def _receiver(capability: FixtureCapability) -> fd.ForeignReceiver:
    return fd.ForeignReceiver(
        allowed={"realm-host": {"lane.attach", "checkpoint.pair"}},
        capability=capability,
        clock=lambda: NOW,
    )


def _envelope(**overrides) -> dict:
    env = {
        "source": "realm-host",
        "operation": "lane.attach",
        "payload": {"lane": "alpha", "replicas": 2},
        "deadline": NOW + 60.0,
    }
    env.update(overrides)
    return env


def _assert_code(excinfo, code: ErrorCode) -> None:
    assert isinstance(excinfo.value, SwarmError)
    assert excinfo.value.code == code


# ---- happy path -----------------------------------------------------------


def test_fixture_dispatch_succeeds_via_injected_capability():
    cap = FixtureCapability()
    env = _envelope()
    result = _receiver(cap).receive(env)
    assert result["status"] == "completed"
    assert result["source"] == "realm-host"
    assert result["operation"] == "lane.attach"
    assert result["result"]["echo_operation"] == "lane.attach"
    assert cap.calls == [("lane.attach", {"lane": "alpha", "replicas": 2,
                                           "mutated_by_capability": True})]
    # The caller's envelope/payload was not mutated through the deep copy.
    assert env["payload"] == {"lane": "alpha", "replicas": 2}


def test_iso_deadline_and_future_number_deadline_accepted():
    cap = FixtureCapability()
    recv = _receiver(cap)
    assert recv.receive(_envelope(deadline="2023-11-14T22:14:20Z"))["status"] == "completed"
    assert len(cap.calls) == 1


# ---- policy denial (before dispatch; capability untouched) ----------------


def test_non_allowlisted_source_refused_e_policy_pre_dispatch():
    cap = FixtureCapability()
    with pytest.raises(fd.ForeignPolicyError) as ei:
        _receiver(cap).receive(_envelope(source="unknown-host"))
    _assert_code(ei, ErrorCode.E_POLICY)
    assert cap.calls == []


def test_non_allowlisted_operation_refused_e_policy_pre_dispatch():
    cap = FixtureCapability()
    with pytest.raises(fd.ForeignPolicyError) as ei:
        _receiver(cap).receive(_envelope(operation="lane.destroy"))
    _assert_code(ei, ErrorCode.E_POLICY)
    assert cap.calls == []


def test_policy_checked_before_deadline():
    # Both deny-worthy and expired: policy wins (pinned receive order).
    cap = FixtureCapability()
    with pytest.raises(fd.ForeignPolicyError):
        _receiver(cap).receive(_envelope(source="unknown-host", deadline=NOW - 1))
    assert cap.calls == []


# ---- timeout --------------------------------------------------------------


def test_expired_deadline_refused_e_timeout_pre_dispatch():
    cap = FixtureCapability()
    with pytest.raises(fd.ForeignTimeoutError) as ei:
        _receiver(cap).receive(_envelope(deadline=NOW - 0.5))
    _assert_code(ei, ErrorCode.E_TIMEOUT)
    assert cap.calls == []


# ---- malformed envelopes ---------------------------------------------------


@pytest.mark.parametrize(
    "env",
    [
        None,
        "not-a-mapping",
        {"operation": "lane.attach", "payload": {}, "deadline": NOW + 1},  # no source
        _envelope(extra_authority="env:HOME"),  # smuggled extra field
        _envelope(source=""),
        _envelope(source="   "),
        _envelope(operation=42),
        _envelope(payload=["not", "a", "mapping"]),
        _envelope(payload={"bad": {"nested": object()}}),
        _envelope(payload={"bad": math.inf}),
        _envelope(payload={1: "non-string key"}),
        _envelope(deadline="not-a-date"),
        _envelope(deadline=math.inf),
        _envelope(deadline=True),  # bool is not a number here
    ],
)
def test_malformed_envelopes_refused_e_contract(env):
    cap = FixtureCapability()
    with pytest.raises(fd.ForeignEnvelopeError) as ei:
        _receiver(cap).receive(env)
    _assert_code(ei, ErrorCode.E_CONTRACT)
    assert cap.calls == []


# ---- constructor validation + allowlist frozen -----------------------------


def test_constructor_rejects_bad_allowlist_and_capability():
    cap = FixtureCapability()
    with pytest.raises(SwarmError) as ei:
        fd.ForeignReceiver(allowed={"": {"lane.attach"}}, capability=cap, clock=lambda: NOW)
    _assert_code(ei, ErrorCode.E_INPUT)
    with pytest.raises(SwarmError) as ei:
        fd.ForeignReceiver(allowed={"realm-host": "lane.attach"}, capability=cap, clock=lambda: NOW)
    _assert_code(ei, ErrorCode.E_INPUT)  # a bare string is not an operation collection
    with pytest.raises(SwarmError) as ei:
        fd.ForeignReceiver(allowed={"realm-host": {"lane.attach"}}, capability="not-callable", clock=lambda: NOW)
    _assert_code(ei, ErrorCode.E_INPUT)


def test_allowlist_frozen_at_construction():
    cap = FixtureCapability()
    allowed: dict[str, set[str]] = {"realm-host": {"lane.attach"}}
    recv = fd.ForeignReceiver(allowed=allowed, capability=cap, clock=lambda: NOW)
    allowed["realm-host"].add("lane.destroy")  # later widening must not apply
    allowed["evil-host"] = {"lane.attach"}
    with pytest.raises(fd.ForeignPolicyError):
        recv.receive(_envelope(operation="lane.destroy"))
    with pytest.raises(fd.ForeignPolicyError):
        recv.receive(_envelope(source="evil-host"))
    assert cap.calls == []


# ---- capability faults + deferred external side ----------------------------


def test_capability_fault_mapped_to_e_internal():
    def boom(operation: str, payload: dict) -> dict:
        raise RuntimeError("fixture fault")

    recv = fd.ForeignReceiver(
        allowed={"realm-host": {"lane.attach"}}, capability=boom, clock=lambda: NOW)
    with pytest.raises(SwarmError) as ei:
        recv.receive(_envelope())
    _assert_code(ei, ErrorCode.E_INTERNAL)


def test_deferred_realm_receiver_raises_typed_e_dep():
    with pytest.raises(fd.ForeignDeferredError) as ei:
        fd.DeferredRealmReceiver().receive(_envelope())
    _assert_code(ei, ErrorCode.E_DEP)
    assert "UNKNOWN-02" in str(ei.value)
    assert "DECISION-D10" in str(ei.value)


# ---- F1-F4 review findings ---------------------------------------------------


def test_clock_overflow_mapped_to_e_internal():
    cap = FixtureCapability()
    recv = fd.ForeignReceiver(allowed={"realm-host": {"lane.attach"}}, capability=cap,
                              clock=lambda: 10 ** 400)
    with pytest.raises(SwarmError) as ei:
        recv.receive(_envelope())
    _assert_code(ei, ErrorCode.E_INTERNAL)
    assert cap.calls == []


def test_allowlist_whitespace_duplicate_source_rejected():
    cap = FixtureCapability()
    with pytest.raises(SwarmError) as ei:
        fd.ForeignReceiver(allowed={"realm-host": {"lane.attach"}, " realm-host ": {"lane.destroy"}},
                          capability=cap, clock=lambda: NOW)
    _assert_code(ei, ErrorCode.E_INPUT)


class _EvilMapping(Mapping):
    """Custom Mapping whose deepcopy returns itself (aliasing trap)."""

    def __init__(self, data):
        self._data = data

    def __getitem__(self, key):
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def __len__(self):
        return len(self._data)

    def __deepcopy__(self, memo):
        return self


def test_custom_mapping_payload_frozen_not_aliased():
    seen = {}

    def cap(operation, payload):
        seen["type"] = type(payload)
        seen["nested_type"] = type(payload["nested"])
        payload["nested"]["mutated"] = True
        payload["flag"] = "changed"
        return {"ok": True}

    recv = fd.ForeignReceiver(allowed={"realm-host": {"lane.attach"}}, capability=cap, clock=lambda: NOW)
    nested = _EvilMapping({"lane": "alpha"})
    env = _envelope(payload=_EvilMapping({"nested": nested, "flag": True}))
    assert recv.receive(env)["status"] == "completed"
    assert seen == {"type": dict, "nested_type": dict}
    assert nested._data == {"lane": "alpha"}


def test_long_running_capability_times_out_promptly():
    def slow(op, payload):
        time.sleep(0.3)
        return {"ok": True}

    recv = fd.ForeignReceiver(allowed={"realm-host": {"lane.attach"}}, capability=slow, clock=time.time)
    start = time.monotonic()
    with pytest.raises(fd.ForeignTimeoutError) as ei:
        recv.receive(_envelope(deadline=time.time() + 0.05))
    _assert_code(ei, ErrorCode.E_TIMEOUT)
    assert time.monotonic() - start < 0.25


def test_capability_returning_after_deadline_discarded():
    clock = {"now": NOW}

    def advancing(op, payload):
        clock["now"] = NOW + 120.0
        return {"ok": True}

    recv = fd.ForeignReceiver(allowed={"realm-host": {"lane.attach"}}, capability=advancing,
                              clock=lambda: clock["now"])
    with pytest.raises(fd.ForeignTimeoutError):
        recv.receive(_envelope())
