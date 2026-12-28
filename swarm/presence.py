"""Per-graph session/lane liveness from heartbeat activity + lease holders (X4).

Advisory only: this module never blocks dispatch, never claims, and never
writes. It reads plain data — index lease-holder mirrors (the ``lease`` note
``substrate_lease`` keeps per task: agent, session, graph, ttl, last beat)
and runlog heartbeat/activity records — and reports which sessions/lanes are
alive per graph. A lane whose last signal is older than its TTL reads as dead
and becomes a W6 ``waiting-on-lane`` candidate (reason + last-seen attached,
never a mystery stall).

Liveness rule: ``last_seen`` is the newest of the lane's lease-mirror ``at``
stamp and its heartbeat/activity record stamps; the lane is alive while
``now - last_seen <= ttl_s``. A lane with no signal at all is ``unknown``
(``no-signal``), not dead: without a last-seen there is no waiting candidate
to attach. TTLs come from the lane's own lease mirror, else DEFAULT_TTL_S.

Fail-open throughout: malformed tasks, events and stamps are skipped, never
raised. Waiting candidates use the read-only W6 taxonomy
(``swarm.telemetry.WAITING_REASON_KINDS``): kind ``lease`` with the
``waiting-on-lane`` reason in the detail.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from itertools import chain
from typing import Any, Iterable, Mapping
from .continuum import kernel

__all__ = [
    "DEFAULT_TTL_S",
    "EV_ACTIVITY",
    "EV_HEARTBEAT",
    "UNBOUND_GRAPH",
    "WAITING_ON_LANE",
    "LanePresence",
    "derive",
    "is_alive",
    "lane_last_seen",
    "parse_ts",
    "presence_block",
    "waiting_on_lane",
]

#: Runlog event types carrying liveness signal (swarm.telemetry EV_HEARTBEAT / EV_ACTIVITY).
EV_HEARTBEAT = "swarm.run.heartbeat"
EV_ACTIVITY = "swarm.run.activity"

#: TTL fallback when a lane names none (swarm.substrate_lease.DEFAULT_TTL_S).
DEFAULT_TTL_S = 900

#: Graph bucket for lanes with no lease-mirror graph binding.
UNBOUND_GRAPH = "unbound"

#: Waiting-candidate reason attached to a dead lane (detail of a W6 ``lease``
#: reason; the taxonomy itself is read-only and untouched).
WAITING_ON_LANE = "waiting-on-lane"

_TS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z$")


def parse_ts(value: object) -> float | None:
    """Epoch wall seconds of a runlog ``%Y-%m-%dT%H:%M:%SZ`` stamp, else None."""
    if not isinstance(value, str):
        return None
    match = _TS_RE.match(value.strip())
    if not match:
        return None
    try:
        return float(calendar.timegm(tuple(int(part) for part in match.groups())))
    except (ValueError, OverflowError):
        return None


def _ttl_of(lease: Mapping[str, Any] | None, default_ttl_s: int) -> int:
    """The lane's TTL: its lease mirror ``ttl_s`` when a positive number, else the default."""
    if isinstance(lease, Mapping):
        ttl = lease.get("ttl_s")
        if isinstance(ttl, bool):
            pass
        elif isinstance(ttl, (int, float)) and ttl > 0:
            return int(ttl)
    if isinstance(default_ttl_s, bool) or not isinstance(default_ttl_s, (int, float)) or default_ttl_s <= 0:
        return DEFAULT_TTL_S
    return int(default_ttl_s)


def lane_last_seen(lease: Mapping[str, Any] | None, event_walls: Iterable[float]) -> float | None:
    """Newest liveness stamp of one lane: the lease-mirror ``at`` plus event walls."""
    seen: float | None = None
    if isinstance(lease, Mapping):
        at = lease.get("at")
        if isinstance(at, bool):
            pass
        elif isinstance(at, (int, float)) and at > 0:
            seen = float(at)

    stamps = (
        float(wall)
        for wall in event_walls
        if not isinstance(wall, bool) and isinstance(wall, (int, float)) and wall > 0
    )
    return max(chain(() if seen is None else (seen,), stamps), default=None)


def is_alive(last_seen_wall: float | None, ttl_s: int, now_wall: float) -> bool:
    """True while the lane's last signal is within its TTL (a future stamp counts as alive)."""
    if last_seen_wall is None:
        return False
    return (now_wall - last_seen_wall) <= ttl_s


@dataclass(frozen=True)
class LanePresence:
    """Liveness of one lane (task/node): ``reason`` is None when alive,
    ``no-signal`` when the lane never signalled, ``heartbeat-stale`` when its
    last signal is older than its TTL."""

    task_id: str
    graph_id: str
    agent: str | None
    session_id: str | None
    alive: bool
    last_seen_wall: float | None
    ttl_s: int
    reason: str | None


def _lane_stamps(rec: Mapping[str, Any]) -> list[tuple[str, float]]:
    """``(lane, wall)`` for every lane one heartbeat/activity record names."""
    if not isinstance(rec, Mapping):
        return []
    if rec.get("type") not in (EV_HEARTBEAT, EV_ACTIVITY):
        return []
    wall = parse_ts(rec.get("ts"))
    if wall is None:
        return []
    names: set[str] = set()
    task_id = rec.get("task_id")
    if isinstance(task_id, str) and task_id:
        names.add(task_id)
    payload = rec.get("payload")
    if isinstance(payload, Mapping):
        run_id = payload.get("run_id")
        if isinstance(run_id, str) and run_id:
            names.add(run_id)
            base = run_id.split(".a")[0] if ".a" in run_id else run_id
            if base:
                names.add(base)
    return [(name, wall) for name in names]


def _event_walls_by_lane(events: Iterable[Mapping[str, Any]]) -> dict[str, list[float]]:
    """Parsed heartbeat/activity walls keyed by lane (task id).

    A record names its lane through the top-level ``task_id`` and through
    ``payload.run_id`` (``<task_id>`` or ``<task_id>.a<attempt>``); every lane
    a record names gets the record's stamp.
    """
    out: dict[str, list[float]] = {}

    def add_stamp(name: str, wall: float) -> None:
        out.setdefault(name, []).append(wall)

    kernel.each_star(add_stamp, chain.from_iterable(map(_lane_stamps, events)))
    return out


def _lane_of(
    task: Mapping[str, Any],
    walls: Mapping[str, list[float]],
    now_wall: float,
    default_ttl_s: int,
) -> LanePresence | None:
    """Liveness of one task lane; None for a malformed task."""
    if not isinstance(task, Mapping):
        return None
    task_id = task.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        return None
    notes = task.get("notes_json")
    lease = notes.get("lease") if isinstance(notes, Mapping) else None
    if not isinstance(lease, Mapping):
        lease = None
    graph = lease.get("graph_id") if lease else None
    graph_id = graph if isinstance(graph, str) and graph else UNBOUND_GRAPH
    agent = lease.get("agent") if lease else None
    if not isinstance(agent, str) or not agent:
        agent = task.get("agent_id")
        agent = agent if isinstance(agent, str) and agent else None
    session = lease.get("session_id") if lease else None
    session_id = session if isinstance(session, str) and session else None
    ttl_s = _ttl_of(lease, default_ttl_s)
    last_seen = lane_last_seen(lease, walls.get(task_id, []))
    alive = is_alive(last_seen, ttl_s, now_wall)
    if alive:
        reason = None
    elif last_seen is None:
        reason = "no-signal"
    else:
        reason = "heartbeat-stale"
    return LanePresence(
        task_id=task_id,
        graph_id=graph_id,
        agent=agent,
        session_id=session_id,
        alive=alive,
        last_seen_wall=last_seen,
        ttl_s=ttl_s,
        reason=reason,
    )


def derive(
    tasks: Iterable[Mapping[str, Any]],
    events: Iterable[Mapping[str, Any]],
    now_wall: float,
    default_ttl_s: int = DEFAULT_TTL_S,
) -> list[LanePresence]:
    """Liveness of every task lane, in input order. Malformed tasks are skipped."""
    walls = _event_walls_by_lane(events)
    return [
        lane for task in tasks if (lane := _lane_of(task, walls, now_wall, default_ttl_s)) is not None
    ]


def waiting_on_lane(lanes: Iterable[LanePresence], now_wall: float) -> list[dict[str, Any]]:
    """Dead lanes (stale signal, last-seen known) as W6 waiting candidates.

    Kind ``lease`` (one of the read-only ``WAITING_REASON_KINDS``) with the
    ``waiting-on-lane`` reason and the last-seen attached. Unknown lanes
    (``no-signal``) carry no last-seen and yield no candidate.
    """
    return [
        {
            "kind": "lease",
            "detail": {
                "reason": WAITING_ON_LANE,
                "lane": lane.task_id,
                "graph": lane.graph_id,
                "agent": lane.agent,
                "session": lane.session_id,
                "last_seen_wall": round(lane.last_seen_wall, 3),
                "last_seen_age_s": round(max(0.0, now_wall - lane.last_seen_wall), 3),
                "ttl_s": lane.ttl_s,
            },
        }
        for lane in lanes
        if not lane.alive and lane.last_seen_wall is not None
    ]


def presence_block(
    tasks: Iterable[Mapping[str, Any]],
    events: Iterable[Mapping[str, Any]],
    now_wall: float,
    default_ttl_s: int = DEFAULT_TTL_S,
) -> dict[str, Any]:
    """The advisory presence payload for ``orch_status``: per-graph alive/dead
    lanes and sessions, the flat lane rows, and the waiting-on-lane candidates."""
    lanes = derive(tasks, events, now_wall, default_ttl_s)
    graphs: dict[str, dict[str, Any]] = {}

    def file_lane(lane: LanePresence) -> None:
        bucket = graphs.setdefault(lane.graph_id, {"alive": [], "dead": [], "unknown": [], "sessions": []})
        if lane.alive:
            bucket["alive"].append(lane.task_id)
            if lane.session_id and lane.session_id not in bucket["sessions"]:
                bucket["sessions"].append(lane.session_id)
        elif lane.reason == "no-signal":
            bucket["unknown"].append(lane.task_id)
        else:
            bucket["dead"].append(lane.task_id)

    kernel.each(file_lane, lanes)
    kernel.each(lambda bucket: bucket["sessions"].sort(), graphs.values())
    candidates = waiting_on_lane(lanes, now_wall)
    lane_rows = [
        {
            "task_id": lane.task_id,
            "graph": lane.graph_id,
            "agent": lane.agent,
            "session": lane.session_id,
            "alive": lane.alive,
            "last_seen_wall": None if lane.last_seen_wall is None else round(lane.last_seen_wall, 3),
            "ttl_s": lane.ttl_s,
            "reason": lane.reason,
        }
        for lane in lanes
    ]
    alive_n = sum(1 for lane in lanes if lane.alive)
    dead_n = sum(1 for lane in lanes if not lane.alive and lane.reason != "no-signal")
    unknown_n = len(lanes) - alive_n - dead_n
    summary = (
        f"presence: {len(graphs)} graph(s), {alive_n} alive / {dead_n} dead / "
        f"{unknown_n} unknown lane(s); {len(candidates)} waiting-on-lane"
    )
    return {
        "graphs": graphs,
        "lanes": lane_rows,
        "waiting_on_lane": candidates,
        "summary": summary,
    }
