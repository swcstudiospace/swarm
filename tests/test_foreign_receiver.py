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
    kw.setdefault("replay_store", {})
    kw.setdefault("allow_ephemeral_replay_store", True)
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
    err = excinfo.value if hasattr(excinfo, "value") else excinfo
    assert isinstance(err, SwarmError)
    assert err.code == code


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
    ],
)
def test_malformed_envelopes_refused_e_contract(env):
    # Malformed shape collapses to the generic pre-auth refusal (F-30):
    # a typed E-CONTRACT here would let a peer probe field rules pre-auth.
    cap = FixtureCapability()
    with pytest.raises(fd.ForeignAuthError) as ei:
        _receiver(cap).receive(env)
    _assert_code(ei, ErrorCode.E_POLICY)
    assert cap.calls == []


@pytest.mark.parametrize("deadline", ["not-a-date", math.inf, True])
def test_malformed_deadline_collapses_to_auth_error_pre_auth(deadline):
    cap = FixtureCapability()
    with pytest.raises(fd.ForeignAuthError):
        _receiver(cap).receive(_envelope(deadline=deadline))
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
    # Payload-bounds failures collapse to the generic pre-auth refusal.
    with pytest.raises(fd.ForeignAuthError):
        _receiver(cap).receive(_envelope(payload=payload))
    assert cap.calls == []


def test_wide_and_huge_int_payloads_refused_e_contract():
    cap = FixtureCapability()
    wide = {"items": [0] * (fd.MAX_PAYLOAD_ELEMENTS + 1)}
    with pytest.raises(fd.ForeignAuthError):
        _receiver(cap).receive(_envelope(payload=wide))
    with pytest.raises(fd.ForeignAuthError):
        _receiver(cap).receive(_envelope(payload={"big": 1 << (fd.MAX_PAYLOAD_INT_BITS + 1)}))
    # An int beyond int_max_str_digits must not crash str() in the pre-scan.
    with pytest.raises(fd.ForeignEnvelopeError):
        fd._check_payload_bounds({"big": 10 ** 5000})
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


# ---- Round-3 findings (F-1..F-6) -------------------------------------------

def test_uncooperative_timeout_blocks_next_until_worker_exits():
    release = threading.Event()
    entered = threading.Event()
    calls = {"n": 0}
    lock = threading.Lock()

    def stubborn(op, payload, cancel):  # ignores cancel entirely
        with lock:
            calls["n"] += 1
            first = calls["n"] == 1
        if first:
            entered.set()
            release.wait(5.0)
        return {"ok": True}

    recv = _make(stubborn, allowed={"realm-host": {"lane.attach"}}, clock=time.time)
    try:
        with pytest.raises(fd.ForeignTimeoutError):
            recv.receive(_envelope(deadline=time.time() + 0.05))
        assert entered.wait(1.0)
        # Still within grace: next dispatch refused E-CAPACITY, not raced.
        with pytest.raises(SwarmError) as ei:
            recv.receive(_envelope(deadline=time.time() + 5.0))
        _assert_code(ei, ErrorCode.E_CAPACITY)
        # After abandon_grace_s the live zombie is abandoned (bounded by
        # max_abandoned_workers): a different dispatch proceeds instead
        # of the receiver being bricked until the zombie exits.
        time.sleep(0.7)
        assert recv.receive(_envelope(deadline=time.time() + 5.0, payload={"lane": "other"}))["status"] == "completed"
        release.set()
        for _ in range(100):
            try:
                assert recv.receive(_envelope(deadline=time.time() + 5.0, payload={"lane": "recovered"}))["status"] == "completed"
                break
            except SwarmError as exc:
                _assert_code(exc, ErrorCode.E_CAPACITY)
                time.sleep(0.02)
        else:
            raise AssertionError("receiver never recovered after worker exit")
    finally:
        release.set()


def test_concurrent_receive_only_one_dispatches():
    barrier = threading.Barrier(3)
    release = threading.Event()
    state = {"inside": 0, "max_inside": 0}
    lock = threading.Lock()

    def cap(op, payload):
        with lock:
            state["inside"] += 1
            state["max_inside"] = max(state["max_inside"], state["inside"])
        release.wait(5.0)
        with lock:
            state["inside"] -= 1
        return {"ok": True}

    recv = _make(cap, allowed={"realm-host": {"lane.attach"}}, clock=time.time)
    outcomes: list = []

    def call():
        barrier.wait()
        try:
            outcomes.append(("ok", recv.receive(_envelope(deadline=time.time() + 10.0))))
        except SwarmError as exc:
            outcomes.append(("err", exc.code))

    threads = [threading.Thread(target=call, daemon=True) for _ in range(2)]
    for t in threads:
        t.start()
    barrier.wait()
    time.sleep(0.3)
    release.set()
    for t in threads:
        t.join(5.0)
    assert state["max_inside"] == 1
    assert sorted(k for k, _ in outcomes) == ["err", "ok"]
    assert ("err", ErrorCode.E_CAPACITY) in outcomes


def test_callable_class_instance_capability_receives_cancel():
    class Coop:
        def __init__(self):
            self.saw_cancel = threading.Event()

        def __call__(self, operation, payload, cancel):
            if cancel.wait(2.0):
                self.saw_cancel.set()
            return {"ok": True}

    cap = Coop()
    recv = _make(cap, allowed={"realm-host": {"lane.attach"}}, clock=time.time)
    with pytest.raises(fd.ForeignTimeoutError):
        recv.receive(_envelope(deadline=time.time() + 0.05))
    assert cap.saw_cancel.wait(1.0)


def test_varargs_and_partial_capabilities_receive_cancel():
    import functools

    saw: list = []

    def star(*args):
        saw.append(("star", args[2].wait(2.0)))
        return {"ok": True}

    recv = _make(star, allowed={"realm-host": {"lane.attach"}}, clock=time.time)
    with pytest.raises(fd.ForeignTimeoutError):
        recv.receive(_envelope(deadline=time.time() + 0.05))
    assert saw == [("star", True)]

    def with_ctx(ctx, operation, payload, cancel):
        saw.append((ctx, cancel.wait(2.0)))
        return {"ok": True}

    recv2 = _make(functools.partial(with_ctx, "ctx"), allowed={"realm-host": {"lane.attach"}},
                  clock=time.time)
    with pytest.raises(fd.ForeignTimeoutError):
        recv2.receive(_envelope(deadline=time.time() + 0.05))
    assert saw[-1] == ("ctx", True)


def test_deadline_canonicalisation_int_float_iso_equivalent():
    # One instant, three spellings -> one signature (pinned canonical form).
    sig_int = fd.receive_signature(SECRET, "realm-host", "lane.attach",
                                   {"lane": "alpha", "replicas": 2}, int(NOW) + 60)
    sig_float = fd.receive_signature(SECRET, "realm-host", "lane.attach",
                                     {"lane": "alpha", "replicas": 2}, NOW + 60.0)
    sig_iso = fd.receive_signature(SECRET, "realm-host", "lane.attach",
                                   {"lane": "alpha", "replicas": 2}, "2023-11-14T22:14:20Z")
    assert sig_int == sig_float == sig_iso
    # Cross-check through the receiver in both directions.
    cap = FixtureCapability()
    recv = _receiver(cap)
    env = _envelope(deadline=NOW + 60.0)
    env["signature"] = sig_int
    assert recv.receive(env)["status"] == "completed"
    env2 = _envelope(deadline=int(NOW) + 60)
    env2["signature"] = sig_float
    # Same canonical signature: single-use replay protection refuses a
    # second dispatch on this receiver; a fresh receiver accepts it.
    with pytest.raises(fd.ForeignAuthError):
        recv.receive(env2)
    assert _receiver(cap).receive(env2)["status"] == "completed"
    assert len(cap.calls) == 2


def test_external_manual_int_deadline_signature_verifies():
    # Wire protocol pinned without the helper: sorted-keys JSON, int deadline.
    import hashlib
    import hmac
    import json as _json

    cap = FixtureCapability()
    recv = _receiver(cap)
    payload = {"lane": "alpha", "replicas": 2}
    message = _json.dumps({"source": "realm-host", "operation": "lane.attach",
                           "payload": payload, "deadline": int(NOW) + 60},
                          sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    sig = hmac.new(SECRET.encode(), message, hashlib.sha256).hexdigest()
    env = {"source": "realm-host", "operation": "lane.attach", "payload": payload,
           "deadline": NOW + 60.0, "signature": sig}  # float on the wire, int signed
    assert recv.receive(env)["status"] == "completed"


def test_unknown_source_refused_before_payload_freeze():
    # Payload that would fail the freeze bounds is never frozen for an
    # unknown source: auth refusal comes first (F-3 deferral).
    cap = FixtureCapability()
    env = _envelope(source="unknown-host",
                    payload={"big": 1 << (fd.MAX_PAYLOAD_INT_BITS + 1)})
    with pytest.raises(fd.ForeignAuthError):
        _receiver(cap).receive(env)
    assert cap.calls == []


def test_aliased_huge_string_payload_refused_by_aggregate_budget():
    cap = FixtureCapability()
    shared = "x" * 100_000
    env = _envelope(payload={f"k{i}": shared for i in range(9_999)})
    with pytest.raises(fd.ForeignAuthError):
        _receiver(cap).receive(env)
    assert cap.calls == []


def test_lone_surrogate_refused_typed_not_unicode_crash():
    cap = FixtureCapability()
    for payload in ({"bad": "\ud800"}, {"\ud800": 1}, {"bad": ["ok", "\udfff"]}):
        env = _envelope(payload=payload)
        env["signature"] = "0" * 64
        # Freeze-invalid payloads collapse to the generic pre-auth refusal.
        with pytest.raises(fd.ForeignAuthError):
            _receiver(cap).receive(env)
    env = _envelope()
    env["signature"] = "\ud800"
    with pytest.raises(fd.ForeignAuthError):
        _receiver(cap).receive(env)
    assert cap.calls == []


def test_large_int_deadline_beyond_float53_verifies_then_horizon_refused():
    import hashlib
    import hmac
    import json as _json

    cap = FixtureCapability()
    recv = _receiver(cap)
    payload = {"lane": "alpha", "replicas": 2}
    deadline = (1 << 53) + 12345
    message = _json.dumps({"source": "realm-host", "operation": "lane.attach",
                           "payload": payload, "deadline": deadline},
                          sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    sig = hmac.new(SECRET.encode(), message, hashlib.sha256).hexdigest()
    env = {"source": "realm-host", "operation": "lane.attach", "payload": payload,
           "deadline": deadline, "signature": sig}
    with pytest.raises(fd.ForeignTimeoutError):
        recv.receive(env)
    assert cap.calls == []


# ---- Round-4 findings (F-20..F-24) ------------------------------------------

def test_huge_int_deadline_typed_not_valueerror():
    cap = FixtureCapability()
    with pytest.raises(fd.ForeignEnvelopeError):
        fd.receive_signature(SECRET, "realm-host", "lane.attach", {"a": 1}, 10 ** 5000)
    env = _envelope()
    env["deadline"] = 10 ** 5000
    with pytest.raises(fd.ForeignAuthError):
        _receiver(cap).receive(env)
    assert cap.calls == []


def test_preauth_failures_collapse_to_one_refusal():
    cap = FixtureCapability()
    recv = _receiver(cap)
    refusals = []
    for env in (
        _envelope(source="unknown-host"),
        _envelope(operation="lane.destroy"),
        _envelope(payload={"bad": object()}),
        _envelope(payload={"bad": math.inf}),
        _envelope(payload={1: "non-string key"}),
        _envelope(deadline="not-a-date"),
    ):
        with pytest.raises(fd.ForeignAuthError) as ei:
            recv.receive(env)
        refusals.append((type(ei.value), ei.value.code, str(ei.value)))
    assert len(set(refusals)) == 1, refusals
    assert cap.calls == []


def test_wide_payload_bounds_aborts_at_cap():
    with pytest.raises(fd.ForeignEnvelopeError):
        fd._check_payload_bounds({"x": [None] * 1_000_000})
    with pytest.raises(fd.ForeignEnvelopeError):
        fd._check_payload_bounds({f"k{i}": i for i in range(100_000)})


def test_clock_failure_in_final_fallback_does_not_brick_receiver():
    calls = {"n": 0}

    def flaky_clock():
        calls["n"] += 1
        if calls["n"] in (2, 3):  # worker finished_at try + caller fallback
            raise RuntimeError("clock boom")
        return NOW

    def cap(op, payload):
        return {"ok": True}

    recv = _make(cap, allowed={"realm-host": {"lane.attach"}}, clock=flaky_clock)
    with pytest.raises(RuntimeError):
        recv.receive(_envelope(payload={"lane": "alpha", "replicas": 2}))
    # Admission was cleaned up: a fresh dispatch succeeds (clock now stable).
    assert recv.receive(_envelope(payload={"lane": "beta", "replicas": 1}))["status"] == "completed"


# ---- Round-5 findings (F-29..F-33) ------------------------------------------

def test_huge_int_identity_and_field_names_typed_not_valueerror():
    cap = FixtureCapability()
    recv = _receiver(cap)
    for field in ("source", "operation", "signature"):
        env = _envelope()
        env[field] = 10 ** 5000
        with pytest.raises(fd.ForeignAuthError):
            recv.receive(env)
        with pytest.raises(fd.ForeignEnvelopeError):
            fd._validate_receive_envelope(env)
    env = _envelope()
    env[10 ** 5000] = "x"  # non-string, beyond int_max_str_digits field name
    with pytest.raises(fd.ForeignAuthError):
        recv.receive(env)
    with pytest.raises(fd.ForeignEnvelopeError):
        fd._validate_receive_envelope(env)
    assert cap.calls == []


def test_shared_replay_store_blocks_replay_to_fresh_instance():
    cap = FixtureCapability()
    store: dict = {}
    env = _envelope()
    assert _make(cap, replay_store=store).receive(env)["status"] == "completed"
    with pytest.raises(fd.ForeignAuthError):
        _make(cap, replay_store=store).receive(env)
    assert len(cap.calls) == 1


def test_positional_arity_stops_at_varargs_in_exotic_signature():
    import inspect

    def exotic(op, *args):
        pass

    exotic.__signature__ = inspect.Signature([
        inspect.Parameter("op", inspect.Parameter.POSITIONAL_OR_KEYWORD),
        inspect.Parameter("args", inspect.Parameter.VAR_POSITIONAL),
        inspect.Parameter("payload", inspect.Parameter.POSITIONAL_OR_KEYWORD),
        inspect.Parameter("cancel", inspect.Parameter.POSITIONAL_OR_KEYWORD),
        inspect.Parameter("key", inspect.Parameter.POSITIONAL_OR_KEYWORD),
    ])
    assert fd._positional_arity(exotic) == (1, True)
    assert fd._accepts_cancel_argument(exotic)  # varargs counts for the 3rd argument
    assert not fd._accepts_idempotency_argument(exotic)  # never for the 4th


def test_four_arg_capability_receives_idempotency_key():
    seen: dict = {}

    def cap4(op, payload, cancel, idempotency_key):
        seen["key"] = idempotency_key
        return {"ok": True}

    recv = _make(cap4, allowed={"realm-host": {"lane.attach"}})
    env = _envelope()
    assert recv.receive(env)["status"] == "completed"
    # Stable logical key (F-70), not the deadline-bound signature.
    assert seen["key"] == fd._idempotency_key_for(
        env["source"], env["operation"],
        fd._freeze_json_like(env["payload"], "payload"))
    assert seen["key"] != env["signature"]


# ---- Round-6 findings (F-54..F-57) ------------------------------------------

def test_replay_refusal_does_not_consume_abandon_slot():
    release = threading.Event()
    calls = {"n": 0}
    lock = threading.Lock()

    def cap(op, payload, cancel):
        with lock:
            calls["n"] += 1
            n = calls["n"]
        if n == 2:
            release.wait(5.0)
        return {"ok": True}

    recv = _make(cap, allowed={"realm-host": {"lane.attach"}}, clock=time.time)
    try:
        first = _envelope(payload={"lane": "a"}, deadline=time.time() + 30.0)
        assert recv.receive(first)["status"] == "completed"
        with pytest.raises(fd.ForeignTimeoutError):
            recv.receive(_envelope(payload={"lane": "b"}, deadline=time.time() + 0.05))
        time.sleep(0.7)  # past abandon grace, `first` signature still future-dated
        with pytest.raises(fd.ForeignAuthError):
            recv.receive(first)
        fresh = _envelope(payload={"lane": "c"}, deadline=time.time() + 30.0)
        # Replay refusal above must not consume the abandon slot: past
        # grace the zombie is abandoned (bounded) and fresh proceeds,
        # matching test_uncooperative_timeout_blocks_next_until_worker_exits.
        assert recv.receive(fresh)["status"] == "completed"
        release.set()
        assert recv.receive(_envelope(payload={"lane": "recovered"}, deadline=time.time() + 30.0))["status"] == "completed"
    finally:
        release.set()


def test_receiver_without_replay_store_refused_at_construction():
    with pytest.raises(SwarmError) as ei:
        fd.ForeignReceiver(allowed={"realm-host": {"lane.attach"}},
                          capability=FixtureCapability(), secrets={"realm-host": SECRET},
                          clock=lambda: NOW)
    _assert_code(ei, ErrorCode.E_INPUT)


def test_receive_docstring_does_not_promise_single_slot_after_abandon():
    doc = fd.ForeignReceiver.receive.__doc__ or ""
    assert "cannot race later dispatches" not in doc
    assert "abandon_grace_s" in doc


def test_unknown_source_skips_payload_freeze(monkeypatch):
    freezes = {"n": 0}
    real = fd._freeze_json_like

    def counting(*args, **kwargs):
        if len(args) < 3 or args[2] == 0:
            freezes["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(fd, "_freeze_json_like", counting)
    cap = FixtureCapability()
    with pytest.raises(fd.ForeignAuthError):
        _receiver(cap).receive(_envelope(source="unknown-host",
                                         payload={"big": "x" * 100_000,
                                                  "items": list(range(9_000))}))
    assert freezes["n"] >= 1  # dummy freeze: no pair-validity timing oracle (F-71)
    assert cap.calls == []


def test_bad_signature_burst_degrades_to_cheap_refusals(monkeypatch):
    freezes = {"n": 0}
    real = fd._freeze_json_like

    def counting(*args, **kwargs):
        if len(args) < 3 or args[2] == 0:
            freezes["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(fd, "_freeze_json_like", counting)
    cap = FixtureCapability()
    recv = _receiver(cap)
    env = _envelope()
    env["signature"] = "0" * 64
    freezes["n"] = 0  # ignore fixture signing; count receive-path freezes only
    for _ in range(40):
        with pytest.raises(fd.ForeignAuthError):
            recv.receive(dict(env))
    # Uniform work: token state is not timing-visible, so every
    # refusal runs the full freeze (no cheap token-empty path).
    assert freezes["n"] == 40
    assert cap.calls == []


def test_anonymous_bad_signature_flood_does_not_starve_legit_envelope():
    cap = FixtureCapability()
    recv = _receiver(cap)
    bad = _envelope()
    bad["signature"] = "0" * 64
    for _ in range(40):
        with pytest.raises(fd.ForeignAuthError):
            recv.receive(dict(bad))  # caller=None: per-pair bucket must not gate
    assert recv.receive(_envelope())["status"] == "completed"
    assert len(cap.calls) == 1


def test_constructor_huge_int_inputs_raise_e_input_not_overflow_or_valueerror():
    cap = FixtureCapability()
    huge = 10 ** 5000
    base = {"allowed": {"realm-host": {"lane.attach"}}, "capability": cap,
            "secrets": {"realm-host": SECRET}, "clock": lambda: NOW,
            "replay_store": {}, "allow_ephemeral_replay_store": True}
    for override in (
        {"max_deadline_s": huge},
        {"abandon_grace_s": huge},
        {"allowed": {huge: {"lane.attach"}}},
        {"allowed": {"realm-host": huge}},
        {"allowed": {"realm-host": {huge}}},
    ):
        with pytest.raises(SwarmError) as ei:
            fd.ForeignReceiver(**{**base, **override})
        _assert_code(ei, ErrorCode.E_INPUT)


def test_timed_out_keys_expire_and_are_pruned_at_admission():
    now = [NOW]
    calls = {"n": 0}

    def fault_once(op, payload):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("fault")
        return {"ok": True}

    recv = _make(fault_once, allowed={"realm-host": {"lane.attach"}},
                 clock=lambda: now[0], max_deadline_s=10.0)
    with pytest.raises(SwarmError) as ei:
        recv.receive(_envelope(payload={"lane": "a"}, deadline=NOW + 5.0))
    _assert_code(ei, ErrorCode.E_INTERNAL)
    assert len(recv._timed_out_keys) == 1
    # Before expiry (NOW+5+10) a fresh-deadline retry is refused.
    with pytest.raises(SwarmError) as ei:
        recv.receive(_envelope(payload={"lane": "a"}, deadline=NOW + 6.0))
    _assert_code(ei, ErrorCode.E_CAPACITY)
    now[0] = NOW + 20.0  # past stored expiry: pruned, retry admitted
    assert recv.receive(_envelope(payload={"lane": "a"}, deadline=now[0] + 5.0))["status"] == "completed"
    assert recv._timed_out_keys == {}


# ---- Round-7 finding (F-61) ------------------------------------------------

def test_replay_store_prune_scan_is_amortized_not_per_admission():
    class CountingStore(dict):
        scans = 0

        def items(self):  # noqa: D102 - counts full-store prune scans
            self.scans += 1
            return super().items()

    store = CountingStore()
    cap = FixtureCapability()
    recv = _make(cap, replay_store=store)
    assert recv.receive(_envelope(payload={"lane": "a"}))["status"] == "completed"
    store.scans = 0
    # Earliest retained deadline (NOW+60) not yet reached: no full scan.
    assert recv.receive(_envelope(payload={"lane": "b"}))["status"] == "completed"
    assert store.scans == 0
    assert len(cap.calls) == 2


def test_replay_store_capacity_refuses_fail_closed_and_prune_frees_capacity():
    now = [NOW]
    store: dict = {}
    cap = FixtureCapability()
    recv = _make(cap, replay_store=store, clock=lambda: now[0], max_replay_entries=2)
    first = _envelope(payload={"lane": "a"}, deadline=NOW + 60.0)
    assert recv.receive(first)["status"] == "completed"
    assert recv.receive(_envelope(payload={"lane": "b"}, deadline=NOW + 60.0))["status"] == "completed"
    third = _envelope(payload={"lane": "c"}, deadline=NOW + 3600.0)
    with pytest.raises(SwarmError) as ei:
        recv.receive(third)
    _assert_code(ei, ErrorCode.E_CAPACITY)
    assert len(cap.calls) == 2 and len(store) == 2  # not consumed, nothing evicted
    with pytest.raises(fd.ForeignAuthError):
        recv.receive(first)  # live entry still blocks replay
    now[0] = NOW + 120.0  # retained deadlines pass: prune frees capacity
    assert recv.receive(third)["status"] == "completed"
    assert len(cap.calls) == 3


# ---- Round-8 findings (F-66..F-68, F-70) ------------------------------------

def test_expired_valid_envelope_burst_burns_preauth_tokens(monkeypatch):
    freezes = {"n": 0}
    real = fd._freeze_json_like

    def counting(*args, **kwargs):
        if len(args) < 3 or args[2] == 0:
            freezes["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(fd, "_freeze_json_like", counting)
    cap = FixtureCapability()
    recv = _receiver(cap)
    env = _envelope(deadline=NOW - 0.5)  # validly signed but expired
    freezes["n"] = 0  # ignore fixture signing; count receive-path freezes only
    for _ in range(40):
        with pytest.raises(SwarmError):
            recv.receive(dict(env))
    assert freezes["n"] == 40  # uniform verification work on every refusal
    assert cap.calls == []


def test_preauth_flood_of_one_pair_does_not_starve_other_pair():
    cap = FixtureCapability()
    recv = _receiver(cap)
    bad = _envelope()
    bad["signature"] = "0" * 64
    for _ in range(20):
        with pytest.raises(fd.ForeignAuthError):
            recv.receive(dict(bad), caller="flood-caller")
    # Flooding caller's bucket drained; a different caller is untouched.
    assert recv.receive(_envelope(operation="checkpoint.pair"), caller="good-caller")["status"] == "completed"


def test_concurrent_shared_store_same_envelope_executes_once():
    store: dict = {}
    calls = {"n": 0}
    lock = threading.Lock()

    def cap(op, payload):
        with lock:
            calls["n"] += 1
        time.sleep(0.2)
        return {"ok": True}

    env = _envelope(deadline=time.time() + 10.0)
    receivers = [_make(cap, allowed={"realm-host": {"lane.attach"}},
                       clock=time.time, replay_store=store) for _ in range(2)]
    barrier = threading.Barrier(3)
    outcomes: list = []

    def call(recv):
        barrier.wait()
        try:
            outcomes.append(("ok", recv.receive(dict(env))))
        except SwarmError as exc:
            outcomes.append(("err", exc.code))

    threads = [threading.Thread(target=call, args=(r,), daemon=True) for r in receivers]
    for t in threads:
        t.start()
    barrier.wait()
    for t in threads:
        t.join(5.0)
    assert calls["n"] == 1  # cross-instance single-use under shared lock (F-66)
    assert sorted(k for k, _ in outcomes) == ["err", "ok"]


def test_fresh_deadline_retry_presents_same_idempotency_key():
    keys: list = []

    def cap4(op, payload, cancel, idempotency_key):
        keys.append(idempotency_key)
        return {"ok": True}

    recv = _make(cap4, allowed={"realm-host": {"lane.attach"}})
    assert recv.receive(_envelope(payload={"lane": "a"}, deadline=NOW + 60.0))["status"] == "completed"
    assert recv.receive(_envelope(payload={"lane": "a"}, deadline=NOW + 120.0))["status"] == "completed"
    assert keys[0] == keys[1]  # stable logical key across deadlines (F-70)


def test_durable_replay_store_setitem_upserts_and_mapping_ops(tmp_path):
    path = tmp_path / "replay.sqlite3"
    store = fd.DurableReplayStore(path)
    try:
        store["sig-a"] = 100.0
        assert store["sig-a"] == 100.0 and "sig-a" in store and len(store) == 1
        store["sig-a"] = 200.0  # assignment must update, not silently no-op via claim()
        assert store["sig-a"] == 200.0
        assert store.claim("sig-a", 300.0) is False  # receiver admission stays insert-only
        assert store["sig-a"] == 200.0
        assert store.pop("sig-a") == 200.0 and "sig-a" not in store
        assert store.pop("sig-a", None) is None
        store["sig-b"] = 50.0
        del store["sig-b"]
        with pytest.raises(KeyError):
            del store["sig-b"]
        with pytest.raises(KeyError):
            store["sig-b"]
    finally:
        store.close()
    reopened = fd.DurableReplayStore(path)  # prior state visible across instances
    try:
        store2_sig = "sig-c"
        reopened[store2_sig] = 123.0
        assert reopened.items() == [(store2_sig, 123.0)]
    finally:
        reopened.close()
    again = fd.DurableReplayStore(path)
    try:
        assert again["sig-c"] == 123.0
    finally:
        again.close()


def test_non_ascii_signature_refused_auth_not_typeerror():
    cap = FixtureCapability()
    recv = _receiver(cap)
    env = _envelope()
    env["signature"] = "é" * 64
    with pytest.raises(fd.ForeignAuthError):
        recv.receive(env)
    malformed = {"source": "realm-host", "signature": "é" * 64}
    with pytest.raises(fd.ForeignAuthError):
        recv.receive(malformed)
    assert cap.calls == []


def test_claim_capacity_refusal_leaves_signature_and_receiver_recoverable():
    class FlakyStore(dict):
        fail_next = False

        def claim(self, signature, deadline, max_entries=None):
            if self.fail_next:
                self.fail_next = False
                raise SwarmError(ErrorCode.E_CAPACITY, "cross-process claim at capacity")
            if signature in self:
                return False
            self[signature] = float(deadline)
            return True

    release = threading.Event()
    entered = threading.Event()
    calls = {"n": 0}
    lock = threading.Lock()

    def stubborn(op, payload, cancel):
        with lock:
            calls["n"] += 1
            first = calls["n"] == 1
        if first:
            entered.set()
            release.wait(5.0)
        return {"ok": True}

    store = FlakyStore()
    recv = _make(stubborn, allowed={"realm-host": {"lane.attach"}}, clock=time.time, replay_store=store)
    try:
        with pytest.raises(fd.ForeignTimeoutError):
            recv.receive(_envelope(deadline=time.time() + 0.05))
        assert entered.wait(1.0)
        fresh = _envelope(payload={"lane": "fresh"}, deadline=time.time() + 30.0)
        with pytest.raises(SwarmError) as ei:  # live zombie: refused before claim
            recv.receive(fresh)
        _assert_code(ei.value, ErrorCode.E_CAPACITY)
        assert not store.fail_next  # live-worker refusal precedes claim()
        release.set()
        store.fail_next = True  # next real claim fails cross-process style
        for _ in range(100):
            try:
                recv.receive(fresh)
                break
            except SwarmError as exc:
                if exc.code != ErrorCode.E_CAPACITY:
                    raise
                time.sleep(0.02)
        else:
            raise AssertionError("receiver never recovered after claim capacity refusal")
        assert fresh["signature"] in store
    finally:
        release.set()


def test_anonymous_bad_sig_flood_of_one_pair_does_not_starve_other_pair():
    cap = FixtureCapability()
    recv = _receiver(cap)
    bad = _envelope()
    bad["signature"] = "0" * 64
    for _ in range(40):
        with pytest.raises(fd.ForeignAuthError):
            recv.receive(dict(bad))
    assert recv.receive(_envelope(operation="checkpoint.pair"))["status"] == "completed"


def test_two_arg_timeout_retry_same_logical_dispatch_refused_at_most_once():
    calls = {"n": 0}

    def slow_commit(op, payload):
        calls["n"] += 1
        time.sleep(0.25)
        return {"ok": True}

    recv = _make(slow_commit, allowed={"realm-host": {"lane.attach"}}, clock=time.time)
    with pytest.raises(fd.ForeignTimeoutError):
        recv.receive(_envelope(payload={"lane": "a"}, deadline=time.time() + 0.05))
    time.sleep(0.4)  # zombie exited having possibly committed
    with pytest.raises(SwarmError) as ei:
        recv.receive(_envelope(payload={"lane": "a"}, deadline=time.time() + 30.0))
    _assert_code(ei.value, ErrorCode.E_CAPACITY)
    assert calls["n"] == 1


def test_non_ascii_huge_malformed_signature_refused_auth_not_typeerror():
    cap = FixtureCapability()
    recv = _receiver(cap)
    malformed = {"source": "realm-host", "operation": "lane.attach",
                 "payload": {}, "deadline": NOW + 1, "signature": "é" * 5000}
    with pytest.raises(fd.ForeignAuthError):
        recv.receive(malformed)
    assert cap.calls == []
