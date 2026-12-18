"""P-SPE-20 Phase 5, E5: the Substrate -> Swarm wake & steering channel.

The named verification, executed against a fake transport that keeps the
queue's own contract (agent-substrate `loop-actions-queue.ts`): a work
order posted to the queue wakes a waiting swarm consumer and is claimed
exactly once; a steering note posted mid-run is observed by the running
swarm and recorded in its run record; the queue claim rules
(first-claim-wins) are exercised both ways.

- a posted work order wakes a waiting consumer, claimed exactly once;
- a steering note posted mid-run is observed and recorded in the run record;
- claim rules both ways: two racing consumers -> exactly one claim, the
  loser refused `not_open`; a standing fresh claim refuses a second
  claimant; a stale claim is reclaimed and says so; only the standing
  claimant may close.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from swarm import runlog, substrate_client
from swarm.substrate_wake import (
    CLAIMED,
    OFF,
    REFUSED,
    WakeConsumer,
)

STALE_MS = 4 * 60 * 60 * 1000  # ACTIONS_CLAIM_STALE_MS, the surface's own floor


class FakeQueueTransport:
    """The substrate queue contract in memory, behind the MCP tool shapes.

    Mirrors loop-actions-queue.ts: open appends an `open` order and emits
    the lifecycle event; claim is one conditional step that lands only
    while the order is open (or its standing claim is stale past the
    requested window) — first-claim-wins; close is claimant-only. The
    caller identity stands in for the server-side writer identity
    (`claimed_by` is never caller-supplied over MCP; the fake's per-
    transport `identity` plays that role).
    """

    def __init__(self, identity: str = "swarm-consumer") -> None:
        self.identity = identity
        self.orders: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._seq = 0
        self.now_ms = 1_700_000_000_000

    # -- helpers for tests ---------------------------------------------------------------------
    def open_order(self, order_id: str, *, task: str = "fix it", repo: str = "o/r") -> None:
        with self._lock:
            self.orders[order_id] = {
                "order_id": order_id, "status": "open", "engine": "auto",
                "repo": repo, "ref": {"kind": "issue", "number": 1},
                "head_sha": None, "task": task,
                "trigger": {"kind": "summons"}, "requester": "operator",
                "claimed_by": None, "claimed_at": None, "result": None,
                "opened_at": "2026-12-11T00:00:00Z", "closed_at": None,
                "_claimed_ms": None,
            }
            self._emit_event("actions.work_order.opened", order_id)

    def post_event(self, *, action: str, session_id: str, graph_id: str = "",
                   payload_extra: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._emit_event(action, "", session_id=session_id, graph_id=graph_id,
                             payload_extra=payload_extra)

    def _emit_event(self, action: str, order_id: str, *, session_id: str = "muse-actions-queue",
                    graph_id: str = "", payload_extra: dict[str, Any] | None = None) -> None:
        self._seq += 1
        payload: dict[str, Any] = {"action": action, "order_id": order_id}
        if payload_extra:
            payload.update(payload_extra)
        self.events.append({
            "ts": f"2026-12-11T00:00:{self._seq:02d}Z",
            "session_id": session_id, "graph_id": graph_id, "payload": payload,
        })

    # -- the transport contract ------------------------------------------------------------------
    def call(self, tool: str, arguments: dict[str, Any]) -> substrate_client.Outcome:
        with self._lock:
            if tool == "actions_queue":
                rows = [self._public(o) for o in self.orders.values()
                        if (arguments.get("status") is None or o["status"] == arguments["status"])
                        and (arguments.get("repo") is None or o["repo"] == arguments["repo"])]
                return substrate_client.Outcome("ok", {"counts": {}, "orders": rows})
            if tool == "actions_work_order_claim":
                return self._claim(arguments)
            if tool in ("actions_work_order_complete", "actions_work_order_fail"):
                return self._close(tool, arguments)
            if tool == "events_query":
                rows = [e for e in self.events
                        if (arguments.get("session_id") is None or e["session_id"] == arguments["session_id"])
                        and (arguments.get("graph_id") is None or e["graph_id"] == arguments["graph_id"])
                        and (arguments.get("since") is None or e["ts"] >= arguments["since"])]
                return substrate_client.Outcome("ok", {"events": rows})
        return substrate_client.Outcome("error", None, f"unknown tool {tool}")

    def _public(self, order: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in order.items() if not k.startswith("_")}

    def _claim(self, arguments: dict[str, Any]) -> substrate_client.Outcome:
        order = self.orders.get(str(arguments.get("order_id") or ""))
        if order is None:
            return substrate_client.Outcome("refused", None, json.dumps({"error": "not_found"}))
        stale_after = arguments.get("stale_after_ms")
        stale_after = STALE_MS if stale_after is None else max(int(stale_after), STALE_MS)
        reclaimed = False
        previous = None
        if order["status"] == "claimed":
            age = self.now_ms - int(order["_claimed_ms"] or self.now_ms)
            if age < stale_after:
                return substrate_client.Outcome(
                    "refused", None, json.dumps({"error": "not_open",
                                                  "message": f"claimed by {order['claimed_by']}"}))
            reclaimed, previous = True, order["claimed_by"]
        elif order["status"] != "open":
            return substrate_client.Outcome("refused", None, json.dumps({"error": "not_open"}))
        order["status"] = "claimed"
        order["claimed_by"] = self.identity
        order["claimed_at"] = "2026-12-11T00:01:00Z"
        order["_claimed_ms"] = self.now_ms
        self._emit_event("actions.work_order.claimed", order["order_id"])
        return substrate_client.Outcome("ok", {
            "order_id": order["order_id"], "status": "claimed",
            "claimed_by": self.identity, "claimed_at": order["claimed_at"],
            "reclaimed": reclaimed, "previous_claimed_by": previous,
        })

    def _close(self, tool: str, arguments: dict[str, Any]) -> substrate_client.Outcome:
        order = self.orders.get(str(arguments.get("order_id") or ""))
        if order is None:
            return substrate_client.Outcome("refused", None, json.dumps({"error": "not_found"}))
        if order["status"] != "claimed" or order["claimed_by"] != self.identity:
            return substrate_client.Outcome("refused", None, json.dumps({"error": "not_claimant"}))
        order["status"] = "done" if tool.endswith("complete") else "failed"
        order["result"] = arguments.get("result")
        order["closed_at"] = "2026-12-11T00:02:00Z"
        self._emit_event(f"actions.work_order.{'completed' if order['status'] == 'done' else 'failed'}",
                         order["order_id"])
        return substrate_client.Outcome("ok", {
            "order_id": order["order_id"], "status": order["status"],
            "closed_at": order["closed_at"],
        })


def _consumer(transport: FakeQueueTransport, tmp_path: Path, **kw: Any) -> WakeConsumer:
    kw.setdefault("poll_s", 0.02)
    return WakeConsumer(transport=transport, state_dir=tmp_path, **kw)


def _records(tmp_path: Path) -> list[dict[str, Any]]:
    path = tmp_path / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --- named verification 1: a posted work order wakes a waiting consumer, claimed exactly once ------

def test_posted_work_order_wakes_waiting_consumer_and_is_claimed_exactly_once(tmp_path: Path) -> None:
    transport = FakeQueueTransport()
    consumer = _consumer(transport, tmp_path)
    result: dict[str, Any] = {}

    def wait() -> None:
        result["got"] = consumer.wait_for_order(timeout_s=5.0)

    thread = threading.Thread(target=wait)
    thread.start()
    time.sleep(0.15)  # the consumer is waiting; nothing is open yet
    assert "got" not in result
    transport.open_order("wo-1", task="repair the gate")
    thread.join(timeout=5.0)

    got = result["got"]
    assert got is not None and got.status == CLAIMED
    assert got.order is not None and got.order.order_id == "wo-1"
    assert got.order.task == "repair the gate"
    # claimed exactly once: the stored record holds one claim, by this consumer
    assert transport.orders["wo-1"]["status"] == "claimed"
    assert transport.orders["wo-1"]["claimed_by"] == "swarm-consumer"
    claims = [e for e in transport.events if e["payload"]["action"] == "actions.work_order.claimed"]
    assert len(claims) == 1
    # and the claim is in the swarm run record
    assert any(r["type"] == "substrate.wake.claimed" and r["payload"]["order_id"] == "wo-1"
               for r in _records(tmp_path))


def test_wait_for_order_times_out_with_nothing_open(tmp_path: Path) -> None:
    consumer = _consumer(FakeQueueTransport(), tmp_path)
    assert consumer.wait_for_order(timeout_s=0.2) is None


def test_wake_signal_file_wakes_the_consumer(tmp_path: Path) -> None:
    transport = FakeQueueTransport()
    wake_file = tmp_path / "wake.json"
    wake_file.write_text(json.dumps({"open": 0, "open_order_ids": []}), encoding="utf-8")
    consumer = _consumer(transport, tmp_path / "run", wake_file=wake_file, poll_s=5.0)
    result: dict[str, Any] = {}
    thread = threading.Thread(
        target=lambda: result.update(got=consumer.wait_for_order(timeout_s=5.0)))
    thread.start()
    time.sleep(0.15)
    transport.open_order("wo-wake")
    # the substrate queue watcher republishes the signal on the NOTIFY hint
    wake_file.write_text(json.dumps({"open": 1, "open_order_ids": ["wo-wake"]}), encoding="utf-8")
    thread.join(timeout=5.0)
    got = result.get("got")
    assert got is not None and got.status == CLAIMED and got.order.order_id == "wo-wake"


# --- named verification 3: claim rules, both ways ---------------------------------------------------

def test_first_claim_wins_two_consumers_race(tmp_path: Path) -> None:
    transport = FakeQueueTransport()
    transport.open_order("wo-race")
    alice = _consumer(transport, tmp_path / "a")
    bob_transport = FakeQueueTransport(identity="other-consumer")
    bob_transport.orders, bob_transport.events = transport.orders, transport.events
    bob_transport._lock = transport._lock  # one shared queue behind both doors
    bob = _consumer(bob_transport, tmp_path / "b")

    outcomes: dict[str, Any] = {}

    def race(name: str, consumer: WakeConsumer) -> None:
        outcomes[name] = consumer.claim("wo-race")

    threads = [threading.Thread(target=race, args=("alice", alice)),
               threading.Thread(target=race, args=("bob", bob))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    statuses = sorted(o.status for o in outcomes.values())
    assert statuses == [CLAIMED, REFUSED]  # exactly one winner
    loser = next(o for o in outcomes.values() if o.status == REFUSED)
    assert loser.rule == "not_open"
    claims = [e for e in transport.events if e["payload"]["action"] == "actions.work_order.claimed"]
    assert len(claims) == 1  # claimed exactly once, however the race landed


def test_second_claim_on_fresh_claim_refused_and_unknown_order_not_found(tmp_path: Path) -> None:
    transport = FakeQueueTransport()
    transport.open_order("wo-held")
    consumer = _consumer(transport, tmp_path)
    assert consumer.claim("wo-held").status == CLAIMED
    again = consumer.claim("wo-held")
    assert again.status == REFUSED and again.rule == "not_open"
    missing = consumer.claim("wo-nope")
    assert missing.status == REFUSED and missing.rule == "not_found"


def test_stale_claim_is_reclaimed_and_says_so(tmp_path: Path) -> None:
    transport = FakeQueueTransport(identity="first-holder")
    transport.open_order("wo-stale")
    first = _consumer(transport, tmp_path / "first")
    assert first.claim("wo-stale").status == CLAIMED
    transport.now_ms += STALE_MS + 1  # the standing claim ages past the window
    transport.identity = "second-holder"
    second = _consumer(transport, tmp_path / "second")
    got = second.claim("wo-stale")
    assert got.status == CLAIMED and got.reclaimed is True
    assert got.previous_claimed_by == "first-holder"
    assert transport.orders["wo-stale"]["claimed_by"] == "second-holder"


def test_only_the_standing_claimant_may_close(tmp_path: Path) -> None:
    transport = FakeQueueTransport(identity="holder")
    transport.open_order("wo-close")
    holder = _consumer(transport, tmp_path / "holder")
    assert holder.claim("wo-close").status == CLAIMED

    stranger_transport = FakeQueueTransport(identity="stranger")
    stranger_transport.orders, stranger_transport.events = transport.orders, transport.events
    stranger_transport._lock = transport._lock
    stranger = _consumer(stranger_transport, tmp_path / "stranger")
    refused = stranger.complete("wo-close", summary="not mine")
    assert refused.status == REFUSED and refused.rule == "not_claimant"
    assert transport.orders["wo-close"]["status"] == "claimed"

    closed = holder.complete("wo-close", summary="done", urls=["https://example.invalid/pr/1"])
    assert closed.status == "closed" and closed.order_status == "done"
    assert transport.orders["wo-close"]["result"]["summary"] == "done"
    assert any(r["type"] == "substrate.wake.completed" for r in _records(tmp_path / "holder"))


# --- named verification 2: a steering note posted mid-run is observed + recorded ---------------------

def test_steering_note_posted_mid_run_is_observed_and_recorded(tmp_path: Path) -> None:
    transport = FakeQueueTransport()
    consumer = _consumer(transport, tmp_path, correlation_id="corr-e5")
    assert consumer.poll_steering(graph_id="ut-e5") == []

    # mid-run: a steering directive and an HTIL answer land on the ledger
    transport.post_event(action="loop.steering-directive", session_id="sess-1",
                         graph_id="ut-e5", payload_extra={"text": "prefer the small fix"})
    transport.post_event(action="loop.htil.answer", session_id="sess-1",
                         graph_id="ut-e5", payload_extra={"question_id": "q-1", "answer": "yes"})
    transport.post_event(action="loop.steering-directive", session_id="sess-2",
                         graph_id="ut-other", payload_extra={"text": "not ours"})

    notes = consumer.wait_for_steering(timeout_s=2.0, graph_id="ut-e5")
    assert [n.action for n in notes] == ["loop.steering-directive", "loop.htil.answer"]
    assert notes[0].payload["text"] == "prefer the small fix"
    # delivered exactly once per consumer
    assert consumer.poll_steering(graph_id="ut-e5") == []
    # recorded in the run record
    observed = [r for r in _records(tmp_path) if r["type"] == "substrate.steering.observed"]
    assert len(observed) == 2
    assert {r["payload"]["action"] for r in observed} == {"loop.steering-directive", "loop.htil.answer"}
    assert all(r["correlation_id"] == "corr-e5" for r in observed)


# --- posture: off / unreachable are typed outcomes, never exceptions ----------------------------------

def test_off_and_unavailable_are_typed_outcomes(tmp_path: Path) -> None:
    off = WakeConsumer(env={}, state_dir=tmp_path)  # no SUBSTRATE_URL: the real door, off
    assert off.claim("wo-1").status == OFF
    assert off.queue() is None
    assert off.wait_for_order(timeout_s=0.1) is not None  # OFF surfaces at once, no hang

    class Down:
        def call(self, tool: str, arguments: dict[str, Any]) -> substrate_client.Outcome:
            return substrate_client.Outcome("unreachable")

    down = WakeConsumer(transport=Down(), state_dir=tmp_path)
    got = down.claim("wo-1")
    assert got.status == "unavailable"
    assert down.poll_steering() == []


def test_runlog_records_carry_no_new_event_kinds(tmp_path: Path) -> None:
    # every runlog type this module emits is registered in the tee's closed
    # vocabulary mapping (the full parse-level enforcement is test_substrate_tee)
    from swarm import substrate_tee

    for swarm_type in ("substrate.wake.claimed", "substrate.wake.completed",
                       "substrate.wake.failed", "substrate.steering.observed"):
        assert substrate_tee.kind_for(swarm_type) is not None
    assert runlog.emit is not None  # smoke: runlog import surface intact
