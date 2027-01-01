"""Command surface of the data plane: `python3 -m swarm.dataplane <operation> --args '<json>'`.

The caller's identity is taken from the process, never from the arguments: an agent session is its `SWARM_AGENT`, which
is attributable, not unforgeable, among agents sharing an OS account (docs/substrate-workspace.md). A human is an
interactive terminal outside any agent session that also presents the operator key (`SWARM_OPERATOR_KEY`), checked
against a digest file another account owns (`/etc/agent-swarm/operator.sha256`; no variable moves it).
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import hmac
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..errors import ErrorCode, SwarmError
from ..hitl_ledger_store import AnswerRequest, HitlLedgerClient, HitlLedgerStore, answer_approval_token
from ..hitl_queue_answer import queue_idempotency_key
from ..manifest import get_agent
from ..taskstore import TaskStore
from . import (amendments, bids, budget, hedge, lanes, merge_queue, phase_regions, priorgraph, quarantine, realm, relay,
               replay, snapshots, statechart, subagents, supervision)
from .config import OPERATOR_KEY_ENV, settings
from .core import CHARTS, Actor, Plane
from .remote import Remote

_AGENT_MARKERS = ("SWARM_AGENT", "SWARM_AGENT_SESSION", "SWARM_CHILD", "SWARM_TASK_ID")
_MAX_ARGS = 262_144
_OPERATOR_DIGEST = "/etc/agent-swarm/operator.sha256"


def _operator() -> bool:
    """The presented key matches a digest this account could not have written."""
    key = os.environ.get(OPERATOR_KEY_ENV)
    if not key:
        return False
    try:
        with open(_OPERATOR_DIGEST, encoding="ascii") as handle:  # stat the opened file: it can be swapped in between
            info = os.fstat(handle.fileno())
            if info.st_uid == os.getuid() or info.st_mode & 0o022:
                return False
            expected = handle.read().strip()
    except (OSError, UnicodeDecodeError):
        return False
    return hmac.compare_digest(hashlib.sha256(key.encode()).hexdigest().encode(), expected.encode())


def current_actor() -> Actor:
    human = not any(os.environ.get(name) for name in _AGENT_MARKERS) and sys.stdin.isatty() and _operator()
    name = os.environ.get("SWARM_AGENT")
    if not name:
        return Actor("operator" if human else "", human)
    try:  # sessions export the slug; records and checks use agent ids
        return Actor(str(get_agent(name)["id"]), human)
    except KeyError:
        return Actor(name, human)


Operation = Callable[[Plane, Actor, dict[str, Any]], object]


def _controller(who: Actor) -> None:
    """Operations that write a verdict or spend, run a command or take charge of dispatch: the orchestrator or a human
    only. As for specialist assignments (scripts/orch_assign.py), a session the runner started is not the orchestrator."""
    child = any(os.environ.get(name) == "1" for name in ("SWARM_CHILD", "SWARM_AGENT_SESSION"))
    if not (who.human or (who.principal == "A01" and not child)):
        raise SwarmError(ErrorCode.E_POLICY, "this operation is for the orchestrator or a human")


def _verdict(plane: Plane, actor: Actor, a: dict[str, Any]) -> object:
    _controller(actor)
    return phase_regions.apply_verdict(plane, **a)


def _hold(plane: Plane, actor: Actor, a: dict[str, Any]) -> object:
    _controller(actor)  # a hold stops the phase for everyone; phases record no owner who could also ask
    return phase_regions.hold(plane, actor=actor, **a)


def _unhold(plane: Plane, actor: Actor, a: dict[str, Any]) -> object:
    _controller(actor)  # a runner-started session shares the orchestrator's principal
    return phase_regions.release(plane, actor=actor, **a)


def _settle(plane: Plane, actor: Actor, a: dict[str, Any]) -> object:
    _controller(actor)
    return budget.settle(plane, **a)


def _release(plane: Plane, actor: Actor, a: dict[str, Any]) -> object:
    _controller(actor)
    return budget.release(plane, **a)


def _amend(plane: Plane, actor: Actor, a: dict[str, Any]) -> object:
    add = tuple(amendments.SwarmNewNode(**{**n, "depends_on": tuple(n.get("depends_on", ()))}) for n in a.pop("add", []))
    return amendments.propose(plane, amendments.SwarmAmendment(add=add, remove=tuple(a.pop("remove", ())), **a), actor=actor)


def _snapshot(plane: Plane, actor: Actor, a: dict[str, Any]) -> object:
    snapshots.save_snapshot(plane, snapshots.SwarmActorSnapshot(
        a["actor_id"], a["mailbox_seq"], a.get("chart_version", snapshots.CHART_VERSION), tuple(a["pending_joins"]),
        tuple((t, at) for t, at in a.get("timers", []))), actor=actor)
    return None


def _merge_enqueue(plane: Plane, actor: Actor, a: dict[str, Any]) -> object:
    _controller(actor)
    return merge_queue.enqueue(plane, Path(a.pop("repo")), actor=actor, **a)


def _supervise(plane: Plane, actor: Actor, a: dict[str, Any]) -> object:
    _controller(actor)  # the first supervisor of a pool is its coordinator for good
    return supervision.supervise(plane, actor=actor, **a)


def _hedge_start(plane: Plane, actor: Actor, a: dict[str, Any]) -> object:
    _controller(actor)
    return hedge.start(plane, actor=actor, **a)


def _realm_offer(plane: Plane, actor: Actor, a: dict[str, Any]) -> object:
    _controller(actor)
    return realm.offer(plane, **a)


def _merge_run(plane: Plane, actor: Actor, a: dict[str, Any]) -> object:
    _controller(actor)
    repo = Path(a["repo"])
    gate = merge_queue.command_gate(repo, a["gate"])
    return merge_queue.run_batch(plane, repo, a["base"], gate, actor=actor)


def _answer(plane: Plane, actor: Actor, a: dict[str, Any]) -> object:
    """A human's answer to a queued question: the local ledger first, then the Substrate bus is told."""
    if not actor.human:
        raise SwarmError(ErrorCode.E_POLICY, "only human principals answer")
    config = settings()
    if "hitl" not in config.remote:
        raise SwarmError(ErrorCode.E_INPUT, "SWARM_DATAPLANE_REMOTE does not include hitl")
    store = HitlLedgerStore(config.hitl_store)
    relay_ = relay.hitl_relay(Remote(Path.cwd()), os.environ, path=config.hitl_store, approver=config.hitl_approver,
                              graph_id="", project="")
    item_id, answer = str(a["item_id"]).strip(), str(a["answer"]).strip()
    key = queue_idempotency_key(item_id)
    proof = answer_approval_token(relay_.signing_key, config.hitl_approver, item_id=item_id, answer=answer,
                                  idempotency_key=key, store_id=str(store.path.resolve()))
    client = HitlLedgerClient(store, relay.SubstrateAnswerTransport(store, relay_.remote))
    return client.record_answer(AnswerRequest(item_id, answer, config.hitl_approver, key, proof))


def _priors(plane: Plane, actor: Actor, a: dict[str, Any]) -> object:
    return priorgraph.planning_priors(str(a["goal"]), str(a.get("repo", ".")))


OPERATIONS: dict[str, Operation] = {
    "chart.start": lambda p, who, a: statechart.start(p, actor=who, **a),
    "chart.fold": lambda p, who, a: statechart.fold(p),
    "chart.replay": lambda p, who, a: statechart.replay(p, actor=who),
    "chart.enable": lambda p, who, a: statechart.enable(p, actor=who),
    "chart.send": lambda p, who, a: statechart.send(p, actor=who, **a),
    "chart.project": lambda p, who, a: statechart.project(p.store, **a),
    "phase.hold": _hold,
    "phase.release": _unhold,
    "phase.verdict": _verdict,
    "phase.regions": lambda p, who, a: phase_regions.regions(p, **a),
    "pool.supervise": _supervise,
    "pool.exit": lambda p, who, a: supervision.child_exit(p, actor=who, **a),
    "pool.claim": lambda p, who, a: supervision.claim_replacement(p, actor=who, **a),
    "subagent.register": lambda p, who, a: subagents.register(p, actor=who, **a),
    "subagent.heartbeat": lambda p, who, a: subagents.heartbeat(p, actor=who, **a),
    "subagent.adopt": lambda p, who, a: subagents.adopt(p, actor=who, **a),
    "subagent.result": lambda p, who, a: subagents.deliver_result(p, actor=who, **a),
    "subagent.orphans": lambda p, who, a: subagents.sweep(p),
    "snapshot.post": lambda p, who, a: snapshots.post(p, actor=who, **a),
    "snapshot.save": _snapshot,
    "snapshot.restore": lambda p, who, a: snapshots.restore(p, actor=who, **a),
    "lane.report": lambda p, who, a: lanes.report_lane(p, actor=who, **a),
    "lane.offer": lambda p, who, a: lanes.offer(p, **a),
    "lane.accept": lambda p, who, a: lanes.accept(p, actor=who, **a),
    "lane.commit": lambda p, who, a: lanes.commit(p, actor=who, **a),
    "bid.request": lambda p, who, a: bids.request(p, **a),
    "bid.submit": lambda p, who, a: bids.bid(p, actor=who, **a),
    "bid.close": lambda p, who, a: bids.close(p, **a),
    "realm.announce": lambda p, who, a: realm.announce(p, **a),
    "realm.offer": _realm_offer,
    "realm.accept": lambda p, who, a: realm.accept(p, **a),
    "realm.bind": lambda p, who, a: realm.bind(p, **a),
    "realm.return": lambda p, who, a: realm.deliver(
        p, result=realm.SwarmRealmReturn(**{**a["result"], "evidence": tuple(a["result"]["evidence"])}),
        **{k: v for k, v in a.items() if k != "result"}),
    "budget.set": lambda p, who, a: budget.set_limit(p, actor=who, **a),
    "budget.get": lambda p, who, a: budget.view(p, **a),
    "budget.settle": _settle,
    "budget.release": _release,
    "plan.amend": _amend,
    "plan.rebase": lambda p, who, a: amendments.rebase(p, actor=who, **a),
    "plan.revision": lambda p, who, a: amendments.graph_revision(p, **a),
    "hedge.start": _hedge_start,
    "hedge.passed": lambda p, who, a: hedge.passed(p, **a),
    "hedge.failed": lambda p, who, a: hedge.failed(p, actor=who, **a),
    "hedge.ack": lambda p, who, a: hedge.acknowledge_cancel(p, actor=who, **a),
    "quarantine.diagnose": lambda p, who, a: quarantine.diagnose(p, actor=who, **a),
    "quarantine.release": lambda p, who, a: quarantine.release(p, actor=who, **a),
    "quarantine.get": lambda p, who, a: quarantine.view(p, **a),
    "merge.enqueue": _merge_enqueue,
    "merge.run": _merge_run,
    "replay.assemble": lambda p, who, a: replay.assemble(p, **a),
    "replay.open": lambda p, who, a: replay.open_cursor(p, actor=who, **a),
    "replay.frame": lambda p, who, a: replay.frame(p, **a),
    "replay.release": lambda p, who, a: replay.release_cursor(p, actor=who, **a),
    "replay.fork": lambda p, who, a: replay.fork(p, actor=who, **a),
    "hitl.answer": _answer,
    "priorgraph.query": _priors,
}


def plain(value: object) -> object:
    """`json.dumps` default for what operations return."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    raise TypeError(f"not serialisable: {type(value).__name__}")


def run_operation(plane: Plane, actor: Actor, name: str, args: dict[str, Any]) -> object:
    """One operation (or `list`) as `actor`; the entrypoint decides who that is."""
    if name == "list":
        return {f: [{"key": key, "state": state} for key, state in plane.summaries(f)] for f in CHARTS}
    return OPERATIONS[name](plane, actor, args)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m swarm.dataplane")
    parser.add_argument("operation", choices=["list", *sorted(OPERATIONS)])
    parser.add_argument("--args", default="{}", help="JSON object of the operation's arguments")
    parser.add_argument("--root", default=None)
    options = parser.parse_args(argv)
    try:
        if len(options.args) > _MAX_ARGS:
            raise SwarmError(ErrorCode.E_INPUT, "--args is too large")
        args = json.loads(options.args)
        if not isinstance(args, dict):
            raise SwarmError(ErrorCode.E_INPUT, "--args must be a JSON object")
        with TaskStore(root=options.root) as store:
            out = run_operation(Plane(store), current_actor(), options.operation, args)
        print(json.dumps({"status": "ok", "result": out}, default=plain))
        return 0
    except SwarmError as exc:
        print(json.dumps({"status": "error", "error": exc.to_dict()}))
        return 1
    except (KeyError, TypeError, ValueError) as exc:
        print(json.dumps({"status": "error", "error": SwarmError(ErrorCode.E_INPUT, f"bad arguments: {exc}").to_dict()}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
