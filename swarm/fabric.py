"""Swarm reads the fabric (W1 core).

Fail-open throughout: fabric absence degrades, never halts. The local view
governs -- this module never decides execution; it only reports what the
fabric says so a caller can surface (and tee) a drift event.

* :func:`check_frontier` cross-checks the fabric frontier against the local
  ready set. Fabric absent (no reply) yields ``fabric-absent``, never a raise.
  On drift it returns one drift payload carrying both sorted node lists and
  emits a single runlog event (guarded, fail-open); on agreement it is silent.
* :func:`order_wave` orders a wave longest-first from cost-history estimates
  (``{node_id: {"seconds": ..., "source": "recorded"|"default"}}``). A missing
  estimate is 300s tagged ``default``; predicted makespan is the max estimate
  because the wave runs in parallel. Ties keep input order.
* :func:`claim_via_fabric` claims one node via ``graph_claim`` and maps the
  :func:`swarm.substrate_client.mcp_call_outcome` classification onto
  ``ok`` / ``refused`` / ``absent``.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from swarm import runlog, substrate_client

__all__ = [
    "check_frontier",
    "frontier_check_line",
    "frontier_line_for",
    "order_wave",
    "claim_via_fabric",
    "estimate_for",
    "DEFAULT_ESTIMATE_S",
    "FUNCTIONS",
    "collect_degradations",
]

_ORCH_SURFACE = "swarm-a01-orch"
DEFAULT_ESTIMATE_S = 300

_READY_KEYS = ("ready", "ready_ids", "fabric_ready", "frontier", "ready_nodes", "nodes")


def _ids_from(value: Any) -> list[str]:
    """Node ids out of a ready-list value (strings or ``{"node_id"/"id": ...}`` dicts)."""
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str) and item:
            out.append(item)
        elif isinstance(item, Mapping):
            node = item.get("node_id") or item.get("id")
            if isinstance(node, str) and node:
                out.append(node)
    return out


def _fabric_ready(reply: Any) -> list[str]:
    """Sorted fabric ready ids out of a ``graph_frontier`` reply, whatever key it used."""
    if isinstance(reply, (list, tuple)):
        return sorted(set(_ids_from(reply)))
    if not isinstance(reply, Mapping):
        return []
    for key in _READY_KEYS:
        value = reply.get(key)
        if isinstance(value, Mapping):  # e.g. {"frontier": {"ready": [...]}}
            nested = _fabric_ready(value)
            if nested:
                return nested
            continue
        ids = _ids_from(value)
        if ids:
            return sorted(set(ids))
    return []


def _health(reply: Any) -> dict[str, Any]:
    return dict(reply) if isinstance(reply, Mapping) else {}


def _reply_drift(reply: Any) -> dict[str, Any] | None:
    if isinstance(reply, Mapping) and isinstance(reply.get("drift"), Mapping):
        return dict(reply["drift"])
    return None


# ---- X1 store-aware degradation ---------------------------------------------------------
# Store law: Timescale=index, Greptime=ledger, Dragonfly/Redis=cache,
# Hindsight=memory, LightRAG=docs, TEI=embeddings, devnet=anchor. The
# per-function map itself is the sibling unit's ``swarm/store_capabilities.py``
# (PLAN API: FUNCTIONS, refresh, report_outcome, for_planning/labels); it may
# be absent in this checkout, so every read below is defensive and a record
# without evidence stays byte-identical to the pre-X1 shape.
FUNCTIONS = ("index", "ledger", "cache", "memory", "docs", "embeddings", "anchor")

_DOWN_STATES = frozenset({"down", "degraded", "unavailable", "error", "timeout", "refused", "offline"})

_STORE_TO_FUNCTION = {
    "timescale": "index",
    "greptime": "ledger",
    "dragonfly": "cache",
    "redis": "cache",
    "hindsight": "memory",
    "lightrag": "docs",
    "tei": "embeddings",
    "devnet": "anchor",
}

_FABRIC_FUNCTION = "index"  # the store function a graph_frontier call exercises
_FABRIC_WINDOW = "plan-time-check"
_FABRIC_FALLBACK = "local-ready-governs"


def _is_down(value: Any) -> bool:
    """A map/health state value meaning down/degraded (also handles ``"func: state"`` labels)."""
    if not isinstance(value, str):
        return False
    state = value.rpartition(": ")[2] if ": " in value else value
    return state.strip().lower() in _DOWN_STATES


def _map_down_functions() -> list[str]:
    """Functions the sibling capability map marks down/degraded, in FUNCTIONS order.

    [] when the map module is absent (sibling unit not landed yet) or reports
    nothing down. Read-only: never refreshes here (PLAN: refresh at plan time
    + on outcomes only).
    """
    try:
        from swarm import store_capabilities as caps
    except Exception:  # noqa: BLE001 - sibling absent: no evidence, generic absent
        return []
    for attr in ("unavailable", "for_planning", "labels"):
        fn = getattr(caps, attr, None)
        if not callable(fn):
            continue
        try:
            got = fn()
        except Exception:  # noqa: BLE001 - a map read never disturbs the frontier verdict
            continue
        if isinstance(got, Mapping):
            nested = got.get("functions")
            states = nested if isinstance(nested, Mapping) else got
            return [func for func in FUNCTIONS if _is_down(states.get(func))]
    return []


def _health_down_functions(health: Any) -> list[str]:
    """Function names a graph_health reply marks down/degraded, in FUNCTIONS order.

    Accepts store names (timescale/greptime/...) or function names (index/...),
    at the top level or under a stores/functions/states/services section; a
    Mapping value may carry the state under ``state``. Anything else is ignored.
    """
    candidates: list[Mapping[str, Any]] = []
    if isinstance(health, Mapping):
        for key in ("stores", "functions", "states", "services"):
            nested = health.get(key)
            if isinstance(nested, Mapping):
                candidates.append(nested)
        candidates.append(health)
    ordered = [func for func in FUNCTIONS if any(func in _health_function_set(m) for m in candidates)]
    return ordered


def _health_function_set(mapping: Mapping[str, Any]) -> set[str]:
    """Down/degraded functions named by one health mapping (store or function keys)."""
    found: set[str] = set()
    for key, value in mapping.items():
        if not isinstance(key, str):
            continue
        low = key.strip().lower()
        func = _STORE_TO_FUNCTION.get(low, low if low in FUNCTIONS else None)
        if func is None:
            continue
        state = value if isinstance(value, str) else (value.get("state") if isinstance(value, Mapping) else "")
        if isinstance(state, str) and state.strip().lower() in _DOWN_STATES:
            found.add(func)
    return found


def _report_outcome(function: str, ok: bool, kind: str) -> None:
    """One call signal to the sibling map (PLAN: report_outcome); silent no-op when absent."""
    try:
        from swarm import store_capabilities as caps
    except Exception:  # noqa: BLE001 - sibling absent
        return
    fn = getattr(caps, "report_outcome", None)
    if not callable(fn):
        return
    try:
        fn(function, ok, kind)
    except Exception:  # noqa: BLE001 - map accounting never disturbs the caller
        pass


def check_frontier(graph_id: str, local_ready_ids: Iterable[str], env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Cross-check the fabric frontier for ``graph_id`` against ``local_ready_ids``.

    Returns ``{"status", "fabric_ready", "local_ready", "drift", "health"}``,
    plus ``"functions"`` and ``"degradations"`` when the unavailable store
    function is known (health reply or sibling map names it).
    ``status`` is ``agree`` (sets match, silent), ``drift`` (sets differ; one
    drift payload with both sorted lists is returned and emitted once via
    ``swarm.runlog.emit``, guarded fail-open) or ``fabric-absent`` (no reply,
    never raises). ``drift`` is the reply's drift section merged with the two
    sorted lists on drift, the reply's drift section otherwise. A degradation
    entry is ``{"function", "window", "fallback"}`` for the handover.
    """
    local_ready = sorted({str(node) for node in (local_ready_ids or []) if node})

    try:
        reply = substrate_client.mcp_call("graph_frontier", {"graph_id": graph_id}, env, surface=_ORCH_SURFACE)
    except Exception:  # noqa: BLE001 - fabric absence degrades, never halts
        reply = None
    try:
        health_reply = substrate_client.mcp_call("graph_health", {"graph_id": graph_id}, env, surface=_ORCH_SURFACE)
    except Exception:  # noqa: BLE001 - health is advisory; a failure here must not mask the frontier verdict
        health_reply = None
    health = _health(health_reply)

    if reply is None:
        funcs = _health_down_functions(health) or _map_down_functions()
        _report_outcome(_FABRIC_FUNCTION, False, "off" if not substrate_client.enabled(env) else "unreachable")
        record: dict[str, Any] = {
            "status": "fabric-absent",
            "fabric_ready": [],
            "local_ready": local_ready,
            "drift": None,
            "health": health,
        }
        if funcs:
            record["functions"] = funcs
            record["degradations"] = [{"function": func, "window": _FABRIC_WINDOW, "fallback": _FABRIC_FALLBACK} for func in funcs]
        return record

    fabric_ready = _fabric_ready(reply)
    drift_section = _reply_drift(reply)
    if set(fabric_ready) == set(local_ready):
        _report_outcome(_FABRIC_FUNCTION, True, "ok")
        return {"status": "agree", "fabric_ready": fabric_ready, "local_ready": local_ready, "drift": drift_section, "health": health}

    drift: dict[str, Any] = dict(drift_section) if drift_section else {}
    drift["fabric_ready"] = fabric_ready
    drift["local_ready"] = local_ready
    try:
        runlog.emit("stage.drift", drift, source="swarm.fabric")
    except Exception:  # noqa: BLE001 - the drift event never disturbs the caller; the payload is already returned
        pass
    _report_outcome(_FABRIC_FUNCTION, True, "ok")
    return {"status": "drift", "fabric_ready": fabric_ready, "local_ready": local_ready, "drift": drift, "health": health}


def frontier_line_for(check: Mapping[str, Any] | None) -> str:
    """One-line brief text for a :func:`check_frontier` result (or a recorded ``fabric`` dict of the same shape).

    ``fabric frontier: agree``, ``fabric frontier: drift (n local, m fabric)`` or ``fabric frontier: absent``.
    Pure formatting: it never calls the fabric, so a caller that already ran
    ``check_frontier`` (which lodges the single drift event) renders its line
    without a second check and a second event.
    """
    if not isinstance(check, Mapping):
        return "fabric frontier: absent"
    status = check.get("status")
    if status == "agree":
        return "fabric frontier: agree"
    if status == "drift":
        local = check.get("local_ready") or []
        fabric_ready = check.get("fabric_ready") or []
        return f"fabric frontier: drift ({len(local)} local, {len(fabric_ready)} fabric)"
    if status == "fabric-absent":
        funcs = check.get("functions") or []
        if isinstance(check.get("function"), str) and check["function"]:
            funcs = [check["function"], *[f for f in funcs if f != check["function"]]]
        funcs = [func for func in funcs if isinstance(func, str) and func]
        if funcs:
            return f"fabric frontier: {', '.join(funcs)} unavailable (local governs)"
        return "fabric frontier: absent"
    return "fabric frontier: absent"


def frontier_check_line(graph_id: str, local_ready_ids: Iterable[str], env: Mapping[str, str] | None = None) -> str:
    """Cross-check the frontier and return the one-line brief text; never raises.

    Absent or unreachable fabric (or no graph id) yields ``fabric frontier: absent``.
    """
    try:
        if not graph_id:
            return "fabric frontier: absent"
        return frontier_line_for(check_frontier(graph_id, local_ready_ids, env))
    except Exception:  # noqa: BLE001 - a brief line must never halt its caller
        return "fabric frontier: absent"


def estimate_for(node_id: str, estimates: Mapping[str, Any] | None) -> dict[str, Any]:
    """Cost estimate for ``node_id``: its recorded entry, or 300s tagged ``default`` when missing."""
    entry = (estimates or {}).get(node_id)
    if entry is None:
        return {"seconds": DEFAULT_ESTIMATE_S, "source": "default"}
    if isinstance(entry, Mapping):
        seconds = entry.get("seconds")
        source = entry.get("source") or "recorded"
    else:  # a bare number is a recorded estimate
        seconds, source = entry, "recorded"
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0:
        return {"seconds": DEFAULT_ESTIMATE_S, "source": "default"}
    return {"seconds": seconds, "source": source}


def order_wave(task_ids: Iterable[str], estimates: Mapping[str, Any] | None) -> tuple[list[str], Any]:
    """Longest-first order for one parallel wave; predicted makespan is the max estimate."""
    ids = list(task_ids or [])
    timed = [(node_id, estimate_for(node_id, estimates)["seconds"]) for node_id in ids]
    ordered = [node_id for node_id, _ in sorted(timed, key=lambda pair: -pair[1])]  # stable: ties keep input order
    predicted = max((seconds for _, seconds in timed), default=0)
    return ordered, predicted


def claim_via_fabric(graph_id: str, node_id: str, session_id: str, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Claim ``node_id`` for ``session_id`` via ``graph_claim``.

    ``{"status": "ok"}`` when granted, ``{"status": "refused"}`` when the
    fabric deliberately refused, ``{"status": "absent"}`` when there was no
    grantable answer (off / unreachable / busy / error). Never raises.
    """
    try:
        got = substrate_client.mcp_call_outcome(
            "graph_claim", {"graph_id": graph_id, "node_id": node_id, "session_id": session_id}, env, surface=_ORCH_SURFACE
        )
    except Exception:  # noqa: BLE001 - a claim helper must never halt its caller
        return {"status": "absent"}
    if got.status == "ok":
        if isinstance(got.value, Mapping) and got.value.get("granted") is False:
            return {"status": "refused"}
        return {"status": "ok"}
    if got.status == "refused":
        return {"status": "refused"}
    return {"status": "absent"}


def collect_degradations(*records: Mapping[str, Any]) -> list[dict[str, str]]:
    """Handover-grade degradation list merged from fabric records / recall packs.

    Each entry is ``{"function", "window", "fallback"}``; first mention of a
    function wins, FUNCTIONS order is kept. Pure: never touches the substrate.
    """
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for record in records:
        if not isinstance(record, Mapping):
            continue
        entries = record.get("degradations") or []
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            func = entry.get("function")
            if not isinstance(func, str) or not func or func in seen:
                continue
            seen.add(func)
            out.append(
                {"function": func, "window": str(entry.get("window") or "unknown"), "fallback": str(entry.get("fallback") or "unknown")}
            )
    order = {func: index for index, func in enumerate(FUNCTIONS)}
    return sorted(out, key=lambda entry: order.get(entry["function"], len(order)))
