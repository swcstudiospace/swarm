"""U20: differential oracle vectors for the whole ``swarm._native`` surface.

The export list is derived from ``scripts/_gen_native_stub.py``
(``EXPORTED_NAMES`` — loaded by file path, reused not duplicated); the spec
table below is keyed by export name and ``build_vectors`` walks the derived
list, so a new export with no spec shows up as a named coverage gap instead
of being silently skipped. Each export gets representative valid and invalid
steps whose expectations are the Python-oracle outcomes pinned from the
``swarm/_native.pyi`` contracts (arithmetic checked against the pure-Python
oracles in ``swarm/retry.py`` / ``swarm/redact.py`` and the scheduler
fixtures; error families per the U21 disposition).

Run as a script to (re)write ``fixtures/native_oracle_vectors.json``
(byte-stable: sorted keys, fixed indent); ``--check`` fails on drift.
``run_vectors(module, vectors)`` executes the vectors against a directly
loaded native module (``_gen_native_stub._load_runtime_module``) and returns
a report; exports absent from the module are SKIP-named in the report.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
VECTOR_PATH = ROOT / "tests" / "parity" / "fixtures" / "native_oracle_vectors.json"
SCHEMA = "native-oracle-vectors/1"


def _load_stub_generator() -> Any:
    spec = importlib.util.spec_from_file_location("_gen_native_stub_u20", ROOT / "scripts" / "_gen_native_stub.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_gen = _load_stub_generator()
EXPORTED_NAMES: tuple[str, ...] = tuple(_gen.EXPORTED_NAMES)
# Reused, not duplicated (U26 harness convention): direct .so load that
# bypasses the version handshake a stale binary would rightly fail.
load_native_module = _gen._load_runtime_module
probe_runtime_names = _gen.probe_runtime_names


# --- step/expect builders (spec literals stay JSON-shaped) -------------------

def _call(target: str, args: list[Any], expect: dict[str, Any], *, kwargs: dict[str, Any] | None = None,
          bind: str | None = None, extract: int | None = None) -> dict[str, Any]:
    step: dict[str, Any] = {"op": "call", "target": target, "args": args, "expect": expect}
    if kwargs:
        step["kwargs"] = kwargs
    if bind:
        step["bind"] = bind
    if extract is not None:
        step["extract"] = extract
    return step


def _construct(cls: str, args: list[Any], expect: dict[str, Any], *, kwargs: dict[str, Any] | None = None,
               bind: str | None = None) -> dict[str, Any]:
    step: dict[str, Any] = {"op": "construct", "class": cls, "args": args, "expect": expect}
    if kwargs:
        step["kwargs"] = kwargs
    if bind:
        step["bind"] = bind
    return step


def _sched(expect: dict[str, Any], *, fence_bind: str | None = None, fence_ref: str | None = None) -> dict[str, Any]:
    step: dict[str, Any] = {"op": "call_scheduler", "options": dict(_SCHED_OPTIONS), "expect": expect}
    if fence_bind:
        step["fence_bind"] = fence_bind
    if fence_ref:
        step["fence_ref"] = fence_ref
    return step


def _ev(value: Any) -> dict[str, Any]:
    return {"outcome": "value", "value": value}


def _es(value: Any) -> dict[str, Any]:
    return {"outcome": "value_subset", "value": value}


def _vt(type_name: str, *, minimum: int | None = None, maximum: int | None = None) -> dict[str, Any]:
    expect: dict[str, Any] = {"outcome": "value_type", "type": type_name}
    if minimum is not None:
        expect["min"] = minimum
    if maximum is not None:
        expect["max"] = maximum
    return expect


def _err(error_type: str, prefix: str | None = None) -> dict[str, Any]:
    expect: dict[str, Any] = {"outcome": "error", "error_type": error_type}
    if prefix is not None:
        expect["prefix"] = prefix
    return expect


def _obj(type_name: str) -> dict[str, Any]:
    return {"$object": type_name}


def _bytes(raw: bytes) -> dict[str, Any]:
    return {"$bytes": raw.hex()}


def _exc(type_name: str, message: str) -> dict[str, Any]:
    return {"$exc": [type_name, message]}


def _ref(name: str) -> dict[str, Any]:
    return {"$ref": name}


_SCHED_OPTIONS: dict[str, Any] = {
    "max_concurrent": 2, "barrier": False, "once": True, "budget": 8, "max_rounds": 4,
    "fail_streak": 0, "cooldown_s": 0.0, "retry_cap_s": 1.0, "backoff_base_s": 0.001,
    "backoff_cap_s": 0.01, "wait_tick_s": 0.001, "internal_failure_limit": 2,
    "cancel_grace_s": 0.0, "shutdown_budget_s": 0.1, "kill_grace_s": 0.0, "kill_settle_s": 0.01,
}
_SCHED_SUMMARY = {
    "rounds": 1, "dispatched": 1, "effective_parallel": 2, "closed": True,
    "extension_down": False, "abandoned": [], "stopped": "closed", "waiting": [],
}
_GRAPH_REPORT = {
    "$graph_report": {
        "node_count": 2, "edge_count": 1, "order": ["b", "a"],
        "legacy_fallback": True, "api_version": "graph/1",
        "submission_id": "graph/1:8067af95bac472bc",
    }
}


def _chatpool_steps() -> list[dict[str, Any]]:
    """Governor + ChatPool construction shared by the pool/ticket valid legs."""
    return [
        _construct("Governor", [], _ev(_obj("Governor")), bind="gov"),
        _construct("ChatPool", [_ref("gov")], _ev(_obj("ChatPool")), bind="pool", kwargs={
            "workers": 1, "per_thread_queue": 4, "dedupe_window": 8,
            "max_threads": 2, "warm_pool_size": 1, "drop_grace_ms": 200,
        }),
    ]


# name -> list of (kind, steps); kinds are "valid"/"invalid" legs.
_SPECS: dict[str, list[tuple[str, list[dict[str, Any]]]]] = {
    "wire_codes": [("valid", [_call("module.wire_codes", [], _ev(
        ["E-INPUT", "E-TIMEOUT", "E-DEP", "E-CAPACITY", "E-CONTRACT", "E-POLICY", "E-INTERNAL"]))]),
        ("invalid", [_call("module.wire_codes", [1], _err("TypeError"))])],
    "code_from_wire": [("valid", [_call("module.code_from_wire", ["E-INPUT"], _ev("E-INPUT"))]),
        ("invalid", [_call("module.code_from_wire", ["bogus"], _err("ValueError", "unknown error code"))])],
    "retry_policy": [("valid", [_call("module.retry_policy", [], _ev({
            "max_attempts": 3, "base_delay_ms": 100, "max_delay_ms": 5000,
            "retryable_error_codes": ["E-TIMEOUT", "E-DEP", "E-CAPACITY", "E-CONTRACT"]}))]),
        ("invalid", [_call("module.retry_policy", [1], _err("TypeError"))])],
    "orch_status_invoke": [
        ("valid", [
            _call("module.orch_status_invoke", [_bytes(json.dumps({
                "mode": "list", "agent": "a", "script": "s", "correlation": None,
                "db_path": "/tmp/u20.db", "swarm_dir": "/tmp", "events": 0,
                "tasks": [], "verdicts": [], "history": None}).encode())],
                _vt("bytes"), bind="reply"),
            _call("module.decode_reply_wire", [_ref("reply")], {"outcome": "decoded_reply_ok"}),
        ]),
        ("invalid", [
            _call("module.orch_status_invoke", [_bytes(b"not json")], _err("ValueError", "E-INPUT:")),
            _call("module.orch_status_invoke", [_bytes(b"\xff")], _err("ValueError", "E-INPUT:")),
        ]),
    ],
    "decode_reply_wire": [
        ("valid", [_call("module.decode_reply_wire",
                         [_bytes(b'{"exit_code": 0, "stdout": "{}\\n"}')],
                         _ev({"exit_code": 0, "stdout": "{}\n"}))]),
        ("invalid", [
            _call("module.decode_reply_wire", [_bytes(b"{}")], _err("ValueError", "E-CONTRACT:")),
            _call("module.decode_reply_wire", [_bytes(b"\xff")], _err("ValueError", "E-CONTRACT:")),
        ]),
    ],
    "redact_spans": [
        ("valid", [_call("module.redact_spans", ["token=abcdefghijklmnop end"], _ev([[6, 22]]))]),
        ("invalid", [_call("module.redact_spans", ["\ud800"], _err("UnicodeEncodeError"))]),
    ],
    "sched_order_ready": [
        ("valid", [_call("module.sched_order_ready",
                         [[{"$tuple": ["P1", 0, 2.0]}, {"$tuple": ["P0", 1, 1.0]},
                           {"$tuple": [None, 0, 0.5]}]], _ev([1, 0, 2]))]),
        ("invalid", [_call("module.sched_order_ready", [[{"$tuple": ["P1", 0]}]],
                           _err("ValueError", "expected tuple of length 3"))]),
    ],
    "sched_normalize_claim": [
        ("valid", [_call("module.sched_normalize_claim", ["./a//b"], _ev("a/b"))]),
        ("invalid", [_call("module.sched_normalize_claim", ["/etc/x"], _err("ValueError", "E-INPUT:"))]),
    ],
    "sched_claims_overlap": [
        ("valid", [_call("module.sched_claims_overlap", ["a/*", "a/b"], _ev(True))]),
        ("invalid", [_call("module.sched_claims_overlap", ["", "a"], _err("ValueError", "E-INPUT:"))]),
    ],
    "sched_backoff_s": [
        ("valid", [
            # swarm/retry.py oracle at jitter 0: base * 2**(attempt-1) = 4.0;
            # unit -1 at jitter 0.25 scales it by (1 - 0.25) = 3.0.
            _call("module.sched_backoff_s", [3, 1.0, 100.0, 0.25, 0.0], _ev(4.0)),
            _call("module.sched_backoff_s", [3, 1.0, 100.0, 0.25, -1.0], _ev(3.0)),
        ]),
        ("invalid", [
            _call("module.sched_backoff_s", [1, 1.0, 10.0, 2.0, 0.0], _err("ValueError", "E-INPUT:")),
            _call("module.sched_backoff_s", [1, -1.0, 10.0, 0.5, 0.0], _err("ValueError", "E-INPUT:")),
        ]),
    ],
    "sched_drain_plan": [
        ("valid", [
            _call("module.sched_drain_plan", [10.0, 100.0, 5.0, 2.0, 1.0], _ev([10.0, 2.0])),
            _call("module.sched_drain_plan", [1.0, 2.0, 3.0, 4.0, 5.0], _ev([0.0, 0.5])),
        ]),
        ("invalid", [_call("module.sched_drain_plan", [{"$float": "nan"}, 1.0, 1.0, 1.0, 1.0],
                           _err("ValueError", "E-INPUT:"))]),
    ],
    "run_scheduler": [
        ("valid", [
            _sched(_ev(_SCHED_SUMMARY), fence_bind="fence"),
            # A claimed fence is single-use: reuse is the pinned E-INPUT leg.
            _sched(_err("ValueError", "E-INPUT:"), fence_ref="fence"),
        ]),
        ("invalid", [_call("module.run_scheduler", [], _err("TypeError"))]),
    ],
    "NativeCleanupFence": [
        ("valid", [
            _sched(_ev(_SCHED_SUMMARY), fence_bind="fence"),
            _call("fence.wait", [0], _ev(True)),
        ]),
        ("invalid", [
            _construct("NativeCleanupFence", [], _ev(_obj("NativeCleanupFence")), bind="fence"),
            _call("fence.wait", [0], _err("ValueError", "E-INPUT:")),
            _call("fence.wait", [{"$float": "nan"}], _err("ValueError", "E-INPUT:")),
        ]),
    ],
    "ClaimTable": [
        ("valid", [
            _construct("ClaimTable", [], _ev(_obj("ClaimTable")), bind="ct"),
            _call("ct.acquire", ["A", [{"$tuple": ["a/b", "exclusive"]}]], _ev([True, []])),
            _call("ct.acquire", ["B", [{"$tuple": ["a/b", "shared"]}]],
                  _ev([False, [["A", "a/b", "a/b"]]])),
            _call("ct.held", [], _ev({"A": [["a/b", "exclusive"]]})),
            _call("ct.release", ["A"], _ev(1)),
            _call("ct.release", ["A"], _ev(0)),
            _call("ct.held", [], _ev({})),
        ]),
        ("invalid", [
            _construct("ClaimTable", [], _ev(_obj("ClaimTable")), bind="ct"),
            _call("ct.acquire", ["A", [{"$tuple": ["a", "weird"]}]], _err("ValueError", "E-INPUT:")),
            _call("ct.acquire", ["A", [{"$tuple": ["", "exclusive"]}]], _err("ValueError", "E-INPUT:")),
        ]),
    ],
    "AimdLimiter": [
        ("valid", [
            _construct("AimdLimiter", [4, 1, 1.0, 10.0, 2], _ev(_obj("AimdLimiter")), bind="lim"),
            _call("lim.current", [], _ev(4)),
            _call("lim.on_success", [0.0], _ev(False)),
            _call("lim.on_rate_limit", [0.0], _ev(True)),
            _call("lim.current", [], _ev(2)),
            _call("lim.on_burst_hit", [0.0, 0.0], _ev(True)),
            _call("lim.on_burst_hit", [0.0, 0.0], _ev(False)),
            _call("lim.on_failure", [1.0, "t1"], _ev(False)),
            _call("lim.on_failure", [2.0, "t2"], _ev(True)),
            _call("lim.current", [], _ev(1)),
        ]),
        ("invalid", [
            _construct("AimdLimiter", [0, 5, 1.0, 1.0, 0], _err("ValueError", "E-INPUT:")),
            _construct("AimdLimiter", [4, 1, 1.0, 10.0, 0], _ev(_obj("AimdLimiter")), bind="lim"),
            _call("lim.on_success", [{"$float": "nan"}], _err("ValueError", "E-INPUT:")),
        ]),
    ],
    "Governor": [
        ("valid", [
            _construct("Governor", [], _ev(_obj("Governor")), bind="gov"),
            _call("gov.reserve_budget", ["s1", "th1", 10, 100, 1, 0.5], _ev({
                "granted": True, "tokens_granted": 10, "wall_time_ms_granted": 100,
                "tool_calls_granted": 1, "cost_usd_granted": 0.5})),
            _call("gov.budget_snapshot", ["s1"], _ev({
                "tokens_used": 10, "wall_time_ms_used": 100, "tool_calls_used": 1,
                "cost_usd_used": 0.5, "tokens_remaining": 99990,
                "wall_time_ms_remaining": 3599900, "tool_calls_remaining": 999,
                "cost_usd_remaining": 9.5})),
            _call("gov.release_budget", ["s1", "th1", 5, 50, 0, 0.25], _ev(None)),
            _call("gov.budget_snapshot", ["s1"], _ev({
                "tokens_used": 5, "wall_time_ms_used": 50, "tool_calls_used": 1,
                "cost_usd_used": 0.25, "tokens_remaining": 99995,
                "wall_time_ms_remaining": 3599950, "tool_calls_remaining": 999,
                "cost_usd_remaining": 9.75})),
            # reserve_budget never raises: a refusal is granted=False, zero amounts.
            _call("gov.reserve_budget", ["s1", "th1", -1, 100, 1, 0.5], _ev({
                "granted": False, "tokens_granted": 0, "wall_time_ms_granted": 0,
                "tool_calls_granted": 0, "cost_usd_granted": 0.0})),
        ]),
        ("invalid", [
            _construct("Governor", [], _ev(_obj("Governor")), bind="gov"),
            _call("gov.budget_snapshot", ["s1"], _err("ValueError", "E-INPUT:")),
            _call("gov.reserve_budget_checked", ["s1", "th1", -1, 100, 1, 0.5],
                  _err("ValueError", "E-INPUT:")),
        ]),
    ],
    "ChatPool": [
        ("valid", _chatpool_steps() + [
            _call("pool.open_thread", ["th", "a05-backend"], _ev(None)),
            _call("pool.submit", ["th", "m1", "s1", _bytes(b"hi")],
                  _ev(["enqueued", 0, _obj("ChatTicket")]), bind="ticket", extract=2),
            _call("ticket.wait", [2000], _ev({
                "status": "ok", "payload": _bytes(b"hi"), "code": None})),
            _call("pool.submit", ["th", "m1", "s1", _bytes(b"hi2")],
                  _ev(["already_accepted", 0, None])),
            _call("pool.cancel_thread", ["th"], _ev({"removed": [], "signalled": []})),
            _call("pool.close_thread", ["th"], _ev(None)),
            _call("pool.shutdown", [200], _ev({
                "flushed": [], "dropped": [], "abandoned": [], "cancelled": []})),
        ]),
        ("invalid", [
            _construct("Governor", [], _ev(_obj("Governor")), bind="gov"),
            _construct("ChatPool", [_ref("gov")], _err("ValueError", "E-INPUT:"),
                       kwargs={"workers": 0}),
        ]),
    ],
    "ChatTicket": [
        ("valid", _chatpool_steps() + [
            _call("pool.open_thread", ["th", "a05-backend"], _ev(None)),
            _call("pool.submit", ["th", "m1", "s1", _bytes(b"hi")],
                  _ev(["enqueued", 0, _obj("ChatTicket")]), bind="ticket", extract=2),
            _call("ticket.wait", [2000], _ev({
                "status": "ok", "payload": _bytes(b"hi"), "code": None})),
        ]),
        ("invalid", [_construct("ChatTicket", [], _err("TypeError", "cannot create"))]),
    ],
    "GraphReport": [
        ("valid", [_call("module.graph_validate", [["b", "a"], [{"$tuple": ["a", "b"]}]], _ev(_GRAPH_REPORT))]),
        ("invalid", [_construct("GraphReport", [], _err("TypeError", "cannot create"))]),
    ],
    "graph_api_version": [
        ("valid", [_call("module.graph_api_version", [], _ev("graph/1"))]),
        ("invalid", [_call("module.graph_api_version", [1], _err("TypeError"))]),
    ],
    "graph_validate": [
        ("valid", [_call("module.graph_validate", [["b", "a"], [{"$tuple": ["a", "b"]}]], _ev(_GRAPH_REPORT))]),
        ("invalid", [_call("module.graph_validate", [["a", "b"], [{"$tuple": ["a", "b"]}, {"$tuple": ["b", "a"]}]],
                           _err("NativeContractError", "E-CONTRACT:"))]),
    ],
    "graph_schedule": [
        ("valid", [_call("module.graph_schedule", [["b", "a"], [{"$tuple": ["a", "b"]}]], _ev(["b", "a"]))]),
        ("invalid", [_call("module.graph_schedule", [["a", "b"], [{"$tuple": ["a", "b"]}, {"$tuple": ["b", "a"]}]],
                           _err("NativeContractError", "E-CONTRACT:"))]),
    ],
    "graph_submit": [
        ("valid", [_call("module.graph_submit", [["b", "a"], [{"$tuple": ["a", "b"]}]], _ev("graph/1:8067af95bac472bc"))]),
        ("invalid", [_call("module.graph_submit", [["a"], [{"$tuple": ["a", "zzz"]}]],
                           _err("NativeInputError", "E-INPUT:"))]),
    ],
    "registry_lookup": [
        ("valid", [
            _call("module.registry_lookup", ["graph"], _ev("graph/1")),
            _call("module.registry_lookup", ["nope"], _ev(None)),
        ]),
        ("invalid", [_call("module.registry_lookup", [1], _err("TypeError"))]),
    ],
    "error_from_py": [
        ("valid", [
            _call("module.error_from_py", [_exc("ValueError", "x")],
                  _ev("E-INPUT: error_from_py failed: x")),
            _call("module.error_from_py", [_exc("RuntimeError", "x")],
                  _ev("E-CONTRACT: error_from_py failed: unclassified exception RuntimeError: x")),
        ]),
        ("invalid", [_call("module.error_from_py", [1], _err("NativeInputError", "E-INPUT:"))]),
    ],
    "be_api_version": [
        ("valid", [_call("module.be_api_version", [], _ev("be/1"))]),
        ("invalid", [_call("module.be_api_version", [1], _err("TypeError"))]),
    ],
    "be_route_norm": [
        ("valid", [_call("module.be_route_norm", ["/users/{id}/?q=1"], _ev("/users/{}"))]),
        ("invalid", [_call("module.be_route_norm", [1], _err("TypeError"))]),
    ],
    "be_openapi_path_params": [
        ("valid", [_call("module.be_openapi_path_params", ["/users/{id}/posts/{postId}"], _ev({
            "params": ["id", "postId"], "param_count": 2, "duplicates": []}))]),
        ("invalid", [_call("module.be_openapi_path_params", ["{"],
                           _err("NativeInputError", "E-INPUT:"))]),
    ],
    "be_route_collision": [
        ("valid", [_call("module.be_route_collision",
                         [[{"method": "GET", "path": "/a/{id}"}, {"method": "GET", "path": "/a/{name}"}]],
                         _ev({"routes_checked": 2, "collision_count": 1,
                              "collisions": ["GET /a/{} <- /a/{id}, /a/{name}"]}))]),
        ("invalid", [_call("module.be_route_collision", [[{"x": 1}]],
                           _err("NativeInputError", "E-INPUT:"))]),
    ],
    "native_api_version": [
        ("valid", [_call("module.native_api_version", [], _ev("native/1"))]),
        ("invalid", [_call("module.native_api_version", [1], _err("TypeError"))]),
    ],
    "CircuitBreakerRegistry": [
        ("valid", [
            _construct("CircuitBreakerRegistry", [2, 1000], _ev(_obj("CircuitBreakerRegistry")), bind="cb"),
            _call("cb.allow", ["k"], _ev(True)),
            _call("cb.state", ["k"], _ev("closed")),
            _call("cb.record_failure", ["k"], _ev(None)),
            _call("cb.record_failure", ["k"], _ev(None)),
            _call("cb.state", ["k"], _ev("open")),
            _call("cb.allow", ["k"], _ev(False)),
            _call("cb.retry_after_ms", ["k"], _vt("int", minimum=0, maximum=1000)),
            # remaining_cooldown_ms is timing-derived; subset pins the rest.
            _call("cb.snapshot", ["k"], _es({
                "key": "k", "state": "open", "consecutive_failures": 0,
                "failures_total": 2, "successes_total": 0, "rejections_total": 1})),
            _call("cb.record_success", ["k"], _ev(None)),
            _call("cb.state", ["k"], _ev("closed")),
            _call("cb.reset", ["k"], _ev(None)),
            _call("cb.snapshot", ["k"], _ev({
                "key": "k", "state": "closed", "consecutive_failures": 0,
                "failures_total": 0, "successes_total": 0, "rejections_total": 0,
                "remaining_cooldown_ms": 0})),
        ]),
        ("invalid", [
            _construct("CircuitBreakerRegistry", [0, 1000],
                       _err("ValueError", "E-INPUT: failure_threshold must be >= 1")),
            _construct("CircuitBreakerRegistry", [2, 1000],
                       _ev(_obj("CircuitBreakerRegistry")), bind="cb"),
            _call("cb.snapshot", [1], _err("TypeError")),
        ]),
    ],
}

# Covered legs with a deliberately partial valid surface (reasoned, not gaps).
_PARTIAL: dict[str, str] = {
    "run_scheduler": "valid leg is the minimal-ports fixture; the full callback/"
        "option matrix remains tests/parity/test_scheduler_binding.py",
    "NativeCleanupFence": "wait() valid only through a completed run_scheduler; "
        "fresh-fence rejection is the invalid leg",
}


def build_vectors() -> dict[str, Any]:
    """Derive the vector document from ``EXPORTED_NAMES`` (idempotent)."""
    cases: list[dict[str, Any]] = []
    covered: list[str] = []
    gaps: list[str] = []
    for name in EXPORTED_NAMES:
        legs = _SPECS.get(name)
        if not legs:
            gaps.append(name)
            continue
        covered.append(name)
        for index, (kind, steps) in enumerate(legs, start=1):
            cases.append({
                "id": f"{name}-{kind}-{index}",
                "exports": [name],
                "kind": kind,
                "steps": steps,
            })
    unknown = sorted(set(_SPECS) - set(EXPORTED_NAMES))
    if unknown:
        raise ValueError(f"spec table names non-exports: {unknown}")
    return {
        "schema": SCHEMA,
        "exports": list(EXPORTED_NAMES),
        "cases": cases,
        "coverage": coverage_report(cases),
    }


def coverage_report(cases: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Exports with valid+invalid vectors, reasoned partials, and gaps."""
    if cases is None:
        cases = build_vectors()["cases"]
    kinds: dict[str, set[str]] = {}
    for case in cases:
        for name in case["exports"]:
            kinds.setdefault(name, set()).add(case["kind"])
    covered = sorted(n for n in EXPORTED_NAMES if kinds.get(n) == {"valid", "invalid"})
    partial = [{"name": n, "reason": _PARTIAL[n]} for n in sorted(_PARTIAL) if n in kinds]
    gaps = sorted(
        name for name in EXPORTED_NAMES
        if kinds.get(name) != {"valid", "invalid"} and name not in _PARTIAL
    )
    return {"covered": covered, "partial": partial, "gaps": gaps}


def render_vectors(vectors: dict[str, Any] | None = None) -> str:
    """Byte-stable JSON render (sorted keys; surrogate-safe via ensure_ascii)."""
    if vectors is None:
        vectors = build_vectors()
    return json.dumps(vectors, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


# --- runner -------------------------------------------------------------------

class _MinimalPorts:
    """One-task ports fixture mirroring tests/parity/test_scheduler_binding.py."""

    def __init__(self, tasks: tuple[str, ...] = ("task",)) -> None:
        self.rows: list[Any] = [(t, None, None, None, None) for t in tasks]

    def begin_pass(self, _round: int, in_flight: list[str]) -> Any:
        return [row for row in self.rows if row[0] not in in_flight]

    def agent_for(self, _task: str) -> Any:
        return ("agent", "slug", 2)

    def claims_for(self, _task: str) -> Any:
        return ([], None)

    def block(self, task: str, _reason: str) -> Any:
        self.rows = [r for r in self.rows if r[0] != task]

    def lease(self, _task: str, _agent: str) -> Any:
        return (True, "held", None)

    def observe_pass(self, _info: dict[str, Any]) -> Any:
        return None

    def submit(self, task: str, _agent: str) -> Any:
        return ("started", "sid-" + task)

    def worker(self, task: str, agent: str, _sid: str) -> Any:
        return (task, agent, "DONE", None)

    def internal_failure(self, task: str, agent: str, text: str) -> Any:
        return (task, agent, "FAILED", text)

    def complete(self, done: tuple[str, str, str, str | None]) -> Any:
        self.rows = [r for r in self.rows if r[0] != done[0]]
        return (done[2] == "FAILED", None, None, False, False)

    def set_retry_after(self, _task: str, _wall: float) -> Any:
        return None

    def random_unit(self) -> Any:
        return 0.0

    def cancel_state(self) -> Any:
        return (False, True, None, 0.0)

    def cancel_begin(self, _reason: str, _grace_s: float, _in_flight: int) -> Any:
        return None

    def kill(self, _grace_s: float, _reason: str) -> Any:
        return None

    def log(self, _line: str) -> Any:
        return None


def _decode(value: Any, variables: dict[str, Any]) -> Any:
    if isinstance(value, list):
        return [_decode(v, variables) for v in value]
    if isinstance(value, dict):
        if set(value) == {"$bytes"}:
            return bytes.fromhex(value["$bytes"])
        if set(value) == {"$tuple"}:
            return tuple(_decode(v, variables) for v in value["$tuple"])
        if set(value) == {"$float"}:
            return float(value["$float"])  # float("nan"/"inf"/"-inf")
        if set(value) == {"$exc"}:
            type_name, message = value["$exc"]
            exc_type = {"ValueError": ValueError, "RuntimeError": RuntimeError,
                        "TypeError": TypeError, "KeyError": KeyError}[type_name]
            return exc_type(message)
        if set(value) == {"$ref"}:
            return variables[value["$ref"]]
        if set(value) == {"$object"} and value["$object"] == "object":
            return object()
        return {k: _decode(v, variables) for k, v in value.items()}
    return value


def normalize(value: Any) -> Any:
    """JSON-comparable form: bytes hex-tagged, tuples listed, reports expanded."""
    if isinstance(value, bytes):
        return {"$bytes": value.hex()}
    if isinstance(value, tuple):
        return [normalize(v) for v in value]
    if isinstance(value, list):
        return [normalize(v) for v in value]
    if isinstance(value, dict):
        return {str(k): normalize(v) for k, v in value.items()}
    if type(value).__name__ == "GraphReport":
        return {"$graph_report": {
            field: normalize(getattr(value, field))
            for field in ("node_count", "edge_count", "order", "legacy_fallback",
                          "api_version", "submission_id")}}
    if value is None or isinstance(value, (str, int, float, bool)):
        if isinstance(value, float) and math.isnan(value):
            return {"$float": "nan"}
        return value
    return {"$object": type(value).__name__}


def _subset(got: Any, want: Any) -> bool:
    if isinstance(want, dict) and isinstance(got, dict):
        return all(k in got and _subset(got[k], v) for k, v in want.items())
    if isinstance(want, list) and isinstance(got, list):
        return len(got) == len(want) and all(_subset(g, w) for g, w in zip(got, want))
    return got == want


def _check_expect(label: str, expect: dict[str, Any], raw: Any, error: BaseException | None) -> str | None:
    """Return a failure description, or None when the step matched."""
    outcome = expect["outcome"]
    if outcome == "error":
        if error is None:
            return f"{label}: expected {expect['error_type']}, got value {normalize(raw)!r}"
        if type(error).__name__ != expect["error_type"]:
            return (f"{label}: expected {expect['error_type']}, "
                    f"got {type(error).__name__}: {error}")
        prefix = expect.get("prefix")
        if prefix is not None and not str(error).startswith(prefix):
            return f"{label}: error message {error!r} lacks prefix {prefix!r}"
        return None
    if error is not None:
        return f"{label}: expected {outcome}, got {type(error).__name__}: {error}"
    got = normalize(raw)
    if outcome == "value":
        if got != expect["value"]:
            return f"{label}: oracle {expect['value']!r} != native {got!r}"
    elif outcome == "value_subset":
        if not _subset(got, expect["value"]):
            return f"{label}: oracle subset {expect['value']!r} not in native {got!r}"
    elif outcome == "value_type":
        type_name = expect["type"]
        ok = (type_name == "bytes" and isinstance(raw, bytes)) \
            or (type_name == "int" and type(raw) is int)
        if ok and "min" in expect:
            ok = expect["min"] <= raw <= expect.get("max", raw)
        if not ok:
            return f"{label}: expected {type_name} in range, got {raw!r}"
    elif outcome == "decoded_reply_ok":
        if not (isinstance(raw, dict) and raw.get("exit_code") == 0
                and isinstance(raw.get("stdout"), str)
                and '"status": "ok"' in raw["stdout"]):
            return f"{label}: reply is not an ok decode: {got!r}"[:400]
    else:  # pragma: no cover - a malformed vector file fails loudly here
        return f"{label}: unknown expect outcome {outcome!r}"
    return None


def _resolve(target: str, variables: dict[str, Any], module: ModuleType) -> Any:
    parts = target.split(".")
    current: Any = module if parts[0] == "module" else variables[parts[0]]
    for part in parts[1:] if parts[0] == "module" else parts[1:]:
        current = getattr(current, part)
    return current


def _run_step(step: dict[str, Any], variables: dict[str, Any], module: ModuleType) -> Any:
    op = step["op"]
    if op == "call_scheduler":
        fence = variables[step["fence_ref"]] if "fence_ref" in step else module.NativeCleanupFence()
        if "fence_bind" in step:
            variables[step["fence_bind"]] = fence
        options = {k: _decode(v, variables) for k, v in step["options"].items()}
        return module.run_scheduler(_MinimalPorts(), cleanup_fence=fence, **options)
    args = [_decode(a, variables) for a in step.get("args", [])]
    kwargs = {k: _decode(v, variables) for k, v in step.get("kwargs", {}).items()}
    if op == "construct":
        return getattr(module, step["class"])(*args, **kwargs)
    if op == "call":
        return _resolve(step["target"], variables, module)(*args, **kwargs)
    raise ValueError(f"unknown step op {op!r}")  # pragma: no cover


def run_vectors(module: ModuleType, vectors: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute every case not naming an absent export; SKIP-name absent ones."""
    if vectors is None:
        vectors = build_vectors()
    failures: list[str] = []
    skipped_exports: set[str] = set()
    skipped_cases: list[str] = []
    passed = 0
    for case in vectors["cases"]:
        absent = [name for name in case["exports"] if not hasattr(module, name)]
        if absent:
            skipped_exports.update(absent)
            skipped_cases.append(case["id"])
            continue
        variables: dict[str, Any] = {}
        case_ok = True
        for index, step in enumerate(case["steps"]):
            label = f"{case['id']} step {index} ({step['op']})"
            raw: Any = None
            error: BaseException | None = None
            try:
                raw = _run_step(step, variables, module)
            except BaseException as exc:  # noqa: BLE001 - classified by _check_expect
                error = exc
            problem = _check_expect(label, step["expect"], raw, error)
            if problem is not None:
                failures.append(problem)
                case_ok = False
                break
            if error is None:
                if "bind" in step:
                    bound = raw[step["extract"]] if "extract" in step else raw
                    variables[step["bind"]] = bound
        if case_ok:
            passed += 1
    return {
        "total_cases": len(vectors["cases"]),
        "passed": passed,
        "failures": failures,
        "skipped_cases": sorted(skipped_cases),
        "skipped_exports": sorted(skipped_exports),
        "coverage": vectors.get("coverage") or coverage_report(vectors["cases"]),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail when the vector file drifted")
    parser.add_argument("--root", type=Path, default=ROOT, help="repo root (fixtures live under it)")
    args = parser.parse_args(argv)
    path = args.root / "tests" / "parity" / "fixtures" / "native_oracle_vectors.json"
    rendered = render_vectors()
    if args.check:
        current = path.read_text(encoding="utf-8") if path.exists() else ""
        if current != rendered:
            print(f"DRIFT {path} != generated vectors (rerun without --check)")
            return 1
        print(f"OK {path} matches generated vectors; coverage gaps: "
              f"{build_vectors()['coverage']['gaps']}")
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(rendered, encoding="utf-8")
    print(f"wrote {path} ({len(rendered)} bytes); gaps: {build_vectors()['coverage']['gaps']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
