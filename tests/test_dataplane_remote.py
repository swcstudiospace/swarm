"""The runner's side of the server features, and the triggers it drives: CF-SWARM-01, 03, 05, 08, 12, 20 and 22."""
from __future__ import annotations

import json
import sqlite3
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from dataplane_harness import CLAIMED, HUMAN, PLANNED, RUNNING, add_task, open_plane
from swarm import substrate_client, substrate_tee
from swarm.clock import FakeClock
from swarm.dataplane import config, fleet, hedge, hooks, outbox, priorgraph, relay, runner, statechart, triggers
from swarm.dataplane.remote import Remote
from swarm.errors import SwarmError


class Server:
    """Answers data plane tool calls from a script; `down` answers nothing."""

    def __init__(self, tmp_path, reply=None):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.events: list[dict[str, Any]] = []
        self.down = False
        self.reply = reply or (lambda tool, args: {"ok": True, "record": {"key": "k", "state": "held"}})
        self.remote = Remote(tmp_path, {}, call=self._call, post=self._post)

    def _call(self, tool, args, agent):
        if self.down:
            return substrate_client.Outcome("unreachable")
        self.calls.append((tool, args))
        return substrate_client.Outcome("ok", self.reply(tool, args))

    def _post(self, body, agent):
        if not self.down:
            self.events.append(body)
        return not self.down


def test_nothing_is_on_unless_named_and_an_unknown_name_is_refused():
    assert not config.settings({})
    with pytest.raises(SwarmError, match="unknown"):
        config.settings({config.REMOTE_ENV: "export,everything"})


def test_given_the_database_is_down_when_tasks_move_then_transitions_commit_locally_and_export_later_in_order(tmp_path):
    clock = FakeClock()
    plane = open_plane(tmp_path, clock)
    server = Server(tmp_path)
    server.down = True
    add_task(plane.store, "work", *PLANNED)
    status = outbox.export_transitions(plane, server.remote, host="h1", store_id="s1")
    assert (status.sent, status.pending) == (0, 2) and plane.store.get("work")["state"] == "PLANNED"
    server.down = False
    assert outbox.export_transitions(plane, server.remote, host="h1", store_id="s1").sent == 0  # still backing off
    clock.advance(60)
    assert outbox.export_transitions(plane, server.remote, host="h1", store_id="s1").sent == 2
    assert [a["input"]["to"] for _t, a in server.calls] == ["VALIDATED", "PLANNED"]


def test_a_backlog_past_the_bound_drops_the_oldest_and_counts_them(tmp_path):
    plane = open_plane(tmp_path)
    server = Server(tmp_path)
    add_task(plane.store, "work", *CLAIMED)
    source = "SELECT id, to_state FROM transitions WHERE from_state IS NOT NULL"
    seen: list[str] = []
    status = outbox.drain(plane, "t", source, (), lambda row: seen.append(row[1]) or server.remote.create("x", {}),
                          capacity=1)
    assert (status.overflow, status.sent, seen) == (2, 1, ["CLAIMED"])


def test_given_a_host_with_a_stale_file_when_a_run_starts_then_drift_is_reported_with_both_digests(tmp_path):
    def reply(tool, args):
        if args.get("query") == "status":
            return {"ok": True, "result": {"live": "drifted"}}
        if args.get("query") == "published":
            return {"ok": True, "result": {"published": {"digest": "f" * 64}}}
        return {"ok": True, "record": {"key": "loop-contract@1.0", "state": "pinned"}}

    plane = open_plane(tmp_path)
    emitted: list[tuple[str, dict[str, Any]]] = []
    plane.emit = lambda kind, payload, **kw: emitted.append((kind, payload))  # type: ignore[method-assign]
    assert relay.verify_contract(plane, Server(tmp_path, reply).remote, run_id="r", host="h1") == "drifted"
    assert emitted[0][1]["registry_digest"] == "f" * 64 and len(emitted[0][1]["local_digest"]) == 64


def test_given_the_registry_is_down_when_a_run_starts_then_it_is_not_reported_as_conformant(tmp_path):
    server = Server(tmp_path)
    server.down = True
    assert relay.verify_contract(open_plane(tmp_path), server.remote, run_id="r", host="h1") == "unverified"


def test_without_the_shared_store_a_host_admits_only_up_to_the_reduced_ceiling(tmp_path):
    server = Server(tmp_path)
    server.down = True
    share = fleet.FairShare(server.remote, "h1", "o/r", "omp", 60)
    assert share.admit("a", running=fleet.DEFAULT_LOCAL_CEILING - 1) is None
    assert share.admit("b", running=fleet.DEFAULT_LOCAL_CEILING) == "fairshare:local-ceiling:4"


def test_a_contended_region_defers_the_task_and_a_held_one_heartbeats_with_its_session(tmp_path):
    state = ["contended"]
    server = Server(tmp_path, lambda tool, args: {"ok": True, "record": {"key": "lease-1", "state": state[0]}})
    regions = fleet.Regions(server.remote, "h1", "o/r")
    task = {"task_id": "t", "notes_json": {"claims": ["swarm/api/*.py"]}}
    assert regions.admit(task, "A05@h1:g", "A05") == "region:contended"
    state[0] = "held"
    assert regions.admit(task, "A05@h1:g", "A05") is None
    first, again = (args["input"]["taskId"] for tool, args in server.calls if tool == "dataplane_act")
    assert first == again  # the same queued request
    regions.beat("t", "A05", None)
    assert server.events[0]["session_id"] == "A05@h1:g"


def test_more_than_fifty_write_prefixes_are_widened_to_their_parents_not_dropped(tmp_path):
    server = Server(tmp_path, lambda tool, args: {"ok": True, "record": {"key": "lease-1", "state": "held"}})
    regions = fleet.Regions(server.remote, "h1", "o/r")
    task = {"task_id": "t", "notes_json": {"claims": ["docs/*.md", *(f"src/d{i}/*.py" for i in range(50))]}}
    assert regions.admit(task, "A05@h1:g", "A05") is None
    assert [r["pathPrefix"] for r in server.calls[0][1]["input"]["regions"]] == ["docs", "src"]


def test_an_authoritative_chart_refuses_a_write_that_bypasses_the_task_store(tmp_path):
    plane = open_plane(tmp_path)
    statechart.start(plane, actor=HUMAN, min_transitions=1)
    add_task(plane.store, "dep", *PLANNED)
    add_task(plane.store, "work", *PLANNED, depends_on=["dep"])
    statechart.fold(plane)
    statechart.enable(plane, actor=HUMAN)
    outside = sqlite3.connect(plane.store.path)
    with pytest.raises(sqlite3.IntegrityError, match="authoritative chart"):
        outside.execute("UPDATE tasks SET state='CLAIMED' WHERE task_id='work'")
    with pytest.raises(sqlite3.IntegrityError, match="authoritative chart"):
        outside.execute("UPDATE tasks SET state='DONE' WHERE task_id='dep'")
    outside.execute("UPDATE tasks SET state='CLAIMED' WHERE task_id='dep'")


def test_a_bid_round_awards_each_planned_task_and_routing_follows_the_award(tmp_path):
    clock = FakeClock()
    plane = open_plane(tmp_path, clock)
    add_task(plane.store, "work", *PLANNED)
    triggers.bid_rounds(plane, "run-1", sleep=clock.advance)
    task = plane.store.get("work")
    assert hooks.assignee(plane.store, task) == task["assigned_to"] is not None


class Watched:
    def __init__(self):
        self.reasons: list[str] = []

    def stop(self, reason):
        self.reasons.append(reason)


def _runner(tmp_path, server, monkeypatch, *, remote=(), triggers_=(), **kwargs):
    monkeypatch.setattr(substrate_tee, "lookup_graph_id", lambda *a, **k: "ut-abc-01234567")
    settings = config.Settings(frozenset(remote), frozenset(triggers_), "h1")
    return runner.RunnerPlane(settings, repo=tmp_path, store_path=tmp_path / ".swarm" / "tasks.db", correlation_id="run-1",
                              task_timeout_s=60, runtime="omp", env={}, remote=server.remote, **kwargs)


def test_a_dispatch_registers_its_subagent_and_reports_its_unit_outcome(tmp_path, monkeypatch):
    plane, server = open_plane(tmp_path), Server(tmp_path)
    add_task(plane.store, "work", *PLANNED)
    run = _runner(tmp_path, server, monkeypatch, remote=("events",), triggers_=("subagents",))
    run.dispatched(plane.store.get("work"), "A05")
    run.finished("work", "A05", "FAILED", "E-TIMEOUT: task_timeout exceeded")
    [record] = plane.records("CF-SWARM-05")
    assert record.data["result"] == "FAILED" and record.data["node_id"] == "work"
    assert server.events[0]["payload"] == {"action": "fanout.unit", "pool_id": "run-1", "failure_class": "E-TIMEOUT",
                                           "unit_id": "work", "outcome": "failed"}


def test_a_gate_verdict_is_published_once_with_a_gate_segment_in_its_action(tmp_path):
    plane, server = open_plane(tmp_path), Server(tmp_path)
    add_task(plane.store, "work", *PLANNED)
    plane.store.conn.execute("INSERT INTO verdicts (task_id, gate, verdict, ts) VALUES ('work','qa','pass',0)")
    plane.store.conn.commit()

    def export():
        return outbox.export_gates(plane, server.remote, correlation_id="run-1", graph_id="g", store_id="s")

    assert (export().sent, export().sent) == (1, 0)
    assert server.events[0]["payload"]["action"] == "swarm.gate.result" and server.events[0]["node_id"] == "work"


def test_given_a_stalled_critical_task_when_the_hedge_finishes_first_then_the_primary_is_stopped(tmp_path, monkeypatch):
    for args in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i", "--allow-empty"]):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True)
    plane, server = open_plane(tmp_path), Server(tmp_path)
    add_task(plane.store, "work", *RUNNING, priority="P0", notes={"isolate": "worktree", "branch": "swarm/p/work"})
    plane.store.conn.execute("UPDATE transitions SET ts=ts-10000")
    plane.store.conn.commit()
    result = {"state": "IN_REVIEW"}
    run = _runner(tmp_path, server, monkeypatch, triggers_=("hedge",),
                  run_session=lambda task, agent, tree, watch: ("out", {}, result), new_watch=Watched)
    run.dispatched(plane.store.get("work"), "A05")
    primary = Watched()
    run.watching("work", primary)
    run.flights["work"].started -= 10000
    run.tick()
    run.flights["work"].hedge[3].join(30)
    assert primary.reasons == ["hedge: superseded by hedge-1"]
    win = run.take_hedge("work")
    assert win is not None and win.result == result
    assert hedge.may_merge(plane, "work", "hedge-1") and not hedge.may_merge(plane, "work", hedge.PRIMARY)


def test_a_finished_attempt_offers_its_context_under_the_current_lease_epoch(tmp_path, monkeypatch):
    def reply(tool, args):
        if tool == "graph_get":
            return {"nodes": [{"node_id": "work", "lease_epoch": 4}]}
        return {"ok": True, "record": {"key": "g/work:4", "state": "offered"}}

    server = Server(tmp_path, reply)
    _runner(tmp_path, server, monkeypatch, remote=("handover",)).attempt_ended("work", "A05", "FAILED", "tests fail")
    created = server.calls[-1][1]["input"]
    assert (created["leaseEpoch"], created["note"]) == (4, "tests fail")


def test_given_a_finished_run_when_the_server_cannot_seal_it_then_the_proof_stays_pending(tmp_path):
    server = Server(tmp_path, lambda tool, args: {"ok": True, "result": {"terminal": False, "root": None}})
    assert relay.seal_run(server.remote, "g") == "pending:not-terminal" and len(server.calls) == 1


def test_given_the_plane_is_down_when_planning_then_a_plan_is_still_produced_and_marked_degraded(tmp_path):
    server = Server(tmp_path)
    server.down = True
    got = priorgraph.query(server.remote, goal="add export", repo="o/r", head="a" * 40)
    assert got["degraded"] is True and got["hits"] == []


def test_a_served_prior_graph_record_without_hits_is_degraded_not_an_error(tmp_path):
    server = Server(tmp_path, lambda tool, args: {"ok": True, "record": {"key": "k1", "state": "served"}})
    got = priorgraph.query(server.remote, goal="add export", repo="o/r", head="a" * 40)
    assert got["degraded"] is True and got["hits"] == []


def test_given_a_gated_task_when_the_operator_answers_remotely_then_the_answer_is_applied_once(tmp_path):
    item = SimpleNamespace(id="Q1", status="OPEN", header="h", question="q", why="", options=[], answer=None)
    recorded: list[str] = []

    def record_answer(item_id, answer, approver, key, *, approver_proof):
        recorded.append(answer)
        item.status, item.answer = "ANSWERED", answer
        return SimpleNamespace(already_recorded=False, answer=answer)

    store = SimpleNamespace(path=tmp_path / "hitl.jsonl", record_answer=record_answer,
                            ledger_view=lambda: SimpleNamespace(items=[item]))
    server = Server(tmp_path, lambda tool, args: {"ok": True, "record": {
        "state": "answered", "data": {"answer": {"answer": "yes"}}}})
    bridge = relay.HitlRelay(server.remote, store, "k" * 40, "owner", "g", "o/r")
    assert (bridge.sync(), bridge.sync(), recorded) == (["Q1"], [], ["yes"])


@pytest.mark.parametrize(("code", "status"), [
    ("dataplane.unavailable", "down"), ("dataplane.forbidden", "down"), ("dataplane.refused", "refused")])
def test_only_a_verdict_on_the_request_is_a_refusal(tmp_path, monkeypatch, code, status):
    said = json.dumps({"ok": False, "code": code, "error": "no"})
    rpc = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "content": [{"type": "text", "text": said}]}})
    monkeypatch.setattr(substrate_client, "_request", lambda *a, **k: (200, rpc))
    env = {"SUBSTRATE_URL": "http://127.0.0.1:9", "SUBSTRATE_TOKEN": "t"}
    got = Remote(tmp_path, env).create("CF-SWARM-22", {})
    assert (got.status, got.body["code"]) == (status, code)
