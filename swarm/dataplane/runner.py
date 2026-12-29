"""The data plane at the runner's lifecycle points. Built only when something is configured; a failing hook is logged
and never stops a dispatch.
"""
from __future__ import annotations

import collections
import logging
import os
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeVar

from .. import substrate_tee
from ..blast_radius import prepare_slice_worktree
from ..errors import SwarmError
from ..manifest import get_agent
from ..taskstore import TaskStore
from . import fleet, hedge, outbox, relay, subagents, triggers
from .config import Settings, settings
from .core import Actor, Plane, each
from .remote import Remote

_LOG = logging.getLogger(__name__)
_T = TypeVar("_T")

BEAT_S = 10.0
SYNC_S = 15.0
_PASSED = ("IN_REVIEW", "APPROVED", "DONE")
_REDO = ("FAILED", "CHANGES_REQUESTED", "RETRY")


class Watch(Protocol):
    def stop(self, reason: str) -> None: ...


@dataclass(frozen=True)
class HedgeWin:
    attempt_id: str
    worktree: Path
    branch: str
    text: str
    meta: dict[str, Any]
    result: dict[str, Any]


#: (task, agent, worktree, watch) -> (text, meta, validated result or None)
RunSession = Callable[[dict[str, Any], dict[str, Any], Path, Any], tuple[str, dict[str, Any], "dict[str, Any] | None"]]


@dataclass
class _Flight:
    agent: str
    attempt: int
    subagent: str
    started: float
    watch: Watch | None = None
    hedge: tuple[str, str, Watch, threading.Thread] | None = None  # attempt id, agent, watch, thread
    region_beat: float = 0.0


def _clean(tree: Path) -> bool:
    """True when everything the attempt wrote in `tree` is committed: only then can its branch carry the work."""
    proc = subprocess.run(["git", "-C", str(tree), "status", "--porcelain"], capture_output=True, text=True,
                          timeout=60, check=False)
    return proc.returncode == 0 and not proc.stdout.strip()


class RunnerPlane:
    def __init__(self, config: Settings, *, repo: Path, store_path: Path, correlation_id: str, task_timeout_s: float,
                 runtime: str, run_session: RunSession | None = None, new_watch: Callable[[], Watch] | None = None,
                 env: Mapping[str, str] | None = None, remote: Remote | None = None) -> None:
        self.config, self.repo, self.store_path, self.corr = config, repo, store_path, correlation_id
        self.env: Mapping[str, str] = os.environ if env is None else env
        self.run_session, self.new_watch = run_session, new_watch
        self.remote = remote or (Remote(repo, self.env) if config.remote else None)
        self.host = config.host or substrate_tee.replica_id(self.env)
        self.project = substrate_tee.repo_slug(repo)[:128]
        self.flights: dict[str, _Flight] = {}
        self.won: dict[str, HedgeWin] = {}
        self.failures: dict[str, str] = {}
        self.fair: fleet.FairShare | None = None
        self.regions: fleet.Regions | None = None
        if self.remote is not None and "fairshare" in config.remote:
            self.fair = fleet.FairShare(self.remote, self.host, self.project, runtime, int(task_timeout_s * 2))
        if self.remote is not None and "regions" in config.remote and "/" in self.project:
            self.regions = fleet.Regions(self.remote, self.host, self.project)
        self.hitl: relay.HitlRelay | None = None
        self._graph: str | None = None
        self._hedge_lock = threading.Lock()
        self._synced = 0.0
        self._local = threading.local()
        self._halt = threading.Event()
        self._beater: threading.Thread | None = None

    # -- plumbing
    def plane(self) -> Plane:
        """One data plane per thread: sqlite connections do not cross threads."""
        plane: Plane | None = getattr(self._local, "plane", None)
        if plane is None:
            plane = self._local.plane = Plane(TaskStore(self.store_path), correlation_id=self.corr)
        return plane

    def graph_id(self) -> str | None:
        if self._graph is None and self.remote is not None:
            self._graph = substrate_tee.lookup_graph_id(self.corr, root=self.repo, env=self.env)
        return self._graph

    def session_id(self, agent: str) -> str:
        graph = self.graph_id()
        return substrate_tee.session_id(agent, graph, self.env) if graph else f"{agent}@{self.host}:{self.corr}"

    def _safe(self, what: str, call: Callable[[], _T]) -> _T | None:
        try:
            return call()
        except Exception:  # noqa: BLE001 - the data plane is additive; the runner's own rules still hold
            _LOG.warning("data plane %s failed", what, exc_info=True)
            return None

    def _on(self, trigger: str) -> bool:
        return trigger in self.config.triggers

    # -- run
    def start(self) -> None:
        self.plane()
        if self.remote is not None and "contract" in self.config.remote:
            remote = self.remote
            self._safe("contract check", lambda: relay.verify_contract(
                self.plane(), remote, run_id=self.graph_id() or self.corr, host=self.host))
        if self._on("subagents") or self.regions is not None:
            self._beater = threading.Thread(target=self._beats, name="swarm-dataplane-beat", daemon=True)
            self._beater.start()

    def _beats(self) -> None:
        collections.deque((self._safe("heartbeat", self.beat) for _ in iter(lambda: self._halt.wait(BEAT_S), True)),
                          maxlen=0)

    def beat(self) -> None:
        each(lambda item: self._beat(*item), list(self.flights.items()))

    def _beat(self, task_id: str, flight: _Flight) -> None:
        if self._on("subagents"):
            with suppress(SwarmError):  # adopted or orphaned: this runner is fenced out
                subagents.heartbeat(self.plane(), flight.subagent, actor=Actor(flight.agent), epoch=1)
        if self.regions is not None and time.monotonic() - flight.region_beat >= fleet.REGION_TTL_S / 3:
            flight.region_beat = time.monotonic()
            self.regions.beat(task_id, flight.agent, self.graph_id())

    def tick(self) -> None:
        """Once per scheduling pass, before tasks are selected."""
        plane = self.plane()
        if self._on("pools"):
            self._safe("pool supervision", lambda: triggers.supervise_pools(plane, self.corr))
        if self._on("bids"):
            self._safe("bid round", lambda: triggers.bid_rounds(plane, self.corr))
        if self._on("lanes"):
            self._safe("lane offers", lambda: triggers.offer_lanes(plane, self.corr))
        if self._on("hedge"):
            each(lambda task_id: self._safe("hedge", lambda: self._hedge(task_id)), list(self.flights))
        if self.remote is not None and time.monotonic() - self._synced >= SYNC_S:
            self._synced = time.monotonic()
            self.sync()

    def sync(self) -> None:
        remote, plane = self.remote, self.plane()
        if remote is None:
            return
        if "export" in self.config.remote:
            self._safe("transition export", lambda: outbox.export_transitions(
                plane, remote, host=self.host, store_id=outbox.store_id(plane)))
        graph = self.graph_id()
        if graph is None:
            return
        if self.config.remote & {"events", "runroot"}:
            self._safe("gate export", lambda: outbox.export_gates(
                plane, remote, correlation_id=self.corr, graph_id=graph, store_id=outbox.store_id(plane)))
        if "hitl" in self.config.remote:
            self._safe("question relay", lambda: self._relay(remote, graph))

    def _relay(self, remote: Remote, graph: str) -> None:
        if self.hitl is None:
            self.hitl = relay.hitl_relay(remote, self.env, path=self.config.hitl_store,
                                         approver=self.config.hitl_approver, graph_id=graph, project=self.project)
        self.hitl.sync()
        self._bus_waits(self.hitl.store.ledger_view().items)

    def _bus_note(self, item: Any, held: Any) -> dict[str, Any]:
        """The bus_wait note for an OPEN item, preserving the held record's project/sla/created_s across restarts."""
        held = held if isinstance(held, dict) else None
        if held is not None and held.get("item_id") == item.id:
            note = dict(held)
            note.setdefault("project", self.project or "swarm")
            note.setdefault("sla_class", "standard")
            note.setdefault("created_s", time.time())
            note.setdefault("published", True)
            return note
        return {"item_id": item.id,
                "project": (held or {}).get("project") or self.project or "swarm",
                "sla_class": (held or {}).get("sla_class") or "standard",
                "created_s": time.time(), "published": True}

    def _bus_waits(self, items: Any) -> None:
        """Sync every item's bus_wait note in one query; only tasks that change are written."""
        store = self.plane().store
        items = list(items)
        if not items:
            return
        marks = ",".join("?" for _ in items)
        rows = store.conn.execute(
            f"SELECT task_id, notes FROM tasks WHERE correlation_id=? AND task_id IN ({marks})",
            (self.corr, *[item.id for item in items])).fetchall()
        notes = {str(tid): json.loads(raw or "{}") for tid, raw in rows}
        for item in items:
            if item.id not in notes:
                continue
            held = notes[item.id].get("bus_wait")
            if item.status == "OPEN":
                note = self._bus_note(item, held)
                if note != held:
                    store.set_notes(item.id, bus_wait=note)
            elif isinstance(held, dict) and held.get("item_id") == item.id:
                store.set_notes(item.id, bus_wait=None)

    def _bus_wait(self, item: Any) -> None:
        """A task whose question is on the bus waits on the bus (the `bus_wait` record of `swarm.waiting`)."""
        self._bus_waits([item])

    # -- one dispatch
    def admit(self, task: dict[str, Any], agent: str) -> str | None:
        """Why a selected task must wait for the fleet, or None."""
        task_id = str(task["task_id"])
        if self.regions is not None:
            regions = self.regions
            why = self._safe("region lease", lambda: regions.admit(task, self.session_id(agent), agent))
            if why:
                return why
        if self.fair is not None:
            fair = self.fair
            why = self._safe("fair share", lambda: fair.admit(
                task_id, running=len(set(self.flights) | set(fair.local) | set(fair.tickets))))
            if why:
                self._release_region(task_id, agent)
                return why
        return None

    def _release_region(self, task_id: str, agent: str) -> None:
        if self.regions is not None:
            regions = self.regions
            self._safe("region release", lambda: regions.release(task_id, agent))

    def unsubmitted(self, task_id: str, agent: str) -> None:
        self._release_region(task_id, agent)
        if self.fair is not None:
            fair = self.fair
            self._safe("ticket return", lambda: fair.release(task_id))

    def dispatched(self, task: dict[str, Any], agent: str) -> None:
        task_id, attempt = str(task["task_id"]), int(task["attempt"])
        flight = _Flight(agent, attempt, f"{task_id}.a{attempt}.{uuid.uuid4().hex[:8]}", time.monotonic(),
                         region_beat=time.monotonic())
        self.flights[task_id] = flight
        if self._on("subagents"):
            self._safe("subagent registration", lambda: subagents.register(
                self.plane(), flight.subagent, actor=Actor(agent), session=self.session_id(agent), node_id=task_id))
        if self._on("pools"):
            self._safe("pool claim", lambda: triggers.pool_dispatched(self.plane(), self.corr, task_id))

    def context(self, task_id: str, agent: str) -> str:
        graph = self.graph_id()
        if self.remote is None or graph is None or "handover" not in self.config.remote:
            return ""
        remote = self.remote
        return self._safe("handover read", lambda: fleet.handover_context(remote, graph, task_id, agent)) or ""

    def watching(self, task_id: str, watch: Watch) -> None:
        flight = self.flights.get(task_id)
        if flight is not None:
            flight.watch = watch

    def attempt_ended(self, task_id: str, agent: str, state: str, note: str) -> None:
        """Called while the producer still holds the node: package its context for whoever takes the task next."""
        def offer() -> None:
            graph = self.graph_id()
            if self.remote is not None and graph is not None and "handover" in self.config.remote and state in _REDO:
                assert self.remote is not None
                fleet.package_handover(self.remote, graph, task_id, agent, self.session_id(agent), note)

        self._safe("handover offer", offer)

    def finished(self, task_id: str, agent: str, outcome: str, reason: str) -> None:
        flight = self.flights.pop(task_id, None)
        self.unsubmitted(task_id, agent)
        if flight is None or outcome == "SKIPPED":
            return
        ok = outcome in _PASSED
        if flight.hedge is not None:
            self._safe("hedge settlement", lambda: self._end_hedge(task_id, flight))
        if self._on("subagents"):
            self._safe("subagent result", lambda: subagents.deliver_result(
                self.plane(), flight.subagent, outcome, actor=Actor(flight.agent), epoch=1))
        # BLOCKED, CHANGES_REQUESTED and CANCELLED are answers, not crashes: they spend no restart budget
        if self._on("pools") and (ok or outcome == "FAILED"):
            self._safe("pool exit", lambda: triggers.pool_finished(
                self.plane(), self.corr, task_id, ok=ok, result=reason or outcome))
        self._unit(task_id, flight, ok, reason)

    def _unit(self, task_id: str, flight: _Flight, ok: bool, reason: str) -> None:
        graph = self.graph_id()
        if self.remote is None or graph is None or "events" not in self.config.remote:
            return
        remote = self.remote
        code = reason.partition(":")[0]
        failure = self.failures.get(task_id, "none") if ok else (code if code.startswith("E-") else "unclassified")
        self.failures[task_id] = failure
        pool = self._safe("pool lookup", lambda: triggers.pool_of(self.plane().store, self.corr, task_id)) or self.corr
        self._safe("unit event", lambda: remote.publish(
            "fanout.unit", f"unit {task_id} {'succeeded' if ok else 'failed'}",
            {"pool_id": pool, "failure_class": failure, "unit_id": task_id, "outcome": "succeeded" if ok else "failed"},
            graph_id=graph, node_id=task_id,
            key=f"fanout:{outbox.store_id(self.plane())}:{task_id}:a{flight.attempt}"))

    # -- hedging
    def _hedge(self, task_id: str) -> None:
        flight, plane = self.flights.get(task_id), self.plane()
        if flight is None or flight.hedge is not None or self.run_session is None or self.new_watch is None:
            return
        task = plane.store.get(task_id)
        notes = task["notes_json"]
        # only a worktree lane's result can be landed from another branch, and a gate script never runs for a hedge
        if notes.get("isolate") != "worktree" or notes.get("gate"):
            return
        if time.monotonic() - flight.started <= hedge.expected_seconds(plane, task) or not hedge.critical(plane, task):
            return
        name = f"{task_id}-a{flight.attempt}"
        branch = f"hedge/{name}"
        tree = prepare_slice_worktree(self.repo, self.store_path.parent / "worktrees" / f"hedge-{name}", branch)
        plane.store.update(task_id, assigned_to=flight.agent)  # the primary attempt is this agent's to report
        started = hedge.start(plane, task_id, actor=triggers.RUNNER, agent_id=flight.agent, worktree=tree)
        if started is None:
            return
        attempt_id, watch = started.attempts[-1], self.new_watch()
        racer = {**task, "notes_json": {**notes, "branch": branch}}
        thread = threading.Thread(target=self._race, args=(racer, flight, attempt_id, tree, watch), daemon=True)
        flight.hedge = (attempt_id, flight.agent, watch, thread)
        thread.start()

    def _race(self, task: dict[str, Any], flight: _Flight, attempt_id: str, tree: Path, watch: Watch) -> None:
        task_id, run = str(task["task_id"]), self.run_session
        assert run is not None
        got = self._safe("hedge session", lambda: run(task, get_agent(flight.agent), tree, watch))
        if got is not None and got[2] is not None and got[2].get("state") == "IN_REVIEW" and \
                self._safe("hedge tree check", lambda: _clean(tree)):
            with self._hedge_lock:
                primary = flight.watch
                if self.flights.get(task_id) is flight and primary is not None:
                    self.won[task_id] = HedgeWin(attempt_id, tree, str(task["notes_json"]["branch"]), got[0], got[1], got[2])
                    primary.stop(f"hedge: superseded by {attempt_id}")

    def take_hedge(self, task_id: str) -> HedgeWin | None:
        """The hedge's result, for the primary's thread to apply; the primary attempt is then out of the race."""
        with self._hedge_lock:
            win = self.won.pop(task_id, None)
        flight = self.flights.get(task_id)
        if win is not None and flight is not None:
            def settle() -> None:
                # Only a task still in progress can take the hedge result (the caller applies it
                # only then); a task that moved on discards the win, so the hedge is settled as
                # failed (racing -> single) rather than recorded as the winner that blocks merging.
                if self.plane().store.get(task_id)["state"] == "IN_PROGRESS":
                    hedge.superseded(self.plane(), task_id, win.attempt_id, actor=Actor(flight.agent))
                    # The stopped primary will never ack its own cancel (this thread applies the win for
                    # it): ack here or the record stays settled with a pending cancel forever.
                    hedge.acknowledge_cancel(self.plane(), task_id, hedge.PRIMARY, actor=Actor(flight.agent))
                else:
                    hedge.failed(self.plane(), task_id, win.attempt_id, actor=Actor(flight.agent))

            self._safe("hedge win", settle)
            flight.hedge = None
        return win

    def _end_hedge(self, task_id: str, flight: _Flight) -> None:
        assert flight.hedge is not None
        attempt_id, agent, watch, thread = flight.hedge
        with self._hedge_lock:
            self.won.pop(task_id, None)
            watch.stop("hedge: superseded by the primary attempt")
        thread.join(timeout=10)
        with self._hedge_lock:
            self.won.pop(task_id, None)
        hedge.failed(self.plane(), task_id, attempt_id, actor=Actor(agent))

    # -- end of run
    def close(self, *, complete: bool) -> dict[str, str]:
        """Flush, seal and merge. Returns what happened, for the run log."""
        self._halt.set()
        report: dict[str, str] = {}
        each(lambda item: self.unsubmitted(item[0], item[1].agent), list(self.flights.items()))
        if self._on("merge") and self.config.merge_base and self.config.merge_gate and complete:
            batch = self._safe("merge batch", lambda: triggers.merge_branches(
                self.plane(), self.repo, self.corr, base=self.config.merge_base, gate=self.config.merge_gate,
                checked=self._checked))
            if batch is not None:
                report["merge"] = f"merged={list(batch.merged)} ejected={list(batch.ejected)}"
        self.sync()
        graph, remote = self.graph_id(), self.remote
        if complete and graph is not None and remote is not None and "runroot" in self.config.remote:
            report["run_root"] = self._safe("run root", lambda: relay.seal_run(remote, graph)) or "pending:error"
        return report

    def _checked(self, branch: str, head: str, tip: str, passed: bool) -> None:
        graph, remote = self.graph_id(), self.remote
        if remote is None or graph is None or "events" not in self.config.remote:
            return
        sid = outbox.store_id(self.plane())
        got = remote.query("CF-CORE-12", "stack", {"repo": self.project, "branch": branch, "head": head})
        stack = str((got.body.get("result") or {}).get("digest") or tip) if got.ok else tip
        outcome = "passed" if passed else "failed"
        remote.publish("train.check", f"train check {branch} {outcome}",
                       {"repo": self.project, "head": head, "stack": stack, "outcome": outcome},
                       graph_id=graph, key=f"train:{sid}:{head[:40]}:{stack[:40]}:{outcome}")


def from_env(*, repo: Path, store_path: Path, correlation_id: str, task_timeout_s: float, runtime: str,
             run_session: RunSession, new_watch: Callable[[], Watch],
             env: Mapping[str, str] | None = None) -> RunnerPlane | None:
    config = settings(env)
    if not config:
        return None
    return RunnerPlane(config, repo=repo, store_path=store_path, correlation_id=correlation_id,
                       task_timeout_s=task_timeout_s, runtime=runtime, run_session=run_session, new_watch=new_watch, env=env)
