"""U32: Realm foreign-dispatch receiver seam (agent-swarm side, repo slice)."""

from __future__ import annotations

import math
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from swarm import foreign_dispatch as fd  # noqa: E402
from swarm.errors import ErrorCode, SwarmError  # noqa: E402

NOW = 1_700_000_000.0
SECRET = "test-secret-for-realm-host"


class FixtureCapability:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, operation: str, payload: dict) -> dict:
        self.calls.append((operation, payload))
        payload["mutated_by_capability"] = True
        return {"echo_operation": operation, "keys": sorted(payload)}


def _make(capability, *, allowed=None, clock=None, **kw) -> fd.ForeignReceiver:
    allowed = {"realm-host": {"lane.attach", "checkpoint.pair"}} if allowed is None else allowed
    secrets = kw.pop("secrets", {src: SECRET for src in allowed})
    return fd.ForeignReceiver(allowed=allowed, capability=capability, secrets=secrets,
                             clock=(lambda: NOW) if clock is None else clock, **kw)


def _receiver(capability: FixtureCapability) -> fd.ForeignReceiver:
    return _make(capability)


def _envelope(**overrides) -> dict:
    env = {"source": "realm-host", "operation": "lane.attach",
           "payload": {"lane": "alpha", "replicas": 2}, "deadline": NOW + 60.0}
    env.update(overrides)
    try:
        env["signature"] = fd.receive_signature(SECRET, env["source"], env["operation"],
                                                env["payload"], env["deadline"])
    except Exception:
        env["signature"] = "0" * 64
    return env


def _assert_code(excinfo, code: ErrorCode) -> None:
    assert isinstance(excinfo.value, SwarmError)
    assert excinfo.value.code == code


def test_fixture_dispatch_succeeds_via_injected_capability():
    cap = FixtureCapability()
    env = _envelope()
    result = _receiver(cap).receive(env)
    assert result["status"] == "completed"
    assert result["source"] == "realm-host"
    assert result["operation"] == "lane.attach"
    assert result["result"]["echo_operation"] == "lane.attach"
    assert cap.calls == [("lane.attach", {"lane": "alpha", "replicas": 2, "mutated_by_capability": True})]
    assert env["payload"] == {"lane": "alpha", "replicas": 2}


def test_iso_deadline_and_future_number_deadline_accepted():
    cap = FixtureCapability()
    recv = _receiver(cap)
    assert recv.receive(_envelope(deadline="2023-11-14T22:14:20Z"))["status"] == "completed"
    assert len(cap.calls) == 1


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
    cap = FixtureCapability()
    with pytest.raises(fd.ForeignPolicyError):
        _receiver(cap).receive(_envelope(source="unknown-host", deadline=NOW - 1))
    assert cap.calls == []


def test_expired_deadline_refused_e_timeout_pre_dispatch():
    cap = FixtureCapability()
    with pytest.raises(fd.ForeignTimeoutError) as ei:
        _receiver(cap).receive(_envelope(deadline=NOW - 0.5))
    _assert_code(ei, ErrorCode.E_TIMEOUT)
    assert cap.calls == []


@pytest.mark.parametrize(
    "env",
    [
        None,
        "not-a-mapping",
        {"operation": "lane.attach", "payload": {}, "deadline": NOW + 1, "signature": "x"},
        _envelope(extra_authority="env:HOME"),
        {k: v for k, v in _envelope().items() if k != "signature"},
        _envelope(source=""),
        _envelope(source="   "),
        _envelope(operation=42),
        _envelope(payload=["not", "a", "mapping"]),
        _envelope(payload={"bad": {"nested": object()}}),
        _envelope(payload={"bad": math.inf}),
        _envelope(payload={1: "non-string key"}),
        _envelope(deadline="not-a-date"),
        _envelope(deadline=math.inf),
        _envelope(deadline=True),
    ],
)
def test_malformed_envelopes_refused_e_contract(env):
    cap = FixtureCapability()
    with pytest.raises(fd.ForeignEnvelopeError) as ei:
        _receiver(cap).receive(env)
    _assert_code(ei, ErrorCode.E_CONTRACT)
    assert cap.calls == []


def test_constructor_rejects_bad_allowlist_and_capability():
    cap = FixtureCapability()
    with pytest.raises(SwarmError) as ei:
        fd.ForeignReceiver(allowed={"": {"lane.attach"}}, capability=cap, clock=lambda: NOW)
    _assert_code(ei, ErrorCode.E_INPUT)
    with pytest.raises(SwarmError) as ei:
        fd.ForeignReceiver(allowed={"realm-host": "lane.attach"}, capability=cap, clock=lambda: NOW)
    _assert_code(ei, ErrorCode.E_INPUT)
    with pytest.raises(SwarmError) as ei:
        fd.ForeignReceiver(allowed={"realm-host": {"lane.attach"}}, capability="not-callable", clock=lambda: NOW)
    _assert_code(ei, ErrorCode.E_INPUT)


def test_allowlist_frozen_at_construction():
    cap = FixtureCapability()
    allowed: dict[str, set[str]] = {"realm-host": {"lane.attach"}}
    recv = _make(cap, allowed=allowed)
    allowed["realm-host"].add("lane.destroy")
    allowed["evil-host"] = {"lane.attach"}
    with pytest.raises(fd.ForeignPolicyError):
        recv.receive(_envelope(operation="lane.destroy"))
    with pytest.raises(fd.ForeignPolicyError):
        recv.receive(_envelope(source="evil-host"))
    assert cap.calls == []


def test_capability_fault_mapped_to_e_internal():
    def boom(operation: str, payload: dict) -> dict:
        raise RuntimeError("fixture fault")

    recv = _make(boom, allowed={"realm-host": {"lane.attach"}})
    with pytest.raises(SwarmError) as ei:
        recv.receive(_envelope())
    _assert_code(ei, ErrorCode.E_INTERNAL)


def test_deferred_realm_receiver_raises_typed_e_dep():
    with pytest.raises(fd.ForeignDeferredError) as ei:
        fd.DeferredRealmReceiver().receive(_envelope())
    _assert_code(ei, ErrorCode.E_DEP)
    assert "UNKNOWN-02" in str(ei.value)
    assert "DECISION-D10" in str(ei.value)


def test_clock_overflow_mapped_to_e_internal():
    cap = FixtureCapability()
    recv = _make(cap, allowed={"realm-host": {"lane.attach"}}, clock=lambda: 10 ** 400)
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

    recv = _make(cap, allowed={"realm-host": {"lane.attach"}})
    nested = _EvilMapping({"lane": "alpha"})
    env = _envelope(payload=_EvilMapping({"nested": nested, "flag": True}))
    assert recv.receive(env)["status"] == "completed"
    assert seen == {"type": dict, "nested_type": dict}
    assert nested._data == {"lane": "alpha"}


def test_long_running_capability_times_out_promptly():
    def slow(op, payload):
        time.sleep(0.3)
        return {"ok": True}

    recv = _make(slow, allowed={"realm-host": {"lane.attach"}}, clock=time.time)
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

    recv = _make(advancing, allowed={"realm-host": {"lane.attach"}}, clock=lambda: clock["now"])
    with pytest.raises(fd.ForeignTimeoutError):
        recv.receive(_envelope())


# ---- F1-F7 review findings (round 2) ----------------------------------------

def test_forged_source_claim_without_valid_signature_refused():
    cap = FixtureCapability()
    env = _envelope()
    env["signature"] = fd.receive_signature("attacker-key", env["source"], env["operation"],
                                            env["payload"], env["deadline"])
    with pytest.raises(fd.ForeignAuthError) as ei:
        _receiver(cap).receive(env)
    _assert_code(ei, ErrorCode.E_POLICY)
    assert cap.calls == []


def test_receiver_without_secrets_refused_at_construction():
    with pytest.raises(SwarmError) as ei:
        fd.ForeignReceiver(allowed={"realm-host": {"lane.attach"}}, capability=FixtureCapability(),
                          clock=lambda: NOW)
    _assert_code(ei, ErrorCode.E_INPUT)


def test_tampered_far_future_deadline_breaks_signature():
    cap = FixtureCapability()
    env = _envelope()
    env["deadline"] = NOW + 10_000_000.0
    with pytest.raises(fd.ForeignAuthError):
        _receiver(cap).receive(env)
    assert cap.calls == []


def test_validly_signed_deadline_beyond_horizon_refused():
    cap = FixtureCapability()
    with pytest.raises(fd.ForeignTimeoutError):
        _receiver(cap).receive(_envelope(deadline=NOW + fd.MAX_DEADLINE_HORIZON_S + 60.0))
    assert cap.calls == []


def test_deeply_nested_payload_refused_e_contract_not_recursion():
    cap = FixtureCapability()
    payload: dict = {}
    cur = payload
    for _ in range(200):
        cur["n"] = {}
        cur = cur["n"]
    with pytest.raises(fd.ForeignEnvelopeError) as ei:
        _receiver(cap).receive(_envelope(payload=payload))
    _assert_code(ei, ErrorCode.E_CONTRACT)
    assert cap.calls == []


def test_wide_and_huge_int_payloads_refused_e_contract():
    cap = FixtureCapability()
    wide = {"items": [0] * (fd.MAX_PAYLOAD_ELEMENTS + 1)}
    with pytest.raises(fd.ForeignEnvelopeError):
        _receiver(cap).receive(_envelope(payload=wide))
    with pytest.raises(fd.ForeignEnvelopeError):
        _receiver(cap).receive(_envelope(payload={"big": 1 << (fd.MAX_PAYLOAD_INT_BITS + 1)}))
    assert cap.calls == []


def test_capability_baseexception_propagates_not_completed():
    def exiting(op, payload):
        raise SystemExit(3)

    recv = _make(exiting, allowed={"realm-host": {"lane.attach"}})
    with pytest.raises(SystemExit):
        recv.receive(_envelope())


def test_falsey_callable_clock_is_used():
    class _FalseyClock:
        def __bool__(self):
            return False

        def __call__(self):
            return NOW

    cap = FixtureCapability()
    recv = _make(cap, clock=_FalseyClock())
    assert recv.receive(_envelope())["status"] == "completed"
    assert len(cap.calls) == 1


def test_require_json_like_removed():
    assert not hasattr(fd, "_require_json_like")


def test_timeout_sets_cancellation_and_blocks_racing_dispatch():
    stopped = threading.Event()
    started = threading.Event()
    fast = {"on": False}

    def coop(op, payload, cancel):
        started.set()
        while not cancel.is_set() and not fast["on"]:
            time.sleep(0.01)
        if cancel.is_set():
            stopped.set()
        return {"ok": True}

    recv = _make(coop, allowed={"realm-host": {"lane.attach"}}, clock=time.time)
    with pytest.raises(fd.ForeignTimeoutError):
        recv.receive(_envelope(deadline=time.time() + 0.05))
    assert started.wait(1.0)
    assert stopped.wait(1.0)
