"""Substrate -> Swarm wake & steering channel (P-SPE-20 Phase 5, E5).

The push direction that did not exist: until this module, every Substrate
contact in swarm code was swarm-initiated pull at run start (the `/brief`
context, leases, recall). The fabric's own push surfaces already existed
server-side and were consumed only by the Muse connector:

- the Session Lane work-order queue (`agent-substrate`
  `packages/mcp-server/src/loop-actions-queue.ts`): the index table
  `actions_work_orders` is the truth; its Postgres driver `pg_notify`s the
  `actions_work_orders` channel after every landed lifecycle write, and
  `loop-actions-queue-watch.ts` LISTENs and republishes a wake-signal file
  (`{updated_at, open, claimed, done, failed, open_order_ids}`). The MCP
  tools `actions_queue` (read) and `actions_work_order_claim` /
  `actions_work_order_complete` / `actions_work_order_fail` are the
  swarm-facing claim door — no substrate counterpart change was needed.
- steering notes and HTIL answers travel as ledger events on the closed
  vocabulary (kind `note`, `payload.action` `loop.steering-directive` /
  `loop.htil.answer`) and are read back through `events_query`, the same
  read path the queue's own drainer uses.

Claim semantics are the queue's own, never re-invented here: first-claim-
wins by one conditional update on the stored record (a claim lands only
while the order is `open`, or its standing claim is stale past the
caller's `stale_after_ms` window — the surface's floor is its own
`ACTIONS_CLAIM_STALE_MS`); only the standing claimant may close an order.
This module transports those rules; it defines none of its own. A lost
race is a typed refusal (`not_open`), never a second claim.

The wake is a hint, never the record — the same rule the substrate
watcher lives by. `wait_for_order` blocks on the wake-signal file when
one is configured (`SWARM_ACTIONS_WAKE_FILE`, the file the substrate
queue watcher writes) and otherwise re-reads the queue on a bounded poll;
either way the queue read is the truth and the claim is the decision.

Effects stay Python; no new event kinds: the run-side records this module
writes (`substrate.wake.claimed` / `.completed` / `.failed`,
`substrate.steering.observed`) are swarm runlog types mapped onto the
existing closed vocabulary in `substrate_tee.TYPE_KINDS`, with the fabric
actions carried in the payload.

The consumer API is shaped for E6 (the HTIL bus round trip): HTIL answers
arrive through the same steering poll (`poll_steering` /
`wait_for_steering`), filtered by graph, so an answer-driven transition
can ride this channel without a second consumer.

Fail posture matches the rest of the integration: off (no SUBSTRATE_URL)
means no call and a typed `off` outcome; unreachable/error answers are
typed outcomes, never exceptions escaping into a run; a *refusal* (the
server answered and said no — e.g. `not_open` because another consumer
claimed first) is data the caller branches on.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple, Protocol

from . import runlog, substrate_client
from .continuum import kernel

# The MCP tools of the queue's claim door (agent-substrate mcp.ts).
TOOL_QUEUE = "actions_queue"
TOOL_CLAIM = "actions_work_order_claim"
TOOL_COMPLETE = "actions_work_order_complete"
TOOL_FAIL = "actions_work_order_fail"
TOOL_EVENTS_QUERY = "events_query"

# The queue's session: its lifecycle events are emitted under this session
# id server-side (ACTIONS_QUEUE_SESSION_ID in loop-actions-queue.ts).
QUEUE_SESSION_ID = "muse-actions-queue"

# Fabric actions a running swarm can be steered by, on the existing closed
# vocabulary (kind `note`; actions, never new kinds). E6's HTIL answers are
# one of them by design.
STEERING_ACTIONS = frozenset({"loop.steering-directive", "loop.htil.answer"})
WORK_ORDER_ACTIONS = frozenset({
    "actions.work_order.opened",
    "actions.work_order.claimed",
    "actions.work_order.completed",
    "actions.work_order.failed",
})

WAKE_FILE_ENV = "SWARM_ACTIONS_WAKE_FILE"
DEFAULT_POLL_S = 0.25
DEFAULT_STALE_AFTER_MS: int | None = None  # unset: the surface's own window decides

# Outcome statuses (mirroring substrate_client.Outcome's vocabulary where
# the meanings coincide, plus the claim-specific ones).
CLAIMED = "claimed"
REFUSED = "refused"        # the server answered and said no; `rule` names why
UNAVAILABLE = "unavailable"  # no usable answer (unreachable / error / busy)
OFF = "off"                # the integration is off; nothing was sent


class WakeTransport(Protocol):
    """One MCP tool call, classified. The default is substrate_client's."""

    def call(self, tool: str, arguments: dict[str, Any]) -> substrate_client.Outcome: ...


class _ClientTransport:
    def __init__(self, env: Mapping[str, str] | None, surface: str | None) -> None:
        self._env = env
        self._surface = surface

    def call(self, tool: str, arguments: dict[str, Any]) -> substrate_client.Outcome:
        return substrate_client.mcp_call_outcome(tool, arguments, self._env, surface=self._surface)


@dataclass(frozen=True)
class WorkOrder:
    """One queue order, as the `actions_queue` read shapes it."""

    order_id: str
    status: str
    task: str = ""
    repo: str = ""
    engine: str = ""
    ref: Mapping[str, Any] = field(default_factory=dict)
    head_sha: str | None = None
    trigger: Mapping[str, Any] = field(default_factory=dict)
    requester: str | None = None
    claimed_by: str | None = None
    claimed_at: str | None = None
    opened_at: str | None = None
    closed_at: str | None = None
    result: Mapping[str, Any] | None = None

    @classmethod
    def from_reply(cls, row: Mapping[str, Any]) -> WorkOrder:
        raw_ref = row.get("ref")
        ref: dict[str, Any] = dict(raw_ref) if isinstance(raw_ref, Mapping) else {}
        raw_trigger = row.get("trigger")
        trigger: dict[str, Any] = dict(raw_trigger) if isinstance(raw_trigger, Mapping) else {}
        raw_result = row.get("result")
        result: dict[str, Any] | None = dict(raw_result) if isinstance(raw_result, Mapping) else None

        def _str(key: str) -> str | None:
            value = row.get(key)
            return value if isinstance(value, str) else None

        return cls(
            order_id=str(row.get("order_id") or ""),
            status=str(row.get("status") or ""),
            task=str(row.get("task") or ""),
            repo=str(row.get("repo") or ""),
            engine=str(row.get("engine") or ""),
            ref=ref,
            head_sha=_str("head_sha"),
            trigger=trigger,
            requester=_str("requester"),
            claimed_by=_str("claimed_by"),
            claimed_at=_str("claimed_at"),
            opened_at=_str("opened_at"),
            closed_at=_str("closed_at"),
            result=result,
        )


@dataclass(frozen=True)
class ClaimOutcome:
    """What one claim attempt came to. Branch on `status` / `rule`, not prose."""

    status: str  # CLAIMED | REFUSED | UNAVAILABLE | OFF
    order: WorkOrder | None = None
    rule: str = ""       # the queue's typed refusal rule (not_open, not_found, ...) when REFUSED
    detail: str = ""
    reclaimed: bool = False
    previous_claimed_by: str | None = None


@dataclass(frozen=True)
class CloseOutcome:
    """What one complete/fail attempt came to."""

    status: str  # "closed" | REFUSED | UNAVAILABLE | OFF
    order_id: str = ""
    order_status: str = ""  # done | failed when closed
    closed_at: str | None = None
    rule: str = ""
    detail: str = ""


@dataclass(frozen=True)
class SteeringNote:
    """One steering item observed on the ledger: a steering directive or an
    HTIL answer (E6's delivery), addressed by graph / session / node."""

    action: str
    payload: Mapping[str, Any]
    ts: str = ""
    session_id: str = ""
    graph_id: str = ""
    node_id: str = ""


def _refusal_rule(detail: str) -> str:
    """The queue words an isError refusal as JSON {"error": <rule>, ...} or as
    prose naming the rule; substrate_client.Outcome keeps the server's own
    text in `detail`. Extract the rule token when it is one of the queue's."""
    rules = ("not_open", "not_found", "not_claimant", "bad_request", "redaction_refused", "io")
    return next((rule for rule in rules if rule in detail), "refused")


class _WakeWatch(NamedTuple):
    """What a wait for an order carries from one look at the queue to the next."""

    last_hint: tuple[int, str] | None


class WakeConsumer:
    """A swarm-side consumer of the Substrate work-order queue + steering feed.

    One consumer per running/waiting swarm. `transport` is injectable for
    tests; production uses substrate_client over the caller's env/surface.
    Wake/steering records land in the run record via runlog (pass
    `record=False` to keep the consumer record-silent, e.g. a probe).
    """

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        surface: str | None = None,
        transport: WakeTransport | None = None,
        wake_file: str | Path | None = None,
        poll_s: float = DEFAULT_POLL_S,
        record: bool = True,
        correlation_id: str | None = None,
        root: str | Path | None = None,
        state_dir: str | Path | None = None,
    ) -> None:
        self._transport: WakeTransport = transport or _ClientTransport(env, surface)
        self._injected = transport is not None
        self._env = env
        if wake_file is None:
            e = os.environ if env is None else env
            named = (e.get(WAKE_FILE_ENV) or "").strip()
            wake_file = named or None
        self._wake_file = Path(wake_file) if wake_file else None
        self._poll_s = max(0.01, float(poll_s))
        self._record_enabled = record
        self._correlation_id = correlation_id
        self._root = root
        self._state_dir = state_dir
        self._steering_cursor_ts: str | None = None
        self._seen_steering: set[tuple[str, str, str, str]] = set()

    # -- queue read -----------------------------------------------------------------------------

    def queue(self, *, status: str | None = None, repo: str | None = None) -> list[WorkOrder] | None:
        """The queue's orders (optionally narrowed), or None when no usable
        answer came back (off / unreachable / error). The read is the truth;
        callers that need the distinction use `queue_outcome`."""
        orders, _outcome = self.queue_outcome(status=status, repo=repo)
        return orders

    def queue_outcome(
        self, *, status: str | None = None, repo: str | None = None
    ) -> tuple[list[WorkOrder] | None, substrate_client.Outcome]:
        args: dict[str, Any] = {}
        if status is not None:
            args["status"] = status
        if repo is not None:
            args["repo"] = repo
        outcome = self._transport.call(TOOL_QUEUE, args)
        if outcome.status != "ok" or not isinstance(outcome.value, dict):
            return None, outcome
        rows = outcome.value.get("orders")
        if not isinstance(rows, list):
            return None, outcome
        return [WorkOrder.from_reply(r) for r in rows if isinstance(r, Mapping)], outcome

    # -- claim / close: the queue's rules, transported ------------------------------------------

    def claim(self, order_id: str, *, stale_after_ms: int | None = DEFAULT_STALE_AFTER_MS) -> ClaimOutcome:
        """Claim one order under the queue's first-claim-wins rule.

        CLAIMED carries the order (and `reclaimed` when a stale standing
        claim was taken over, exactly as the surface reports it). A lost
        race or a standing fresh claim is REFUSED with the queue's rule
        (`not_open`); an unknown order is REFUSED/`not_found`."""
        args: dict[str, Any] = {"order_id": order_id}
        if stale_after_ms is not None:
            args["stale_after_ms"] = int(stale_after_ms)
        outcome = self._transport.call(TOOL_CLAIM, args)
        if outcome.status == "off":
            return ClaimOutcome(OFF, detail=outcome.detail)
        if outcome.status == "refused":
            return ClaimOutcome(REFUSED, rule=_refusal_rule(outcome.detail), detail=outcome.detail)
        if outcome.status != "ok" or not isinstance(outcome.value, dict):
            return ClaimOutcome(UNAVAILABLE, detail=outcome.detail or outcome.status)
        value = outcome.value
        if value.get("error"):  # a refusal worded as a plain JSON body, not isError
            return ClaimOutcome(REFUSED, rule=_refusal_rule(str(value.get("error"))), detail=str(value.get("error")))
        # The claim reply carries the claim, not the order body; read the
        # order back from the queue (the truth) so the caller gets the task.
        order = WorkOrder.from_reply({**value, "status": value.get("status") or "claimed"})
        listed = next((item for item in self.queue() or [] if item.order_id == order.order_id), None)
        if listed is not None:
            order = WorkOrder.from_reply({**listed.__dict__, **value,
                                          "status": value.get("status") or listed.status})
        got = ClaimOutcome(
            CLAIMED,
            order=order,
            reclaimed=bool(value.get("reclaimed")),
            previous_claimed_by=value.get("previous_claimed_by")
            if isinstance(value.get("previous_claimed_by"), str) else None,
        )
        self._guard(lambda: runlog.emit("substrate.wake.claimed", {
            "order_id": order.order_id,
            "claimed_by": order.claimed_by,
            "reclaimed": got.reclaimed,
            "previous_claimed_by": got.previous_claimed_by,
        }, source="substrate_wake", correlation_id=self._correlation_id,
            root=self._root, state_dir=self._state_dir))
        return got

    def complete(self, order_id: str, *, summary: str, urls: list[str] | None = None,
                 verdict: str | None = None) -> CloseOutcome:
        """Close a claimed order as done. Only the standing claimant may —
        the surface enforces it; a non-claimant close is REFUSED."""
        return self._close(TOOL_COMPLETE, False, order_id,
                           summary=summary, urls=urls, verdict=verdict)

    def fail(self, order_id: str, *, summary: str, urls: list[str] | None = None,
             verdict: str | None = None) -> CloseOutcome:
        """Close a claimed order as failed, with the diagnosis as the result."""
        return self._close(TOOL_FAIL, True, order_id,
                           summary=summary, urls=urls, verdict=verdict)

    def _close(self, tool: str, failed: bool, order_id: str, *, summary: str,
               urls: list[str] | None, verdict: str | None) -> CloseOutcome:
        result: dict[str, Any] = {"summary": summary, "urls": list(urls or [])}
        if verdict is not None:
            result["verdict"] = verdict
        outcome = self._transport.call(tool, {"order_id": order_id, "result": result})
        if outcome.status == "off":
            return CloseOutcome(OFF, order_id=order_id, detail=outcome.detail)
        if outcome.status == "refused":
            return CloseOutcome(REFUSED, order_id=order_id, rule=_refusal_rule(outcome.detail),
                                detail=outcome.detail)
        if outcome.status != "ok" or not isinstance(outcome.value, dict):
            return CloseOutcome(UNAVAILABLE, order_id=order_id, detail=outcome.detail or outcome.status)
        value = outcome.value
        if value.get("error"):
            return CloseOutcome(REFUSED, order_id=order_id, rule=_refusal_rule(str(value.get("error"))),
                                detail=str(value.get("error")))
        closed = CloseOutcome(
            "closed",
            order_id=str(value.get("order_id") or order_id),
            order_status=str(value.get("status") or ""),
            closed_at=value.get("closed_at") if isinstance(value.get("closed_at"), str) else None,
        )
        payload = {"order_id": closed.order_id, "status": closed.order_status, "summary": summary}
        if failed:
            self._guard(lambda: runlog.emit("substrate.wake.failed", payload,
                                            source="substrate_wake",
                                            correlation_id=self._correlation_id,
                                            root=self._root, state_dir=self._state_dir))
        else:
            self._guard(lambda: runlog.emit("substrate.wake.completed", payload,
                                            source="substrate_wake",
                                            correlation_id=self._correlation_id,
                                            root=self._root, state_dir=self._state_dir))
        return closed

    # -- the wake ---------------------------------------------------------------------------------

    def _wake_hint(self) -> tuple[int, str] | None:
        """The wake-signal file's (mtime_ns, content) identity, or None."""
        if self._wake_file is None:
            return None
        try:
            stat = self._wake_file.stat()
            return stat.st_mtime_ns, self._wake_file.read_text(encoding="utf-8")
        except OSError:
            return None

    def _open_order_hinted(self) -> bool:
        """Whether the wake-signal file currently names any open order."""
        hint = self._wake_hint()
        if hint is None:
            return False
        try:
            signal = json.loads(hint[1])
        except ValueError:
            return False
        ids = signal.get("open_order_ids") if isinstance(signal, dict) else None
        return isinstance(ids, list) and bool(ids)

    def wait_for_order(
        self,
        *,
        timeout_s: float,
        repo: str | None = None,
        engine: str | None = None,
    ) -> ClaimOutcome | None:
        """Block until an open order matching the filter is claimed by this
        consumer, or `timeout_s` elapses (None).

        The wake is push-shaped: with a wake-signal file configured, the
        consumer sleeps on the file and re-reads the queue only when the
        hint changes or names open orders; without one it re-reads on the
        bounded poll. Either way the claim is the queue's conditional
        update — a wake never hands out work, it only says "look". A lost
        race (REFUSED/not_open) keeps waiting: the order went to the
        consumer that won it, exactly once."""
        deadline = time.monotonic() + max(0.0, float(timeout_s))

        def look(watch: _WakeWatch) -> _WakeWatch | kernel.Land[ClaimOutcome | None]:
            orders, outcome = self.queue_outcome(status="open", repo=repo)
            if outcome.status == "off":
                return kernel.Land(ClaimOutcome(OFF, detail=outcome.detail))
            # REFUSED: another consumer won it (or it closed) — try the next.
            # UNAVAILABLE: no answer; fall through to the wait.
            claims = (self.claim(order.order_id) for order in orders or ()
                      if engine is None or order.engine in (engine, "auto"))
            settled = next((got for got in claims if got.status in (CLAIMED, OFF)), None)
            if settled is not None:
                return kernel.Land(settled)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return kernel.Land(None)
            if self._wake_file is not None and not self._open_order_hinted():
                # Sleep until the hint changes (a lifecycle write landed) or
                # the deadline's next poll slice expires.
                slice_end = min(deadline, time.monotonic() + max(self._poll_s, 0.05))
                self._sleep_until_hint_changes(watch.last_hint, slice_end)
                return _WakeWatch(self._wake_hint())
            time.sleep(min(self._poll_s, remaining))
            return watch

        return kernel.drive(look, _WakeWatch(self._wake_hint()))

    def _sleep_until_hint_changes(self, last_hint: tuple[int, str] | None, slice_end: float) -> None:
        """Nap until the wake hint differs from `last_hint` or `slice_end` passes."""

        def nap(until: float) -> float | kernel.Land[None]:
            if time.monotonic() >= until or self._wake_hint() != last_hint:
                return kernel.Land(None)
            time.sleep(0.01)
            return until

        kernel.drive(nap, slice_end)

    # -- steering -----------------------------------------------------------------------------------

    def poll_steering(
        self,
        *,
        graph_id: str | None = None,
        session_id: str | None = None,
        actions: frozenset[str] = STEERING_ACTIONS,
    ) -> list[SteeringNote]:
        """New steering notes / HTIL answers for this run since the last poll.

        Reads the ledger through `events_query` (payload included, ascending)
        narrowed by graph/session; keeps only the steering actions on the
        closed vocabulary; dedupes by (ts, action, session) so a note is
        delivered to the caller exactly once per consumer. Each delivered
        note is recorded in the run record (`substrate.steering.observed`)."""
        args: dict[str, Any] = {"include_payload": True, "order": "asc", "limit": 200}
        if graph_id is not None:
            args["graph_id"] = graph_id
        if session_id is not None:
            args["session_id"] = session_id
        if self._steering_cursor_ts is not None:
            args["since"] = self._steering_cursor_ts
        outcome = self._transport.call(TOOL_EVENTS_QUERY, args)
        if outcome.status != "ok" or not isinstance(outcome.value, dict):
            return []
        rows = outcome.value.get("events")
        if not isinstance(rows, list):
            rows = outcome.value.get("rows")
        if not isinstance(rows, list):
            return []
        return [note for row in rows if (note := self._deliver_steering(row, actions)) is not None]

    def _deliver_steering(self, row: Any, actions: frozenset[str]) -> SteeringNote | None:
        """The note of one ledger row, marked seen and recorded; None when the row is not a new steering note."""
        if not isinstance(row, Mapping):
            return None
        raw_payload = row.get("payload")
        payload: dict[str, Any] = dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
        action = payload.get("action")
        if action not in actions:
            return None
        ts = str(row.get("ts") or "")
        key = (ts, str(action), str(row.get("session_id") or ""),
               json.dumps(payload, sort_keys=True, default=str))
        if key in self._seen_steering:
            return None
        self._seen_steering.add(key)
        if ts:
            self._steering_cursor_ts = ts
        note = SteeringNote(
            action=str(action),
            payload=payload,
            ts=ts,
            session_id=str(row.get("session_id") or ""),
            graph_id=str(row.get("graph_id") or payload.get("graph_id") or ""),
            node_id=str(row.get("node_id") or payload.get("node_id") or ""),
        )
        self._record_steering(note)
        return note

    def _record_steering(self, note: SteeringNote) -> None:
        def write() -> dict[str, Any]:
            return runlog.emit("substrate.steering.observed", {
                "action": note.action,
                "graph_id": note.graph_id,
                "node_id": note.node_id,
                "session_id": note.session_id,
                "ts": note.ts,
            }, source="substrate_wake", correlation_id=self._correlation_id,
                root=self._root, state_dir=self._state_dir)

        self._guard(write)

    def wait_for_steering(
        self,
        *,
        timeout_s: float,
        graph_id: str | None = None,
        session_id: str | None = None,
        actions: frozenset[str] = STEERING_ACTIONS,
    ) -> list[SteeringNote]:
        """Block until at least one new steering note for this run arrives,
        or `timeout_s` elapses (empty list). Same bounded wait as the wake."""

        def poll(deadline: float) -> float | kernel.Land[list[SteeringNote]]:
            notes = self.poll_steering(graph_id=graph_id, session_id=session_id, actions=actions)
            if notes:
                return kernel.Land(notes)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return kernel.Land([])
            time.sleep(min(self._poll_s, remaining))
            return deadline

        return kernel.drive(poll, time.monotonic() + max(0.0, float(timeout_s)))

    # -- run record ---------------------------------------------------------------------------------

    def _guard(self, thunk: Callable[[], Any]) -> None:
        """Run one run-record write; the record never disturbs the channel."""
        if not self._record_enabled:
            return
        try:
            thunk()
        except Exception:  # noqa: BLE001
            pass
