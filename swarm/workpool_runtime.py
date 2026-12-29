"""The Workpool runtime: the execution wiring ``swarm.workpool`` promises.

``swarm/workpool.py`` is the decomposition + FSM record only; its docstring
says formation and execution wiring live here. Until this module, nothing
executed a Workpool: the record's waves could only be run wave-by-wave, in
barrier order, by hand. This runtime is that wiring — it drives a pool's
lanes through the production execution pool (``scripts/swarm_run.py``'s
``WorkerPool``) with the programme's frozen threading model (design §B):

* bounded concurrency — at most ``capacity`` lanes in flight, where capacity
  is the pool's recorded capacity resolved through
  ``swarm.subagent_lifecycle.resolve_max_parallel`` (``SWARM_MAX_PARALLEL``
  else 4, hard ceiling 32); the AIMD limiter (``swarm.limiter.AimdLimiter``)
  governs admission below that cap, exactly as the Scheduler's does;
* per-agent caps — an agent's lanes never exceed its ``agents.json``
  ``max_parallel`` (``swarm.subagent_lifecycle.agent_max_parallel``);
* backpressure — lanes wait in a bounded queue; a submission that would
  exceed ``capacity + queue_bound`` is REFUSED with a recorded reason
  (``E-CAPACITY``), never silently dropped and never spawned past the limit;
* cancellation — a cooperative cancel flag first (the lane's
  ``LaneContext``), then, for a lane that registered a process group,
  process-group SIGTERM -> SIGKILL escalation after the graces, with the
  steps taken recorded per task;
* isolation — one lane's failure or cancellation is captured in that lane's
  own outcome and never mutates a sibling's; lanes declaring the same
  worktree never run at the same time (one worktree per lane).

Every lane reaches a recorded terminal outcome (``completed``, ``failed``,
``cancelled``, ``refused`` or ``skipped`` — a lane whose dependency did not
complete is skipped with the reason named, not lost). When the runtime is
bound to a Task Store workpool record, it drives that record's FSM
(formed -> dispatching -> running -> joining -> completed / failed /
cancelled) and writes refusals and cancellations to the pool's audit trail
(``TaskStore.note_workpool``).

The server surface (PR-1, ``crates/gsd-server``) dispatches into the same
Task Store this runtime reads its pool record from; the runtime is the
Python-side execution the server's dispatch ultimately forms pools through
(design §A wrap integration points).
"""
from __future__ import annotations

import importlib
import os
import signal
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from itertools import takewhile
from typing import Any, Callable, Iterable

from .errors import ErrorCode, SwarmError
from .limiter import AimdLimiter, detect_rate_limit
from .subagent_lifecycle import agent_max_parallel, resolve_max_parallel
from .workpool import PoolEvent, PoolState, waves_from_dependencies
from .continuum import kernel

__all__ = [
    "LaneCancelled",
    "LaneContext",
    "LaneOutcome",
    "LaneTask",
    "PoolRunResult",
    "Refusal",
    "WorkpoolRuntime",
    "form_workpool",
]

#: How many lanes may wait for a slot, per unit of capacity, when no explicit
#: queue bound is given (SWARM_WORKPOOL_QUEUE_BOUND overrides the total).
QUEUE_BOUND_PER_CAPACITY = 4

TERMINAL_LANE_STATES = frozenset({"completed", "failed", "cancelled", "refused", "skipped"})


class LaneCancelled(Exception):
    """Raised by ``LaneContext.checkpoint`` inside a lane whose cancel flag is set."""


@dataclass(frozen=True)
class LaneTask:
    """One lane of work: a callable taking its ``LaneContext``.

    ``depends_on`` names lanes that must complete before this lane may run.
    ``worktree`` is the lane's worktree identity: two lanes naming the same
    worktree never execute concurrently.
    """

    task_id: str
    fn: Callable[["LaneContext"], Any]
    agent_id: str | None = None
    depends_on: tuple[str, ...] = ()
    worktree: str | None = None


@dataclass
class LaneOutcome:
    """The recorded terminal state of one lane."""

    task_id: str
    status: str  # one of TERMINAL_LANE_STATES
    result: Any = None
    error: str | None = None
    refusal_reason: str | None = None
    cancel_steps: tuple[str, ...] = ()
    started_at: float | None = None
    finished_at: float | None = None


@dataclass(frozen=True)
class Refusal:
    """A submission refused at saturation, with its recorded reason."""

    task_id: str
    reason: str
    at: float


@dataclass
class PoolRunResult:
    """The recorded outcome of a runtime's lanes, as of ``join``/``run``."""

    outcomes: dict[str, LaneOutcome]
    refusals: list[Refusal]
    max_in_flight_observed: int
    capacity: int

    def _count(self, status: str) -> int:
        return sum(1 for o in self.outcomes.values() if o.status == status)

    @property
    def completed(self) -> int:
        return self._count("completed")

    @property
    def failed(self) -> int:
        return self._count("failed")

    @property
    def cancelled(self) -> int:
        return self._count("cancelled")

    @property
    def refused(self) -> int:
        return self._count("refused")

    @property
    def skipped(self) -> int:
        return self._count("skipped")

    @property
    def ok(self) -> bool:
        return all(o.status == "completed" for o in self.outcomes.values())


class LaneContext:
    """A running lane's handle on the runtime: cancel flag + process group.

    Lane code cooperates by calling ``checkpoint()`` (raises
    ``LaneCancelled`` once cancellation is requested) or by polling
    ``cancelled()``. A lane that spawns a process group registers it with
    ``attach_pgid`` so the cancellation ladder can escalate past the flag.
    """

    def __init__(self, runtime: "WorkpoolRuntime", task_id: str) -> None:
        self._runtime = runtime
        self.task_id = task_id
        self.cancel_event = threading.Event()
        self._pgid: int | None = None
        self._lock = threading.Lock()

    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def checkpoint(self) -> None:
        if self.cancel_event.is_set():
            raise LaneCancelled(f"lane {self.task_id} cancelled")

    def attach_pgid(self, pgid: int) -> None:
        """Register the process group this lane's work runs in (its leader's
        pid, from a ``start_new_session`` spawn) for SIGTERM/SIGKILL escalation."""
        with self._lock:
            self._pgid = int(pgid)

    def attach_process(self, proc: Any) -> None:
        """``attach_pgid`` for a ``subprocess.Popen``-shaped object."""
        self.attach_pgid(proc.pid)

    @property
    def pgid(self) -> int | None:
        with self._lock:
            return self._pgid


@dataclass
class _LaneRun:
    task: LaneTask
    ctx: LaneContext
    cancel_reason: str = ""
    cancel_steps: list[str] = field(default_factory=list)


def _kill_group(pgid: int, sig: int) -> None:
    """Process-group signal, via the runner's own helper when importable.

    The runner module is loaded dynamically: scripts/ is not part of the
    typed swarm package, and a static import would drag the whole runner
    into the package's import graph (and its strict type check)."""
    try:
        runner = importlib.import_module("scripts.swarm_run")
        runner.kill_group(pgid, sig)
    except Exception:  # noqa: BLE001 - fall back to the bare syscall
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass


def _default_pool_factory(max_workers: int, name: str) -> Any:
    """The production execution pool: ``scripts/swarm_run.py``'s WorkerPool
    (loaded dynamically — see `_kill_group`)."""
    runner = importlib.import_module("scripts.swarm_run")
    return runner.WorkerPool(max_workers, name)


def form_workpool(store: Any, pool_id: str, correlation_id: str, lanes: Iterable[LaneTask], *,
                  capacity: int | None = None, graph_id: str | None = None,
                  actor: str = "A01") -> Any:
    """Form the Task Store workpool record for `lanes` (waves from their
    dependency edges, capacity resolved through the lifecycle limits)."""
    lane_list = list(lanes)
    waves = waves_from_dependencies(
        [t.task_id for t in lane_list],
        {t.task_id: t.depends_on for t in lane_list},
    )
    return store.create_workpool(
        pool_id, correlation_id, graph_id=graph_id,
        capacity=resolve_max_parallel(capacity), waves=waves, actor=actor,
    )


class WorkpoolRuntime:
    """Executes workpool lanes on the runner's WorkerPool under §B's limits.

    capacity: lanes in flight at most; resolved through
        ``resolve_max_parallel`` (pool record's capacity when `pool` is
        given, else ``SWARM_MAX_PARALLEL`` else 4, ceiling 32).
    queue_bound: lanes allowed to wait for a slot; a ``submit`` past
        ``capacity + queue_bound`` in flight + queued is refused with a
        recorded ``E-CAPACITY`` reason. Default ``4 * capacity``
        (``SWARM_WORKPOOL_QUEUE_BOUND`` overrides).
    store / pool: bind the runtime to a Task Store workpool record — the
        runtime drives its FSM and audits refusals/cancellations to it.
    limiter: the AIMD admission limiter; a fresh ``AimdLimiter(capacity)``
        when not supplied (the Scheduler passes its own, so one run's
        backpressure is one limiter).
    agent_caps: ``{agent_id: max_parallel}`` overrides; agents not named
        resolve from ``agents.json`` and unknown agents are uncapped.
    """

    def __init__(self, *, capacity: int | None = None, queue_bound: int | None = None,
                 store: Any = None, pool: Any = None, limiter: AimdLimiter | None = None,
                 agent_caps: dict[str, int] | None = None,
                 cancel_grace_s: float = 1.0, kill_grace_s: float = 1.0,
                 pool_factory: Callable[[int, str], Any] | None = None,
                 actor: str = "A01") -> None:
        if pool is not None:
            capacity = pool.capacity if capacity is None else capacity
        self.capacity = resolve_max_parallel(capacity)
        if queue_bound is None:
            env = os.environ.get("SWARM_WORKPOOL_QUEUE_BOUND", "").strip()
            queue_bound = int(env) if env.isdigit() and int(env) > 0 else QUEUE_BOUND_PER_CAPACITY * self.capacity
        if int(queue_bound) < 0:
            raise SwarmError(ErrorCode.E_INPUT, f"queue_bound must be >= 0, got {queue_bound}")
        self.queue_bound = int(queue_bound)
        self.store = store
        self.pool = pool
        self.limiter = limiter if limiter is not None else AimdLimiter(self.capacity)
        self._agent_caps = dict(agent_caps or {})
        self.cancel_grace_s = float(cancel_grace_s)
        self.kill_grace_s = float(kill_grace_s)
        self._pool_factory = pool_factory or _default_pool_factory
        self.actor = actor

        self._cond = threading.Condition()
        self._pending: dict[str, LaneTask] = {}
        self._running: dict[str, _LaneRun] = {}
        self._outcomes: dict[str, LaneOutcome] = {}
        self._refusals: list[Refusal] = []
        self._pool_exec: Any = None
        self._dispatcher: threading.Thread | None = None
        self._started = False
        self._pool_cancelled = False
        self._dispatcher_error: BaseException | None = None
        self._fsm_begun = False
        self._fsm_running = False
        self._fsm_finalised = False
        self.max_in_flight_observed = 0

    # ---- limits ----------------------------------------------------------------

    def effective_capacity(self) -> int:
        """Slots admission may fill right now: the cap lowered by the AIMD limiter."""
        return max(1, min(self.capacity, self.limiter.current()))

    def _agent_cap(self, agent_id: str | None) -> int | None:
        if agent_id is None:
            return None
        if agent_id not in self._agent_caps:
            self._agent_caps[agent_id] = agent_max_parallel(agent_id) or 0
        return self._agent_caps[agent_id] or None

    # ---- lifecycle ---------------------------------------------------------------

    def start(self) -> None:
        with self._cond:
            if self._started:
                return
            self._started = True
            self._pool_exec = self._pool_factory(self.capacity, "workpool-runtime")
            self._fsm_begin()
            self._dispatcher = threading.Thread(target=self._dispatch_loop, name="workpool-dispatch", daemon=True)
            self._dispatcher.start()

    def run(self, lanes: Iterable[LaneTask]) -> PoolRunResult:
        """Submit every lane, wait for all of them to reach a terminal
        outcome, finalise the pool FSM, and return the recorded result."""
        lane_list = list(lanes)
        ids = [lane.task_id for lane in lane_list]
        if len(set(ids)) != len(ids):
            raise SwarmError(ErrorCode.E_INPUT, "duplicate lane task_id in run batch")
        known = set(ids)

        dangling = next(
            ((lane, unknown) for lane in lane_list
             if (unknown := [d for d in lane.depends_on if d not in known])),
            None,
        )
        if dangling is not None:
            lane, unknown = dangling
            raise SwarmError(ErrorCode.E_INPUT,
                               f"lane {lane.task_id!r} depends on unknown lanes {unknown}")
        waves_from_dependencies(ids, {lane.task_id: lane.depends_on for lane in lane_list})
        self.start()
        kernel.each(self.submit, lane_list)
        result = self.join()
        self._finalise_fsm()
        return result

    def shutdown(self) -> None:
        with self._cond:
            dispatcher, self._dispatcher = self._dispatcher, None
            self._cond.notify_all()
        if dispatcher is not None:
            dispatcher.join(timeout=5)
        if self._pool_exec is not None:
            self._pool_exec.shutdown(wait=not self._running)
            self._pool_exec = None

    # ---- admission (backpressure) -------------------------------------------------

    def submit(self, lane: LaneTask) -> bool:
        """Admit one lane, or refuse it with a recorded reason.

        Returns True when the lane was queued. A refusal is recorded in
        ``result().refusals``, in the lane's own outcome (status
        ``refused``), and — when bound to a store pool — in the pool's
        audit trail; it is never silently dropped.
        """
        self.start()
        with self._cond:
            if lane.task_id in self._pending or lane.task_id in self._running or lane.task_id in self._outcomes:
                reason = f"E-INPUT: duplicate lane {lane.task_id!r} submitted to this runtime"
                self._record_refusal(lane.task_id, reason)
                return False
            load = len(self._running) + len(self._pending)
            bound = self.effective_capacity() + self.queue_bound
            if load >= bound:
                reason = (f"E-CAPACITY: workpool queue bound reached "
                          f"({load} in flight + queued >= capacity {self.effective_capacity()} "
                          f"+ queue bound {self.queue_bound}); lane {lane.task_id!r} refused")
                self._record_refusal(lane.task_id, reason)
                return False
            self._pending[lane.task_id] = lane
            self._cond.notify_all()
            return True

    def _record_refusal(self, task_id: str, reason: str) -> None:
        self._refusals.append(Refusal(task_id=task_id, reason=reason, at=time.time()))
        self._outcomes[task_id] = LaneOutcome(task_id=task_id, status="refused",
                                              refusal_reason=reason, finished_at=time.time())
        self._note(f"refused {task_id}: {reason}")

    # ---- cancellation ---------------------------------------------------------------

    def cancel(self, task_id: str, reason: str = "") -> bool:
        """Cancel one lane: cooperative flag first, then process-group
        SIGTERM -> SIGKILL for a lane that registered a group. The steps
        taken are recorded on the lane's outcome. Returns False when the
        lane is unknown or already terminal."""
        with self._cond:
            queued = self._pending.pop(task_id, None)
            if queued is not None:
                self._outcomes[task_id] = LaneOutcome(
                    task_id=task_id, status="cancelled", error=reason or "cancelled while queued",
                    cancel_steps=("flag",), finished_at=time.time())
                self._note(f"cancel {task_id}: steps=flag reason={reason or 'cancelled while queued'}")
                self._cond.notify_all()
                return True
            run = self._running.get(task_id)
            if run is None:
                return False
            run.cancel_reason = reason
            run.cancel_steps.append("flag")
            run.ctx.cancel_event.set()
            self._note(f"cancel {task_id}: steps=flag reason={reason or 'cancel requested'}")
            self._cond.notify_all()
        threading.Thread(target=self._escalate, args=(run,), name=f"workpool-cancel-{task_id}",
                         daemon=True).start()
        return True

    def cancel_all(self, reason: str = "") -> None:
        """Cancel the whole pool: every queued lane is cancelled in place and
        every running lane goes through the per-lane ladder."""
        with self._cond:
            self._pool_cancelled = True
            task_ids = list(self._pending) + list(self._running)

        kernel.each(lambda task_id: self.cancel(task_id, reason or "pool cancelled"), task_ids)

    def _settles_within(self, run: _LaneRun, grace_s: float) -> bool:
        """Poll until the lane leaves the running set (True) or ``grace_s`` elapses (False)."""
        def poll(deadline: float) -> float | kernel.Land[bool]:
            if not time.monotonic() < deadline:
                return kernel.Land(False)
            with self._cond:
                if run.task.task_id not in self._running:
                    return kernel.Land(True)
            time.sleep(0.02)
            return deadline

        return kernel.drive(poll, time.monotonic() + grace_s)

    def _escalate(self, run: _LaneRun) -> None:
        """The ladder past the cooperative flag: SIGTERM the lane's process
        group after the cancel grace, SIGKILL after the kill grace, while
        the lane is still running. Steps are appended to the lane's record."""
        if self._settles_within(run, self.cancel_grace_s):
            return
        with self._cond:
            if run.task.task_id not in self._running:
                return
            pgid = run.ctx.pgid
            if pgid is None:
                return  # no process group registered: the flag is the whole ladder for this lane
            run.cancel_steps.append("sigterm")
        _kill_group(pgid, signal.SIGTERM)
        if self._settles_within(run, self.kill_grace_s):
            return
        with self._cond:
            if run.task.task_id not in self._running:
                return
            run.cancel_steps.append("sigkill")
        _kill_group(pgid, signal.SIGKILL)

    # ---- dispatch -------------------------------------------------------------------

    def _dispatch_loop(self) -> None:
        try:
            self._dispatch_loop_inner()
        except BaseException as exc:  # noqa: BLE001 - recorded; join() surfaces it instead of hanging
            with self._cond:
                self._dispatcher_error = exc
                self._cond.notify_all()

    def _dispatch_loop_inner(self) -> None:
        def launch(lane: LaneTask) -> None:
            del self._pending[lane.task_id]
            run = _LaneRun(task=lane, ctx=LaneContext(self, lane.task_id))
            self._running[lane.task_id] = run
            self.max_in_flight_observed = max(self.max_in_flight_observed, len(self._running))
            self._fsm_lane_running()
            self._pool_exec.submit(self._execute, run)

        def dispatch_round() -> kernel.Land[None] | None:
            with self._cond:
                if self._dispatcher is None and not self._pending and not self._running:
                    return kernel.Land(None)
                self._skip_blocked_locked()
                kernel.each(launch, self._ready_locked())
                if not self._pending and not self._running and self._dispatcher is None:
                    return kernel.Land(None)
                self._cond.wait(timeout=0.05)
            return None

        kernel.unfold(dispatch_round)

    def _ready_locked(self) -> list[LaneTask]:
        slots = self.effective_capacity() - len(self._running)
        if slots <= 0:
            return []
        busy_worktrees = {r.task.worktree for r in self._running.values() if r.task.worktree}
        per_agent = Counter(r.task.agent_id for r in self._running.values() if r.task.agent_id)
        ready: list[LaneTask] = []

        def admit(lane: LaneTask) -> None:
            if any(dep not in self._outcomes or self._outcomes[dep].status != "completed"
                   for dep in lane.depends_on):
                return  # dependencies not all complete: not ready (blocked deps are skipped in _skip_blocked_locked)
            if lane.worktree and lane.worktree in busy_worktrees:
                return  # one worktree per lane: a sibling holds it
            cap = self._agent_cap(lane.agent_id)
            if cap is not None and per_agent.get(lane.agent_id or "", 0) >= cap:
                return  # per-agent cap reached
            ready.append(lane)
            if lane.worktree:
                busy_worktrees.add(lane.worktree)
            if lane.agent_id:
                per_agent[lane.agent_id] += 1

        kernel.each(admit, takewhile(lambda _: len(ready) < slots, self._pending.values()))
        return ready

    def _skip_blocked_locked(self) -> None:
        """A lane whose dependency reached a non-completed terminal state can
        never run: record it ``skipped`` with the dependency named."""
        def skip_if_blocked(task_id: str, lane: LaneTask) -> bool:
            blocker = next(
                ((dep, outcome) for dep in lane.depends_on
                 if (outcome := self._outcomes.get(dep)) is not None and outcome.status != "completed"),
                None,
            )
            if blocker is None:
                return False
            dep, outcome = blocker
            self._outcomes[task_id] = LaneOutcome(
                task_id=task_id, status="skipped",
                error=f"dependency {dep} {outcome.status}", finished_at=time.time())
            del self._pending[task_id]
            return True

        def sweep() -> kernel.Land[None] | None:
            # every lane is visited each sweep; a skip can block further lanes, so sweep again
            skipped = [skip_if_blocked(task_id, lane) for task_id, lane in list(self._pending.items())]
            return None if any(skipped) else kernel.Land(None)

        kernel.unfold(sweep)

    def _execute(self, run: _LaneRun) -> None:
        lane = run.task
        with self._cond:
            outcome = self._outcomes.get(lane.task_id)
            if outcome is not None and outcome.status == "cancelled":
                self._running.pop(lane.task_id, None)
                self._cond.notify_all()
                return
        started = time.time()
        status, result, error = "completed", None, None
        try:
            result = lane.fn(run.ctx)
        except LaneCancelled:
            status = "cancelled"
            error = run.cancel_reason or "cancelled"
        except BaseException as exc:  # noqa: BLE001 - one lane's fault is its own outcome, never a sibling's
            status = "failed"
            error = f"{type(exc).__name__}: {exc}"
        if run.ctx.cancel_event.is_set() and status == "completed":
            status = "cancelled"
            error = run.cancel_reason or "cancelled"
            result = None
        with self._cond:
            self._running.pop(lane.task_id, None)
            self._outcomes[lane.task_id] = LaneOutcome(
                task_id=lane.task_id, status=status, result=result, error=error,
                cancel_steps=tuple(run.cancel_steps), started_at=started, finished_at=time.time())
            if status == "failed" and error:
                retry_after = detect_rate_limit(error)
                if retry_after is not None:
                    self.limiter.on_rate_limit(retry_after)
            elif status == "completed":
                self.limiter.on_success()
            self._cond.notify_all()

    # ---- results ----------------------------------------------------------------------

    def join(self, timeout: float | None = None) -> PoolRunResult:
        """Wait until every admitted lane is terminal; return the record."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            def await_lanes() -> kernel.Land[None] | None:
                if not (self._pending or self._running):
                    return kernel.Land(None)
                if self._dispatcher_error is not None:
                    raise SwarmError(ErrorCode.E_INTERNAL,
                                     f"workpool dispatcher failed: {self._dispatcher_error!r}")
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return kernel.Land(None)
                self._cond.wait(timeout=remaining if remaining is not None else 0.05)
                return None

            kernel.unfold(await_lanes)
            if not self._pending and not self._running:
                self._finalise_fsm()
            return self.result()

    def result(self) -> PoolRunResult:
        with self._cond:
            return PoolRunResult(outcomes=dict(self._outcomes), refusals=list(self._refusals),
                                 max_in_flight_observed=self.max_in_flight_observed,
                                 capacity=self.capacity)

    # ---- Task Store FSM wiring -----------------------------------------------------------

    def _note(self, text: str) -> None:
        if self.store is not None and self.pool is not None:
            try:
                self.store.note_workpool(self.pool.pool_id, text, actor=self.actor)
            except Exception:  # noqa: BLE001 - an audit failure must not kill a lane
                pass

    def _transition(self, event: PoolEvent, reason: str = "") -> None:
        if self.store is None or self.pool is None:
            return
        try:
            self.pool = self.store.transition_workpool(self.pool.pool_id, event, actor=self.actor, reason=reason)
        except SwarmError as exc:
            self.pool = self.store.get_workpool(self.pool.pool_id) or self.pool
            # U8 fence: a refused transition must not vanish silently —
            # audit it on the pool trail (no state change, no envelope;
            # the store already refused before writing either).
            self._note(f"transition refused: {event.value}: {exc}")

    def _fsm_begin(self) -> None:
        if self.store is None or self.pool is None or self._fsm_begun:
            return
        self._fsm_begun = True
        current = self.store.get_workpool(self.pool.pool_id)
        if current is not None:
            self.pool = current
            if current.state is PoolState.FORMED:
                self._transition(PoolEvent.BEGIN_DISPATCH, "workpool runtime start")

    def _fsm_lane_running(self) -> None:
        if self._fsm_running or self.store is None or self.pool is None:
            return
        self._fsm_running = True
        current = self.store.get_workpool(self.pool.pool_id)
        if current is not None and current.state is PoolState.DISPATCHING:
            self.pool = current
            self._transition(PoolEvent.LANE_RUNNING, "first lane running")

    def _finalise_fsm(self) -> None:
        if self.store is None or self.pool is None or self._fsm_finalised:
            return
        self._fsm_finalised = True
        current = self.store.get_workpool(self.pool.pool_id)
        if current is None or current.state in (PoolState.COMPLETED, PoolState.FAILED, PoolState.CANCELLED):
            return
        self.pool = current
        result = self.result()
        if self._pool_cancelled and current.state in (PoolState.DISPATCHING, PoolState.RUNNING, PoolState.HELD):
            self._transition(PoolEvent.CANCEL, "pool cancelled")
            return
        if current.state in (PoolState.DISPATCHING, PoolState.RUNNING, PoolState.HELD):
            if current.state is PoolState.HELD:
                self._transition(PoolEvent.RESUME, "lanes terminal")
            self._transition(PoolEvent.ALL_LANES_TERMINAL, "all lanes terminal")
            current = self.store.get_workpool(self.pool.pool_id) or current
            self.pool = current
        if current.state is PoolState.JOINING:
            if result.ok:
                self._transition(PoolEvent.JOIN_COMPLETE, "join complete")
            else:
                bad = [f"{o.task_id}:{o.status}" for o in result.outcomes.values() if o.status != "completed"]
                self._transition(PoolEvent.FAIL, f"lanes not completed: {', '.join(bad)}")
