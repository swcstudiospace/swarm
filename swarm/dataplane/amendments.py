"""CF-SWARM-15: apply a plan difference to a running task graph, all of it or none of it."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field

from ..errors import ErrorCode, SwarmError
from ..manifest import get_agent
from .core import Actor, Plane, Record, bounded, each, ident, text

FEATURE = "CF-SWARM-15"
#: States in which a node's dependencies may still change or the node be removed.
_UNTOUCHED = ("CREATED", "VALIDATED", "PLANNED", "BLOCKED")


@dataclass(frozen=True)
class SwarmNewNode:
    task_id: str
    capability: str
    title: str = ""
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class SwarmAmendment:
    amendment_id: str
    correlation_id: str
    base_revision: str
    add: tuple[SwarmNewNode, ...] = ()
    remove: tuple[str, ...] = ()
    #: existing task id -> its new dependency list
    rewire: dict[str, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class SwarmAmendmentVerdict:
    amendment_id: str
    state: str
    reason: str


def graph_revision(plane: Plane, correlation_id: str) -> str:
    """Digest of the graph's structure; progress of its nodes does not move it."""
    nodes = sorted((t["task_id"], sorted(t["depends_on"]), t["state"] == "CANCELLED")
                   for t in plane.store.list(correlation_id=correlation_id))
    return hashlib.sha256(json.dumps(nodes).encode()).hexdigest()


def _authorize(plane: Plane, amendment: SwarmAmendment, actor: Actor) -> None:
    if actor.human:
        return
    try:
        planner = "plan.decompose" in get_agent(actor.principal)["capabilities"]
    except KeyError:
        planner = False
    if not planner:
        raise SwarmError(ErrorCode.E_POLICY, "proposing an amendment needs the planner role")
    gated = next((t for t in amendment.remove if plane.store.required_gates(t)), None)
    if gated is not None:
        raise SwarmError(ErrorCode.E_POLICY, f"removing gated work ({gated}) needs a human")


def _problem(plane: Plane, amendment: SwarmAmendment) -> str | None:
    if graph_revision(plane, amendment.correlation_id) != amendment.base_revision:
        return "the base revision moved"
    tasks = {t["task_id"]: t for t in plane.store.list(correlation_id=amendment.correlation_id)}
    def blocked(task_id: str) -> str | None:
        if task_id not in tasks:
            return f"unknown node {task_id}"
        return None if tasks[task_id]["state"] in _UNTOUCHED else f"node {task_id} is {tasks[task_id]['state']}"

    why = next(filter(None, map(blocked, {*amendment.remove, *amendment.rewire})), None)
    if why is not None:
        return why
    graph = {tid: list(t["depends_on"]) for tid, t in tasks.items()
             if tid not in amendment.remove and t["state"] != "CANCELLED"}
    def add(node: SwarmNewNode) -> str | None:
        row = plane.store.conn.execute("SELECT 1 FROM tasks WHERE task_id=?", (node.task_id,)).fetchone()
        if row is not None or node.task_id in graph:
            return f"node {node.task_id} already exists"
        graph[node.task_id] = list(node.depends_on)
        return None

    duplicate = next(filter(None, map(add, amendment.add)), None)
    if duplicate is not None:
        return duplicate
    graph.update({task_id: list(deps) for task_id, deps in amendment.rewire.items() if task_id in graph})
    if any(dep not in graph for deps in graph.values() for dep in deps):
        return "a dependency names a missing node"
    remaining = {tid: set(deps) for tid, deps in graph.items()}
    while True:  # iterative peel: a long dependency chain must not hit the recursion limit
        ready = {tid for tid, deps in remaining.items() if not deps}
        if not ready:
            break
        remaining = {tid: deps - ready for tid, deps in remaining.items() if tid not in ready}
    return "the amendment makes a cycle" if remaining else None


def _apply(plane: Plane, amendment: SwarmAmendment, actor: Actor) -> None:
    store = plane.store
    each(lambda task_id: store.transition(task_id, "CANCELLED", actor=actor.principal,
                                          reason=f"amendment {amendment.amendment_id}"), amendment.remove)
    from . import statechart as _statechart  # fold first, while depends_on still reads as written
    if plane.get(_statechart.FEATURE, _statechart.CHART_KEY) is not None:
        _statechart.fold(plane)
    each(lambda item: store.update(item[0], depends_on=list(item[1])), amendment.rewire.items())
    def create(node: SwarmNewNode) -> None:
        store.create(task_id=node.task_id, correlation_id=amendment.correlation_id, capability=node.capability,
                     title=node.title, depends_on=list(node.depends_on))
        store.transition(node.task_id, "VALIDATED", actor=actor.principal)
        store.transition(node.task_id, "PLANNED", actor=actor.principal)

    each(create, amendment.add)


def _verdict(record: Record) -> SwarmAmendmentVerdict:
    return SwarmAmendmentVerdict(record.key, record.state, record.data.get("reason", ""))


def propose(plane: Plane, amendment: SwarmAmendment, *, actor: Actor) -> SwarmAmendmentVerdict:
    """Validate and apply. Idempotent per amendment id; any failure leaves the graph as it was."""
    ident(amendment.amendment_id, "amendment_id")
    def check(node: SwarmNewNode) -> None:
        ident(node.task_id, "task_id")
        ident(node.capability, "capability")
        text(node.title, "title", 500)
        bounded(node.depends_on, "depends_on", 100)

    each(check, bounded(amendment.add, "add", 100))
    bounded(amendment.remove, "remove", 100)
    bounded(list(amendment.rewire), "rewire", 100)
    each(lambda deps: bounded(deps, "rewire dependencies", 100), amendment.rewire.values())
    with plane.tx():
        record = plane.create(FEATURE, amendment.amendment_id, {"author": actor.principal})
        if record.data["author"] != actor.principal:
            raise SwarmError(ErrorCode.E_POLICY, "only the author resubmits an amendment")
        if record.state != "proposed":
            return _verdict(record)  # idempotent replay: no re-authorization by current capabilities
        _authorize(plane, amendment, actor)
        record.data["amendment"] = asdict(amendment)
        plane.move(record, "validating", actor=actor.principal)
        reason = _problem(plane, amendment)
        if reason is None:
            try:
                with plane.tx():  # a failed apply rolls back only itself, then records `rejected`
                    _apply(plane, amendment, actor)
            except Exception as exc:  # noqa: BLE001 - any apply failure is a rejected verdict, not an escape
                reason = f"apply failed: {exc}"[:500]
            if reason is None:
                record.data["reason"] = ""
                plane.move(record, "applied", actor=actor.principal)
                plane.emit("swarm.plan.amended", {"amendment_id": record.key, "added": len(amendment.add),
                                                  "removed": len(amendment.remove)}, correlation_id=amendment.correlation_id)
            else:
                record.data["reason"] = reason
                plane.move(record, "rejected", actor=actor.principal)
                plane.emit("swarm.plan.amend_rejected", {"amendment_id": record.key, "reason": reason},
                           correlation_id=amendment.correlation_id)
        else:
            record.data["reason"] = reason
            plane.move(record, "rejected", actor=actor.principal)
            plane.emit("swarm.plan.amend_rejected", {"amendment_id": record.key, "reason": reason},
                       correlation_id=amendment.correlation_id)
    return _verdict(record)


def rebase(plane: Plane, amendment_id: str, *, actor: Actor) -> SwarmAmendmentVerdict:
    """The author takes a rejected amendment back to `proposed` to resubmit it against the current revision."""
    with plane.tx():
        record = plane.require(FEATURE, amendment_id)
        if record.data["author"] != actor.principal:
            raise SwarmError(ErrorCode.E_POLICY, "only the author rebases")
        plane.move(record, "proposed", actor=actor.principal)
    return _verdict(record)
