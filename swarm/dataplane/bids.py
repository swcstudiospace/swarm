"""CF-SWARM-08: award a task to the best eligible bidder, falling back to the static router.

Eligibility comes from the agent manifest, warm context and past success from the Task Store; a bid carries no
claim about either, so it cannot widen scope or inflate itself.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..claims import parse_claims
from ..errors import ErrorCode, SwarmError
from ..manifest import by_capability, get_agent
from .core import MAX_ITEMS, Actor, Plane, Record, each, ident, number

FEATURE = "CF-SWARM-08"
_UNSTARTED = ("CREATED", "VALIDATED", "PLANNED", "RETRY")


@dataclass(frozen=True)
class SwarmBid:
    task_id: str
    agent_id: str
    at: float


@dataclass(frozen=True)
class SwarmAward:
    task_id: str
    round: int
    state: str
    winner: str | None
    reason: str


def _award(record: Record) -> SwarmAward:
    d = record.data
    return SwarmAward(record.key, d["round"], record.state, d.get("winner"), d.get("reason", ""))


def request(plane: Plane, task_id: str, *, window_s: float = 30.0, claim_within_s: float = 120.0) -> SwarmAward:
    number(window_s, "window_s")
    number(claim_within_s, "claim_within_s")
    with plane.tx():
        task = plane.store.get(task_id)
        record = plane.create(FEATURE, ident(task_id, "task_id"), {"round": 0})
        if record.state == "open":
            record.data = {"round": record.data["round"] + 1, "deadline": plane.now() + window_s,
                           "claim_within_s": claim_within_s, "bids": []}
            plane.move(record, "bidding", actor="dispatch")
            plane.emit("swarm.bid.requested", {"task_id": task_id, "round": record.data["round"],
                                               "capability": task["capability"]},
                       correlation_id=task["correlation_id"], task_id=task_id)
    return _award(record)


def bid(plane: Plane, task_id: str, *, actor: Actor) -> bool:
    """True when the bid counts; a late or ineligible bid is ignored."""
    with plane.tx():
        record = plane.require(FEATURE, task_id)
        capability = plane.store.get(task_id)["capability"]
        try:
            eligible = capability in get_agent(actor.principal)["capabilities"]
        except KeyError:
            eligible = False
        if record.state != "bidding" or plane.now() > record.data["deadline"] or not eligible:
            return False
        if actor.principal not in record.data["bids"]:
            if len(record.data["bids"]) >= MAX_ITEMS:
                raise SwarmError(ErrorCode.E_CAPACITY, "too many bids")
            record.data["bids"].append(actor.principal)
            plane.save(record)
    return True


def _files(task: dict[str, Any]) -> set[str]:
    try:
        return {c.pattern for c in parse_claims(task["notes_json"])}
    except ValueError:
        return set()


def _score(plane: Plane, agent_id: str, wanted: set[str]) -> tuple[int, int, int]:
    """(warm files, successes on overlapping files, -open load)."""
    rows = plane.store.conn.execute("SELECT task_id, state FROM tasks WHERE assigned_to=?", (agent_id,)).fetchall()
    overlaps = [wanted & _files(plane.store.get(row[0])) for row in rows if row[1] in ("DONE", "APPROVED")]
    warm: set[str] = set().union(*overlaps)
    successes = sum(map(bool, overlaps))
    load = sum(row[1] not in ("DONE", "APPROVED", "CANCELLED", "ESCALATED") for row in rows)
    return len(warm), successes, -load


def close(plane: Plane, task_id: str, *, static_router: Callable[[str], str] | None = None) -> SwarmAward:
    """After the window: award the best bid, or assign by static routing when nobody answered."""
    with plane.tx():
        record = plane.require(FEATURE, task_id)
        if record.state != "bidding":
            return _award(record)
        if plane.now() <= record.data["deadline"]:
            raise SwarmError(ErrorCode.E_CONTRACT, "the bidding window is still open")
        task = plane.store.get(task_id)
        # Eligibility is rechecked at close: a bid recorded while eligible must not be
        # awarded to an agent that has since lost the capability (or left the manifest).
        bids: list[str] = []
        for bidder in record.data["bids"]:
            try:
                if task["capability"] in get_agent(bidder)["capabilities"]:
                    bids.append(bidder)
            except KeyError:
                continue
        winner: str | None
        if bids:
            wanted = _files(task)
            scores = {agent: _score(plane, agent, wanted) for agent in bids}
            winner = max(bids, key=lambda a: scores[a])
            warm, successes, load = scores[winner]
            record.data.update(winner=winner, claim_by=plane.now() + record.data["claim_within_s"], reason=(
                f"{winner}: {warm} warm files, {successes} successes on them, {-load} open tasks, of {len(bids)} bids"))
            state = "awarded"
        else:
            # None when no agent has the capability: dispatch then blocks the task, and the round still closes.
            # The fallback must be manifest-eligible at close time, not merely the planned agent.
            def eligible(agent_id: str | None) -> str | None:
                if not agent_id:
                    return None
                try:
                    return agent_id if task["capability"] in get_agent(agent_id)["capabilities"] else None
                except KeyError:
                    return None
            winner = (eligible(task["agent_id"]) or eligible(static_router(task["capability"]) if static_router else None)
                      or next((a["id"] for a in by_capability(task["capability"])), None))
            record.data.update(winner=winner, reason=f"no eligible bid; static routing chose {winner}" if winner
                               else f"no eligible bid and no agent has {task['capability']}")
            state = "fallback"
        if winner and task["state"] in _UNSTARTED:  # a late close never reassigns work that has moved on
            plane.store.update(task_id, assigned_to=winner)
        plane.move(record, state, actor="dispatch")
        plane.emit("swarm.bid.awarded", {"task_id": task_id, "round": record.data["round"], "winner": winner,
                                         "reason": record.data["reason"], "static": state == "fallback"},
                   correlation_id=task["correlation_id"], task_id=task_id)
    return _award(record)


def sweep(plane: Plane) -> None:
    """Close an expired bidding round left by an interrupted pass, and reopen an unclaimed award."""
    with plane.tx():
        def reopen(record: Record) -> None:
            task = plane.store.get(record.key)
            if task["state"] in _UNSTARTED and plane.now() > record.data["claim_by"]:
                if task["assigned_to"] == record.data["winner"]:
                    plane.store.update(record.key, assigned_to=None)
                plane.move(record, "open", actor="sweep")

        def reopen_safe(record: Record) -> None:
            try:
                reopen(record)
            except Exception:  # noqa: BLE001 - one bad round must not roll back the whole sweep
                pass

        def close_safe(key: str) -> None:
            try:
                close(plane, key)
            except Exception:  # noqa: BLE001 - a deadline raced past sweep's check: retry next pass
                pass

        each(reopen_safe, plane.records(FEATURE, "awarded"))
        each(lambda record: close_safe(record.key),
             [r for r in plane.records(FEATURE, "bidding") if plane.now() > r.data.get("deadline", 0)])
