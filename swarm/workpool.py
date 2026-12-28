"""The Workpool: a first-class decomposition + parallel-execution object (SWU-1).

Until this module, "workpool" was not an engine concept in this repo: the word
survived only as an Omp-session phrase ("workpool child" in the
swarm-orchestrate skill), telemetry projected a run as a single pool record
whose ``pool_id`` was a synonym for the correlation id, and parallelism was
anonymous scheduler waves over taskstore tasks. The operator's model — take a
task, decompose it into subtasks, run the subtasks concurrently in parallel,
tracked — had no object that owned it.

A Workpool is that object. It is formed at intake from a task graph (the DAG
the graph compiler produced), and it owns:

* the decomposition — the subtask DAG, kept as the wave layering computed
  from ``depends_on`` (graph_intake's scheduling, not a second scheduler);
* the lanes — one per subtask, each a taskstore task under the pool, whose
  own FSM stays the taskstore table (one execution truth, per the program's
  one-writer law);
* capacity — the maximum number of lanes the pool may run concurrently,
  resolved against host admission when the pool is formed;
* the join — the barrier at which every lane is terminal, plus declared
  loop-backs that re-open exactly the dependent lanes;
* its own lifecycle FSM (this module's ``TRANSITIONS``), registered against
  the Loop Contract as the ``swarm.workpool`` table, with every transition
  emitted in the F1 envelope by the Task Store.

The pool FSM is deliberately small. ``dispatching`` means the pool has ready
lanes not yet running; ``running`` means at least one lane is executing;
``joining`` is the barrier (all lanes terminal, the join not yet closed);
``held`` means every non-terminal lane is waiting on a held reason (an HTIL
item, a foreign state — the SW-9 taxonomy decides, the pool only records);
terminal states have no exits, like the lifecycle table's.

This module is the table and the value types only. Persistence lives in
``swarm.taskstore`` (``create_workpool`` / ``transition_workpool`` / …),
formation and execution wiring in ``swarm.workpool_runtime`` — the table
modules must never import the store (the Loop Contract extracts this table
by lazy import, the lifecycle.py pattern).
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Iterable

from .continuum import kernel
from .errors import ErrorCode, SwarmError

__all__ = [
    "PoolState",
    "PoolEvent",
    "TERMINAL_STATES",
    "TRANSITIONS",
    "Workpool",
    "next_state",
    "waves_from_dependencies",
]


class PoolState(str, Enum):
    FORMED = "formed"
    DISPATCHING = "dispatching"
    RUNNING = "running"
    JOINING = "joining"
    HELD = "held"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PoolEvent(str, Enum):
    BEGIN_DISPATCH = "begin_dispatch"
    LANE_RUNNING = "lane_running"
    ALL_LANES_TERMINAL = "all_lanes_terminal"
    JOIN_COMPLETE = "join_complete"
    HOLD = "hold"
    RESUME = "resume"
    LOOP_BACK = "loop_back"
    FAIL = "fail"
    CANCEL = "cancel"


TERMINAL_STATES = frozenset({PoolState.COMPLETED, PoolState.FAILED, PoolState.CANCELLED})

_S, _E = PoolState, PoolEvent

#: (state, event) -> next state. Terminal states have no exits.
TRANSITIONS: dict[tuple[PoolState, PoolEvent], PoolState] = {
    (_S.FORMED, _E.BEGIN_DISPATCH): _S.DISPATCHING,
    (_S.FORMED, _E.CANCEL): _S.CANCELLED,
    (_S.DISPATCHING, _E.LANE_RUNNING): _S.RUNNING,
    # A pool whose lanes are all terminal before any ran (empty graph,
    # instant gate refusals) still passes through the join.
    (_S.DISPATCHING, _E.ALL_LANES_TERMINAL): _S.JOINING,
    (_S.DISPATCHING, _E.HOLD): _S.HELD,
    (_S.DISPATCHING, _E.FAIL): _S.FAILED,
    (_S.DISPATCHING, _E.CANCEL): _S.CANCELLED,
    (_S.RUNNING, _E.ALL_LANES_TERMINAL): _S.JOINING,
    (_S.RUNNING, _E.HOLD): _S.HELD,
    # A lane's result re-opened its dependents while siblings still run:
    # the pool has dispatch work again.
    (_S.RUNNING, _E.LOOP_BACK): _S.DISPATCHING,
    (_S.RUNNING, _E.FAIL): _S.FAILED,
    (_S.RUNNING, _E.CANCEL): _S.CANCELLED,
    (_S.JOINING, _E.JOIN_COMPLETE): _S.COMPLETED,
    (_S.JOINING, _E.LOOP_BACK): _S.DISPATCHING,
    (_S.JOINING, _E.FAIL): _S.FAILED,
    (_S.HELD, _E.RESUME): _S.DISPATCHING,
    (_S.HELD, _E.CANCEL): _S.CANCELLED,
}


def waves_from_dependencies(
    task_ids: Iterable[str], depends_on: dict[str, Iterable[str]]
) -> tuple[tuple[str, ...], ...]:
    """Layer a decomposition into waves from its dependency edges.

    Wave 0 is every task with no dependencies; wave N is every remaining
    task whose dependencies all landed in earlier waves — the layering
    ``graph_intake`` computes for a graph, derived here from the lane set
    itself so a caller holding only lanes can form a pool. Input order is
    preserved inside a wave. An edge naming a task outside `task_ids`
    refuses with E-INPUT; a cycle refuses with E-CONTRACT (the leftover
    tasks can never layer)."""
    ids = list(task_ids)
    known = set(ids)

    def edges_of(task_id: str) -> set[str]:
        edges = set(depends_on.get(task_id, ()))
        unknown = edges - known
        if unknown:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"task {task_id!r} depends on unknown tasks {sorted(unknown)}",
            )
        return edges

    deps = {task_id: edges_of(task_id) for task_id in ids}
    waves: list[tuple[str, ...]] = []
    placed: set[str] = set()

    def layer(remaining: list[str]) -> list[str] | kernel.Land[None]:
        if not remaining:
            return kernel.Land(None)
        wave = tuple(t for t in remaining if deps[t] <= placed)
        if not wave:
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"dependency cycle among tasks {sorted(remaining)}",
            )
        waves.append(wave)
        placed.update(wave)
        return [t for t in remaining if t not in placed]

    kernel.drive(layer, ids)
    return tuple(waves)


def next_state(state: PoolState | str, event: PoolEvent | str) -> PoolState:
    """The state ``event`` takes ``state`` to, or a typed E-CONTRACT refusal.

    Unknown state/event strings refuse with the same typed error — a raw
    ValueError from the enum coercion must never escape this function."""
    try:
        state = PoolState(state)
        event = PoolEvent(event)
    except ValueError:
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"unknown workpool state/event: {state!r} / {event!r}",
        ) from None
    try:
        return TRANSITIONS[(state, event)]
    except KeyError:
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"illegal workpool transition {state.value} + {event.value}",
        ) from None


@dataclass(frozen=True)
class Workpool:
    """One workpool record, as persisted by the Task Store.

    ``waves`` is the decomposition: the subtask DAG layered into waves
    (each wave a list of task ids whose dependencies all landed in earlier
    waves). ``lanes`` is every task id in the pool, in plan order.
    """

    pool_id: str
    correlation_id: str
    graph_id: str | None
    capacity: int
    state: PoolState
    waves: tuple[tuple[str, ...], ...] = ()
    created_at: float = 0.0
    updated_at: float = 0.0

    @property
    def lanes(self) -> tuple[str, ...]:
        return tuple(task_id for wave in self.waves for task_id in wave)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pool_id": self.pool_id,
            "correlation_id": self.correlation_id,
            "graph_id": self.graph_id,
            "capacity": self.capacity,
            "state": self.state.value,
            "waves": [list(wave) for wave in self.waves],
            "lanes": list(self.lanes),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_row(cls, row: Any, waves: Any) -> "Workpool":
        """Build from a taskstore row mapping plus its decoded waves value."""
        try:
            state = PoolState(str(row["state"]))
        except ValueError:
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"corrupt workpool state {row['state']!r} on pool {row['pool_id']}",
            ) from None
        return cls(
            pool_id=str(row["pool_id"]),
            correlation_id=str(row["correlation_id"]),
            graph_id=row["graph_id"],
            capacity=int(row["capacity"]),
            state=state,
            waves=tuple(tuple(str(t) for t in wave) for wave in (waves or ())),
            created_at=float(row["created_at"] or 0.0),
            updated_at=float(row["updated_at"] or 0.0),
        )
