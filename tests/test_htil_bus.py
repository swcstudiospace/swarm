"""P-SPE-20 Phase 5, E6: the HTIL bus round trip.

The named verification, executed against a fake transport that keeps
the bus's own contract (agent-substrate `loop-htil-bus.ts`): a graph
node enters NODE_WAITING_ON_HTIL -> the wait is visible on the bus
surface with its fingerprint -> a posted answer produces exactly one
scheduler transition of the answered kind, recorded as a contract
event; the burn figure in the status view matches the wait's age.

- publish: the wait lands on the bus (htil_ask) with the bus's shape
  fingerprint (replicated exactly, verified against the server's);
  a repeat ask of the same shape dedups onto the open item;
- visibility: the item reads back on the bus queue surface, and the
  status view (`swarm.waiting`) explains the same wait with the same
  fingerprint and a burn equal to the wait's age (and to the bus's
  own wait_ms);
- round trip: an answer posted through the bus's answer door arrives
  as a `loop.htil.answer` event on the E5 wake channel and drives
  exactly one transition (resume / rework / escalate), recorded as
  `htil.transition` in the run record; redelivery drives no second;
- posture: off / refused are typed outcomes, never exceptions; no new
  event kinds (both runlog types map onto the closed vocabulary).
"""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import Any

from swarm import htil_bus, substrate_client, waiting
from swarm.htil_bus import (
    ESCALATE,
    OFF,
    PUBLISHED,
    REFUSED,
    RESUME,
    REWORK,
    HtilBusClient,
    HtilScheduler,
    PendingWait,
    shape_fingerprint,
)
from swarm.profiles.ultrathink import UpliftNode, execute_uplift_dag
from swarm.substrate_wake import WakeConsumer

NOW_MS = 1_700_000_000_000
THRESHOLDS_MS = {"critical": 4 * 3600_000, "high": 24 * 3600_000, "normal": 72 * 3600_000}


class FakeBusTransport:
    """The substrate HTIL bus contract in memory, behind the MCP shapes.

    Mirrors loop-htil-bus.ts: ask dedups by shape fingerprint onto an
    open item (attaching the asker); answer stores the answer and
    emits the `loop.htil.answer` ledger event carrying the asking
    graph's ids; the queue projects open items with SLA burn + wait.
    One transport instance plays both the bus client and the wake
    consumer's events_query door, as the live surface does.
    """

    def __init__(self) -> None:
        self.questions: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._seq = 0
        self.now_ms = NOW_MS

    # -- helpers -------------------------------------------------------------------
    def _emit(self, action: str, *, graph_id: str, node_id: str | None,
              payload_extra: dict[str, Any]) -> None:
        self._seq += 1
        payload: dict[str, Any] = {"action": action, "runtime": "htil-bus"}
        payload.update(payload_extra)
        row: dict[str, Any] = {
            "ts": f"2026-12-11T00:{self._seq // 60:02d}:{self._seq % 60:02d}Z",
            "session_id": "htil-bus-session",
            "graph_id": graph_id,
            "payload": payload,
        }
        if node_id:
            row["node_id"] = node_id
        self.events.append(row)

    # -- the transport contract ------------------------------------------------------
    def call(self, tool: str, arguments: dict[str, Any]) -> substrate_client.Outcome:
        with self._lock:
            if tool == "htil_ask":
                return self._ask(arguments)
            if tool == "htil_queue":
                return self._queue(arguments)
            if tool == "htil_answer":
                return self._answer(arguments)
            if tool == "events_query":
                return substrate_client.Outcome("ok", {"events": list(self.events)})
            return substrate_client.Outcome("error", detail=f"unknown tool {tool}")

    def _ask(self, args: dict[str, Any]) -> substrate_client.Outcome:
        fp = shape_fingerprint(str(args["header"]), str(args["question"]),
                               tuple(args.get("options") or ()))
        qid = str(args.get("question_id") or f"htil-{fp[:12]}")
        existing = self.questions.get(qid)
        if existing is not None and existing["fingerprint"] != fp:
            return substrate_client.Outcome(
                "refused", detail=json.dumps({"error": "bad_request",
                                              "message": "question_id already names a different shape"}))
        for row in self.questions.values():
            if row["fingerprint"] == fp and row["status"] == "open":
                row["askers"] += 1
                self._emit("loop.htil.ask", graph_id=str(args["graph_id"]),
                           node_id=args.get("node_id"),
                           payload_extra={"question_id": row["question_id"], "fingerprint": fp,
                                          "project": args["project"], "deduped": True})
                return substrate_client.Outcome("ok", {
                    "question_id": row["question_id"], "deduped": True, "status": "open",
                    "severity": row["severity"], "due_at": row["due_at"],
                    "fingerprint": fp, "askers": row["askers"]})
        severity = str(args.get("severity") or "normal")
        row = {
            "question_id": qid, "fingerprint": fp, "project": args["project"],
            "graph_id": args["graph_id"], "node_id": args.get("node_id"),
            "header": args["header"], "question": args["question"],
            "severity": severity, "status": "open", "askers": 1,
            "asked_ms": self.now_ms,
            "due_at": f"due+{THRESHOLDS_MS[severity]}ms",
            "answer": None, "answered_by": None,
        }
        self.questions[qid] = row
        self._emit("loop.htil.ask", graph_id=row["graph_id"], node_id=row["node_id"],
                   payload_extra={"question_id": qid, "fingerprint": fp,
                                  "project": row["project"], "deduped": False})
        return substrate_client.Outcome("ok", {
            "question_id": qid, "deduped": False, "status": "open", "severity": severity,
            "due_at": row["due_at"], "fingerprint": fp, "askers": 1})

    def _queue(self, args: dict[str, Any]) -> substrate_client.Outcome:
        items = []
        for row in self.questions.values():
            if row["status"] != "open":
                continue
            if args.get("project") and row["project"] != args["project"]:
                continue
            wait_ms = self.now_ms - row["asked_ms"]
            items.append({
                "question_id": row["question_id"], "header": row["header"],
                "question": row["question"], "project": row["project"],
                "graph_id": row["graph_id"], "node_id": row["node_id"],
                "severity": row["severity"], "burn": "healthy",
                "wait_ms": wait_ms, "due_at": row["due_at"], "expiry": None,
                "askers": row["askers"]})
        return substrate_client.Outcome("ok", {
            "counts": {"open": len(items), "answered": 0, "expired": 0}, "items": items, "expired": []})

    def _answer(self, args: dict[str, Any]) -> substrate_client.Outcome:
        row = self.questions.get(str(args["question_id"]))
        if row is None:
            return substrate_client.Outcome(
                "refused", detail=json.dumps({"error": "not_found", "message": "no such question"}))
        if row["status"] != "open":
            return substrate_client.Outcome(
                "refused", detail=json.dumps({"error": "not_open", "message": "already answered"}))
        row["status"] = "answered"
        row["answer"] = args["answer"]
        row["answered_by"] = args.get("answered_by")
        self._emit("loop.htil.answer", graph_id=row["graph_id"], node_id=row["node_id"],
                   payload_extra={"question_id": row["question_id"], "fingerprint": row["fingerprint"],
                                  "project": row["project"], "answer": args["answer"],
                                  "answered_by": args.get("answered_by")})
        return substrate_client.Outcome("ok", {
            "question_id": row["question_id"], "status": "answered",
            "answered_at": "2026-12-11T01:00:00Z"})


def _records(state_dir: Path) -> list[dict[str, Any]]:
    path = state_dir / "events.jsonl"
    if not path.exists():
        path = state_dir / ".swarm" / "events.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _client(bus: FakeBusTransport, state_dir: Path, **kw: Any) -> HtilBusClient:
    return HtilBusClient(transport=bus, state_dir=state_dir, correlation_id="corr-e6", **kw)


# --- fingerprint: the bus's own rule, replicated --------------------------------------


def test_shape_fingerprint_matches_the_bus_rule() -> None:
    # canonical JSON (sorted keys, compact) of the normalised shape, SHA-256 —
    # the expectation is built here from the literal canonical text, not from
    # the module under test.
    canonical = '{"header":"token","options":["a","b"],"question":"which token"}'
    expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    got = shape_fingerprint("  Token? ", "Which   TOKEN.", [{"label": "B"}, {"label": "a"}])
    assert got == expected
    # project/graph/why are not in the shape: only header/question/labels count
    assert shape_fingerprint("Token", "Which token", [{"label": "a"}, {"label": "b"}]) == expected


# --- publish + visibility + burn -------------------------------------------------------


def test_publish_lands_on_bus_with_fingerprint_and_burn_matches(tmp_path: Path) -> None:
    bus = FakeBusTransport()
    client = _client(bus, tmp_path)
    created_s = NOW_MS / 1000 - 90.0  # the wait is 90 s old
    out = client.publish_wait(
        question_id="q-e6-1", project="ultrathink", graph_id="ut-e6", node_id="n1",
        header="Token?", question="Which token should the run use?",
        options=[{"label": "Spark"}, {"label": "Ember"}], sla_class="standard",
        created_s=created_s,
    )
    assert out.status == PUBLISHED
    assert out.deduped is False
    assert out.fingerprint == out.local_fingerprint
    assert out.fingerprint == shape_fingerprint(
        "Token?", "Which token should the run use?", ({"label": "Spark"}, {"label": "Ember"}))

    # visible on the bus surface (the queue read), same question
    item = client.queue_item("q-e6-1", project="ultrathink")
    assert item is not None
    assert item.node_id == "n1" and item.graph_id == "ut-e6"
    assert item.wait_ms == 0  # the fake bus clock has not advanced since the ask

    # the status view explains the same wait: fingerprint carried, and the
    # burn figure equals the wait's age
    task = {"task_id": "t1", "state": "IN_PROGRESS", "notes_json": {"bus_wait": dict(out.record)}}
    explained = waiting.explain_waiting([task], now_s=NOW_MS / 1000)
    assert len(explained) == 1
    assert explained[0]["kind"] == "bus"
    assert explained[0]["item_id"] == "q-e6-1"
    assert explained[0]["fingerprint"] == out.fingerprint
    assert explained[0]["published"] is True
    assert explained[0]["burn_s"] == 90.0

    # and the bus's own age measure agrees once its clock advances by the age
    bus.now_ms += 90_000
    item = client.queue_item("q-e6-1")
    assert item is not None and item.wait_ms == 90_000
    assert htil_bus.burn_for_record(out.record, now_s=NOW_MS / 1000)["burn_s"] * 1000 == item.wait_ms


def test_publish_dedups_by_shape_onto_the_open_item(tmp_path: Path) -> None:
    bus = FakeBusTransport()
    client = _client(bus, tmp_path)
    first = client.publish_wait(question_id="q-a", project="ultrathink", graph_id="g1",
                                node_id="n1", header="Token?", question="Which token?")
    second = client.publish_wait(question_id="q-b", project="swarm", graph_id="g2",
                                 node_id="n9", header="token", question="which token")
    assert first.status == PUBLISHED and second.status == PUBLISHED
    assert second.deduped is True
    assert second.question_id == "q-a"  # attached to the open item, not a new one
    assert len(bus.questions) == 1


# --- the named round trip ----------------------------------------------------------------


def test_round_trip_wait_published_answer_drives_exactly_one_transition(tmp_path: Path) -> None:
    bus = FakeBusTransport()
    client = _client(bus, tmp_path)
    consumer = WakeConsumer(transport=bus, state_dir=tmp_path, record=False)
    scheduler = HtilScheduler(consumer, state_dir=tmp_path, correlation_id="corr-e6")

    # a graph node enters NODE_WAITING_ON_HTIL, published by the profile
    result = execute_uplift_dag(
        [UpliftNode(node_id="n1", wait_kind="htil", item_id="q-rt-1",
                    query="Which token should the run use?")],
        htil_bus=client, graph_id="ut-e6",
    )
    assert result.final_states["n1"].value == "NODE_WAITING_ON_HTIL"
    wait_events = [e for e in result.events_for("n1") if e.state.value == "NODE_WAITING_ON_HTIL"]
    assert wait_events[0].detail["stub"] is False
    assert wait_events[0].detail["publish_status"] == PUBLISHED
    record = wait_events[0].detail["bus_wait"]
    assert record["fingerprint"]  # the wait carries its shape fingerprint

    # the wait is visible on the bus surface with its fingerprint (ask event)
    assert client.queue_item("q-rt-1") is not None
    ask_events = [e for e in bus.events if e["payload"]["action"] == "loop.htil.ask"]
    assert ask_events and ask_events[0]["payload"]["fingerprint"] == record["fingerprint"]

    scheduler.register(PendingWait(question_id="q-rt-1", node_id="n1",
                                   graph_id="ut-e6", record=record))

    # the owner's answer is posted through the bus's own answer door
    answered = client.answer(question_id="q-rt-1", answer="resume", answered_by="owner")
    assert answered.status == "answered"

    # exactly one scheduler transition of the answered kind, recorded
    applied = scheduler.wait_and_apply(timeout_s=1.0, graph_id="ut-e6")
    assert len(applied) == 1
    assert applied[0].kind == RESUME
    assert applied[0].from_state == "NODE_WAITING_ON_HTIL"
    assert applied[0].to_state == "NODE_RESUMED"
    assert scheduler.pending() == []

    records = [r for r in _records(tmp_path) if r["type"] == "htil.transition"]
    assert len(records) == 1
    assert records[0]["payload"]["transition"] == RESUME
    assert records[0]["payload"]["question_id"] == "q-rt-1"
    assert records[0]["payload"]["action"] == "swarm.htil.transition"

    # a redelivery / second poll drives no second transition
    assert scheduler.poll_and_apply(graph_id="ut-e6") == []
    assert len([r for r in _records(tmp_path) if r["type"] == "htil.transition"]) == 1


def test_answer_kinds_rework_and_escalate(tmp_path: Path) -> None:
    bus = FakeBusTransport()
    client = _client(bus, tmp_path)
    consumer = WakeConsumer(transport=bus, state_dir=tmp_path, record=False)
    scheduler = HtilScheduler(consumer, state_dir=tmp_path, record=False)

    for qid, answer, kind in (("q-rw", "rework", REWORK), ("q-esc", "escalate", ESCALATE)):
        out = client.publish_wait(question_id=qid, project="ultrathink", graph_id="ut-e6",
                                  node_id=qid, header=f"H {qid}", question=f"Q {qid}?")
        assert out.status == PUBLISHED
        scheduler.register(PendingWait(question_id=qid, node_id=qid, graph_id="ut-e6"))
        assert client.answer(question_id=qid, answer=answer, answered_by="owner").status == "answered"

    applied = scheduler.poll_and_apply(graph_id="ut-e6")
    assert {t.question_id: t.kind for t in applied} == {"q-rw": REWORK, "q-esc": ESCALATE}
    assert {t.question_id: t.to_state for t in applied} == {
        "q-rw": "NODE_REWORK", "q-esc": "NODE_ESCALATED"}


def test_substantive_answer_resumes_with_the_answer_text(tmp_path: Path) -> None:
    bus = FakeBusTransport()
    client = _client(bus, tmp_path)
    consumer = WakeConsumer(transport=bus, state_dir=tmp_path, record=False)
    scheduler = HtilScheduler(consumer, state_dir=tmp_path, record=False)
    client.publish_wait(question_id="q-sub", project="ultrathink", graph_id="ut-e6",
                        node_id="n1", header="Token?", question="Which token?")
    scheduler.register(PendingWait(question_id="q-sub", node_id="n1", graph_id="ut-e6"))
    client.answer(question_id="q-sub", answer="Use the Spark token", answered_by="owner")
    applied = scheduler.poll_and_apply(graph_id="ut-e6")
    assert len(applied) == 1
    assert applied[0].kind == RESUME
    assert applied[0].answer == "Use the Spark token"


# --- posture ------------------------------------------------------------------------------


def test_off_and_refused_are_typed_outcomes(tmp_path: Path) -> None:
    off = HtilBusClient(env={}, state_dir=tmp_path)  # no SUBSTRATE_URL: the real door, off
    got = off.publish_wait(question_id="q-off", project="p", graph_id="g",
                           header="H", question="Q?")
    assert got.status == OFF
    assert off.queue() is None

    bus = FakeBusTransport()
    client = _client(bus, tmp_path)
    assert client.answer(question_id="q-missing", answer="resume",
                         answered_by="owner").status == REFUSED
    refused = client.answer(question_id="q-missing", answer="resume", answered_by="owner")
    assert refused.rule == "not_found"


def test_runlog_records_carry_no_new_event_kinds() -> None:
    from swarm import substrate_tee

    for swarm_type in ("htil.bus.published", "htil.transition"):
        assert substrate_tee.kind_for(swarm_type) == "note"


def test_profile_without_bus_still_stubs(tmp_path: Path) -> None:
    result = execute_uplift_dag([UpliftNode(node_id="n1", wait_kind="htil", item_id="q-x")])
    wait_events = [e for e in result.events_for("n1") if e.state.value == "NODE_WAITING_ON_HTIL"]
    assert wait_events[0].detail["stub"] is True
