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

__all__ = ["check_frontier", "frontier_check_line", "frontier_line_for", "order_wave", "claim_via_fabric", "estimate_for", "DEFAULT_ESTIMATE_S"]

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


def check_frontier(graph_id: str, local_ready_ids: Iterable[str], env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Cross-check the fabric frontier for ``graph_id`` against ``local_ready_ids``.

    Returns ``{"status", "fabric_ready", "local_ready", "drift", "health"}``.
    ``status`` is ``agree`` (sets match, silent), ``drift`` (sets differ; one
    drift payload with both sorted lists is returned and emitted once via
    ``swarm.runlog.emit``, guarded fail-open) or ``fabric-absent`` (no reply,
    never raises). ``drift`` is the reply's drift section merged with the two
    sorted lists on drift, the reply's drift section otherwise.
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
        return {"status": "fabric-absent", "fabric_ready": [], "local_ready": local_ready,
                "drift": None, "health": health}

    fabric_ready = _fabric_ready(reply)
    drift_section = _reply_drift(reply)
    if set(fabric_ready) == set(local_ready):
        return {"status": "agree", "fabric_ready": fabric_ready, "local_ready": local_ready,
                "drift": drift_section, "health": health}

    drift: dict[str, Any] = dict(drift_section) if drift_section else {}
    drift["fabric_ready"] = fabric_ready
    drift["local_ready"] = local_ready
    try:
        runlog.emit("stage.drift", drift, source="swarm.fabric")
    except Exception:  # noqa: BLE001 - the drift event never disturbs the caller; the payload is already returned
        pass
    return {"status": "drift", "fabric_ready": fabric_ready, "local_ready": local_ready,
            "drift": drift, "health": health}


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
            "graph_claim", {"graph_id": graph_id, "node_id": node_id, "session_id": session_id},
            env, surface=_ORCH_SURFACE)
    except Exception:  # noqa: BLE001 - a claim helper must never halt its caller
        return {"status": "absent"}
    if got.status == "ok":
        if isinstance(got.value, Mapping) and got.value.get("granted") is False:
            return {"status": "refused"}
        return {"status": "ok"}
    if got.status == "refused":
        return {"status": "refused"}
    return {"status": "absent"}
