"""Defects found in review of the data plane: each test holds one of them shut."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from types import SimpleNamespace

import pytest

from conftest import ROOT
from dataplane_harness import A01, CLAIMED, HUMAN, PLANNED, RUNNING, add_done, add_task, open_plane
from swarm import runlog, substrate_client, substrate_tee
from swarm.clock import FakeClock
from swarm.dataplane import (__main__ as cli, config, fleet, lanes, merge_queue, outbox, quarantine, realm, replay, runner,
                             snapshots, supervision)
from swarm.dataplane.core import Actor, each
from swarm.dataplane.remote import Remote
from swarm.errors import SwarmError
from swarm.taskstore import TaskState as S

KEY = "k" * 40


def _runner_module():
    spec = importlib.util.spec_from_file_location("swarm_run_review_under_test", ROOT / "scripts" / "swarm_run.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _repo(path):
    path.mkdir(exist_ok=True)
    _git(path, "init", "-qb", "main")
    _git(path, "commit", "-qm", "base", "--allow-empty")
    return path


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@localhost", *args], check=True,
                   capture_output=True)


def _remote(tmp_path, answer):
    return Remote(tmp_path, {}, call=lambda tool, args, agent: answer(tool, args), post=lambda body, agent: True)


# -- fleet and server replies

def test_a_waiting_ticket_is_kept_until_granted_and_the_grant_is_read_back(tmp_path):
    state, tickets = ["waiting"], []

    def answer(tool, args):
        if args.get("action") == "create":
            tickets.append(args["input"]["ticketId"])
            return substrate_client.Outcome("ok", {"ok": True, "record": {"state": "waiting"}})
        if args.get("action") == "return":
            raise AssertionError("a queued ticket was returned")
        return substrate_client.Outcome("ok", {"ok": True, "record": {"state": state[0]}})

    share = fleet.FairShare(_remote(tmp_path, answer), "h1", "o/r", "omp", 60)
    assert share.admit("a", running=0) == "fairshare:waiting"
    share.release("a")
    state[0] = "granted"
    assert share.admit("a", running=0) is None
    assert tickets[0] == tickets[1] and share.tickets == {"a": tickets[0]} and not share.pending


@pytest.mark.parametrize(("value", "status"), [
    ({"ok": False, "code": "dataplane.invalid-input"}, "refused"), ({"ok": False, "code": "dataplane.disabled"}, "down"),
    ({"ok": False, "code": "dataplane.unavailable"}, "down"), (None, "down")],
    ids=["verdict", "disabled", "database-down", "bad-token"])
def test_only_a_verdict_on_the_request_passes_a_transition_over(tmp_path, value, status):
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", "VALIDATED")
    remote = _remote(tmp_path, lambda tool, args: substrate_client.Outcome("refused", value))
    assert remote.create("CF-SWARM-03", {}).status == status
    got = outbox.export_transitions(plane, remote, host="h1", store_id="s1")
    assert (got.rejected, got.pending) == ((1, 0) if status == "refused" else (0, 1))


def test_each_store_has_its_own_lasting_id_for_idempotency_keys(tmp_path):
    first, second = open_plane(tmp_path / "a"), open_plane(tmp_path / "b")
    assert outbox.store_id(first) == outbox.store_id(open_plane(tmp_path / "a")) != outbox.store_id(second)


def test_a_data_plane_event_names_the_orchestrator_and_the_run_of_its_task(tmp_path):
    plane = open_plane(tmp_path)
    add_task(plane.store, "work")
    plane.emit("swarm.task.released", {"task_id": "work"}, task_id="work")
    [event] = runlog.read_events(event_type="swarm.task.released", state_dir=plane.store.path.parent)
    assert (substrate_tee.agent_of(event), event["correlation_id"]) == ("A01", "run-1")


# -- hedging

class Watched:
    def __init__(self):
        self.reasons: list[str] = []

    def stop(self, reason):
        self.reasons.append(reason)


def _hedging(tmp_path, monkeypatch, notes, leave_dirty):
    _repo(tmp_path)
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *RUNNING, priority="P0", notes=notes)
    plane.store.conn.execute("UPDATE transitions SET ts=ts-10000")
    plane.store.conn.commit()
    monkeypatch.setattr(substrate_tee, "lookup_graph_id", lambda *a, **k: None)
    seen: list[str] = []

    def session(task, agent, tree, watch):
        seen.append(task["notes_json"]["branch"])
        if leave_dirty:
            (tree / "half-written").write_text("x")
        return "out", {}, {"state": "IN_REVIEW"}

    run = runner.RunnerPlane(config.Settings(frozenset(), frozenset({"hedge"}), "h1"), repo=tmp_path,
                             store_path=plane.store.path, correlation_id="run-1", task_timeout_s=60, runtime="omp",
                             env={}, run_session=session, new_watch=Watched)
    run.dispatched(plane.store.get("work"), "A05")
    primary = Watched()
    run.watching("work", primary)
    run.flights["work"].started -= 10000
    run.tick()
    hedged = run.flights["work"].hedge
    if hedged is not None:
        hedged[3].join(30)
    return primary.reasons, seen


LANE = {"isolate": "worktree", "branch": "swarm/p/a"}


def test_a_hedge_works_on_its_own_branch_and_wins_only_with_a_committed_tree(tmp_path, monkeypatch):
    reasons, seen = _hedging(tmp_path, monkeypatch, LANE, leave_dirty=True)
    assert seen == ["hedge/work-a1"] and reasons == []


@pytest.mark.parametrize("notes", [{}, {**LANE, "gate": "quality", "gate_for": []}], ids=["main-tree", "gate"])
def test_work_that_cannot_be_landed_from_a_branch_is_not_hedged(tmp_path, monkeypatch, notes):
    assert _hedging(tmp_path, monkeypatch, notes, leave_dirty=False) == ([], [])


@pytest.mark.parametrize(("stop", "state", "merged"), [
    ("hedge: superseded by hedge-1", "IN_REVIEW", "hedge/T1-a1"),
    ("lease lost", "FAILED", "swarm/p/a")], ids=["hedge-won", "lease-lost-first"])
def test_a_hedge_result_lands_only_when_the_hedge_stopped_the_primary(tmp_path, monkeypatch, stop, state, merged):
    mod = _runner_module()
    repo = _repo(tmp_path / "repo")
    plane = open_plane(tmp_path)
    add_task(plane.store, "T1", *PLANNED, notes={"branch": "swarm/p/a"}, capability="code.backend")
    add_task(plane.store, "join", *PLANNED, depends_on=["T1"], notes={"role": "join", "merge_branches": ["swarm/p/a"]})
    win = runner.HedgeWin("hedge-1", tmp_path / "hedge-tree", "hedge/T1-a1", "out", {},
                          {"task_id": "T1", "state": "IN_REVIEW"})
    plane_stub = SimpleNamespace(watching=lambda *a: None, context=lambda *a: "", take_hedge=lambda tid: win,
                                 attempt_ended=lambda *a: None)

    def stopped(*_a):
        raise mod.LeaseStopped(stop, "", {})

    monkeypatch.setattr(mod, "run_guarded_session", stopped)
    args = SimpleNamespace(dry_run=False, task_timeout=30, _dataplane=plane_stub)
    ctx = SimpleNamespace(emit=lambda *a, **k: None)
    outcome = mod.execute_one(plane.store.path, plane.store.get("T1"), {"id": "A05", "slug": "a05-backend"}, args, ctx,
                              repo)
    assert outcome[2] == state
    assert plane.store.get("join")["notes_json"]["merge_branches"] == [merged]


def test_a_failing_data_plane_hook_does_not_lose_the_outcome_and_still_settles_the_lease(tmp_path, monkeypatch):
    mod = _runner_module()
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *PLANNED)
    monkeypatch.setattr(mod, "_execute_one", lambda *a: ("work", "A05", "IN_REVIEW"))

    def broken(*_a):
        raise RuntimeError("hook")

    settled: list[str] = []
    args = SimpleNamespace(_dataplane=SimpleNamespace(attempt_ended=broken))
    outcome = mod.execute_one(plane.store.path, plane.store.get("work"), {"id": "A05"}, args, None, tmp_path,
                              SimpleNamespace(settle=settled.append))
    assert outcome == ("work", "A05", "IN_REVIEW")
    assert settled == ["work"]


# -- quarantine, pools

def _thrice_failed(plane):
    add_task(plane.store, "work", *PLANNED)
    attempt = ("CLAIMED", "IN_PROGRESS", "FAILED")
    each(lambda state: plane.store.transition("work", state, reason="E-DEP: timeout"),
         (*attempt, "RETRY", *attempt, "RETRY", *attempt))


def test_without_quarantine_enabled_repeated_failures_escalate_as_before(tmp_path, monkeypatch):
    monkeypatch.delenv(config.TRIGGERS_ENV, raising=False)
    mod = _runner_module()
    plane = open_plane(tmp_path)
    _thrice_failed(plane)
    assert mod.dispatchable(plane.store, "run-1", lambda *a, **k: None) == []
    assert plane.store.get("work")["state"] == "ESCALATED"


def test_a_quarantine_asks_for_a_human_and_a_release_retries_the_task(tmp_path, monkeypatch):
    monkeypatch.setenv(config.TRIGGERS_ENV, "quarantine")
    mod = _runner_module()
    plane = open_plane(tmp_path)
    _thrice_failed(plane)
    assert mod.dispatchable(plane.store, "run-1", lambda *a, **k: None) == []
    [asked] = runlog.read_events(event_type="escalation.request", state_dir=plane.store.path.parent)
    assert (asked["task_id"], asked["correlation_id"]) == ("work", "run-1")
    quarantine.diagnose(plane, "work", "flaky dependency", actor=HUMAN)
    quarantine.release(plane, "work", actor=HUMAN)
    [ready] = mod.dispatchable(plane.store, "run-1", lambda *a, **k: None)
    assert (ready["task_id"], ready["state"]) == ("work", "RETRY")


@pytest.mark.parametrize(("outcome", "restarts"), [("BLOCKED", 0), ("CHANGES_REQUESTED", 0), ("FAILED", 1)])
def test_only_a_failed_attempt_spends_the_pools_restart_budget(tmp_path, monkeypatch, outcome, restarts):
    monkeypatch.setattr(substrate_tee, "lookup_graph_id", lambda *a, **k: None)
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *PLANNED)
    plane.store.create_workpool("pool", "run-1", capacity=1, waves=[["work"]])
    supervision.supervise(plane, "pool", actor=A01)
    run = runner.RunnerPlane(config.Settings(frozenset(), frozenset({"pools"}), "h1"), repo=tmp_path,
                             store_path=plane.store.path, correlation_id="run-1", task_timeout_s=60, runtime="omp", env={})
    run.dispatched(plane.store.get("work"), "A05")
    run.finished("work", "A05", outcome, "why")
    assert len(plane.require("CF-SWARM-04", "pool").data["restarts"]) == restarts


def test_planned_work_without_bids_is_offered_to_an_idle_lane(tmp_path):
    plane = open_plane(tmp_path)
    each(lambda n: add_task(plane.store, f"t{n}", *PLANNED, agent_id="A05"), range(3))
    lanes.report_lane(plane, "run-1", actor=Actor("A05"), capabilities=["code.patch"])
    lanes.report_lane(plane, "run-1", actor=Actor("A06"), capabilities=["code.patch"])
    [made] = lanes.offer(plane, "run-1")
    lanes.accept(plane, made.key, actor=Actor("A06"))
    assert lanes.commit(plane, made.key, actor=Actor("A06")).state == "migrated"


# -- secrets and identity

def test_the_merge_gate_runs_without_keys_or_tokens(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    secrets_ = ("SWARM_REALM_KEY_BOX", "SWARM_SIGNING_KEY", "SWARM_HITL_LEDGER_KEY", "SUBSTRATE_TOKEN", "GH_TOKEN",
                config.OPERATOR_KEY_ENV)
    each(lambda name: monkeypatch.setenv(name, KEY), secrets_)
    gate = merge_queue.command_gate(repo, [sys.executable, "-c",
                                           f"import os, sys; sys.exit(any(n in os.environ for n in {secrets_!r}))"])
    assert gate("HEAD")


def test_an_agent_session_slug_acts_under_its_agent_id(monkeypatch):
    monkeypatch.setenv("SWARM_AGENT", "a01-orchestrator")
    assert cli.current_actor() == Actor("A01")


def test_a_terminal_is_a_human_only_with_a_key_this_account_cannot_vouch_for(tmp_path, monkeypatch):
    each(lambda name: monkeypatch.delenv(name, raising=False), cli._AGENT_MARKERS)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    digest = tmp_path / "operator.sha256"
    digest.write_text(__import__("hashlib").sha256(KEY.encode()).hexdigest())
    digest.chmod(0o644)
    monkeypatch.setenv("SWARM_OPERATOR_DIGEST_FILE", str(digest))
    monkeypatch.setenv(config.OPERATOR_KEY_ENV, KEY)
    assert not cli.current_actor().human  # the caller owns the file, so could have written it
    monkeypatch.setattr(cli.os, "getuid", lambda: digest.stat().st_uid + 1)
    assert cli.current_actor().human


def test_a_reused_snapshot_sequence_with_different_state_is_refused(tmp_path):
    plane = open_plane(tmp_path)
    snap = snapshots.SwarmActorSnapshot("coord", 1, snapshots.CHART_VERSION, ("c1",), ())
    snapshots.save_snapshot(plane, snap, actor=A01)
    snapshots.save_snapshot(plane, snap, actor=A01)  # identical re-save is a no-op
    with pytest.raises(SwarmError, match="different state"):
        snapshots.save_snapshot(plane, snapshots.SwarmActorSnapshot("coord", 1, snapshots.CHART_VERSION, ("c2",), ()),
                                actor=A01)


def test_only_the_coordinator_writes_an_actors_mailbox(tmp_path):
    plane = open_plane(tmp_path)
    snapshots.save_snapshot(plane, snapshots.SwarmActorSnapshot("coord", 0, snapshots.CHART_VERSION, ("c1",), ()),
                            actor=A01)
    with pytest.raises(SwarmError, match="owning coordinator"):
        snapshots.post(plane, "coord", {"type": "child_joined", "child": "c1"}, actor=Actor("A05"))


# -- realm

def _receiver(tmp_path, **task):
    clock = FakeClock()
    plane = open_plane(tmp_path, clock)
    add_task(plane.store, "work", *CLAIMED, **task)
    at = int(clock.wall())
    realm.announce(plane, "box", at=at, signature=realm.sign(KEY, "announce", "box", 0, str(at)), key_for={"box": KEY}.get)
    return plane, clock, at


def test_an_old_announcement_does_not_keep_a_dead_receiver_alive(tmp_path):
    plane, clock, at = _receiver(tmp_path)
    clock.advance(realm.RECEIVER_TTL_S + 5)
    with pytest.raises(SwarmError, match="stale"):
        realm.announce(plane, "box", at=at, signature=realm.sign(KEY, "announce", "box", 0, str(at)),
                       key_for={"box": KEY}.get)


def test_an_offered_task_is_not_also_run_here_and_an_expired_offer_frees_it(tmp_path):
    plane, clock, _ = _receiver(tmp_path)
    offered = realm.offer(plane, "work", realm="box", workspace="ws")
    assert plane.store.get("work")["notes_json"]["running_token"] == offered.dispatch_id
    clock.advance(120)
    realm.sweep(plane)
    assert plane.store.get("work")["notes_json"]["running"] is None


@pytest.mark.parametrize(("notes", "refusal"), [
    ({"running": 1.0}, "already being worked"), ({"gate": "quality", "gate_for": []}, "gate and workbook"),
    ({"workbook_ref": {"digest": "d"}}, "gate and workbook")], ids=["running", "gate", "workbook"])
def test_work_a_receiver_must_not_take_is_not_offered(tmp_path, notes, refusal):
    plane, _clock, _ = _receiver(tmp_path, notes=notes)
    with pytest.raises(SwarmError, match=refusal):
        realm.offer(plane, "work", realm="box", workspace="ws")


def test_a_returned_code_patch_without_test_evidence_goes_back_for_rework(tmp_path):
    plane, _clock, _ = _receiver(tmp_path)
    keys = {"box": KEY}.get
    one = realm.offer(plane, "work", realm="box", workspace="ws").dispatch_id
    realm.accept(plane, one, epoch=1, signature=realm.sign(KEY, "accept", one, 1), key_for=keys)
    realm.bind(plane, one, epoch=1, sandbox_id="s", signature=realm.sign(KEY, "bind", one, 1, "s"), key_for=keys)
    result = realm.SwarmRealmReturn("ws", "done", ("artifact://r",))
    realm.deliver(plane, one, result, epoch=1, signature=realm.sign(KEY, "return", one, 1, result.body()), key_for=keys)
    assert plane.store.get("work")["state"] == "CHANGES_REQUESTED"


# -- merge queue, replay, native engine

def test_a_branch_is_merged_only_for_its_approved_task(tmp_path):
    repo = _repo(tmp_path / "repo")
    _git(repo, "branch", "a")
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *RUNNING, notes={"branch": "a"})
    with pytest.raises(SwarmError, match="not approved"):
        merge_queue.enqueue(plane, repo, "a", actor=A01, task_id="work")
    with pytest.raises(SwarmError, match="orchestrator"):
        cli.OPERATIONS["merge.enqueue"](plane, Actor("A05"), {"repo": str(repo), "branch": "a", "task_id": "work"})


def test_a_red_base_ejects_nothing(tmp_path):
    repo = _repo(tmp_path / "repo")
    _git(repo, "branch", "a")
    plane = open_plane(tmp_path)
    add_done(plane.store, "work", branch="a")
    merge_queue.enqueue(plane, repo, "a", actor=A01, task_id="work")
    with pytest.raises(SwarmError, match="fails the gate"):
        merge_queue.run_batch(plane, repo, "main", lambda sha: False, actor=A01)
    assert plane.require("CF-SWARM-19", "a").state == "gating"


def test_a_fork_keeps_what_was_planned_and_drops_what_an_attempt_wrote(tmp_path):
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *RUNNING, notes={"isolate": "worktree", "branch": "swarm/p/a", "running": 1.0,
                                                   "claims": ["swarm/api.py"]})
    add_task(plane.store, "gate", *PLANNED, notes={"gate": "quality", "gate_for": ["work"]})
    add_task(plane.store, "join", *PLANNED, notes={"role": "join", "merge_branches": ["swarm/p/a"]})
    runlog.emit("tool.call", {}, source="test", correlation_id="run-1", state_dir=plane.store.path.parent)
    session = replay.assemble(plane, "run-1").session_id
    replay.open_cursor(plane, session, actor=A01)
    last = len(plane.require("CF-SWARM-21", session).data["frames"]) - 1
    run_id = replay.fork(plane, session, last, actor=A01)
    forked = {t["task_id"].partition(".")[0]: t for t in plane.store.list(correlation_id=run_id)}
    notes = forked["work"]["notes_json"]
    assert notes["isolate"] == "worktree" and notes["claims"] == ["swarm/api.py"] and "running" not in notes
    assert notes["branch"] != "swarm/p/a" and forked["join"]["notes_json"]["merge_branches"] == [notes["branch"]]
    assert forked["gate"]["notes_json"]["gate_for"] == [forked["work"]["task_id"]]


@pytest.mark.parametrize("configured", ["environment", "budget"])
def test_the_native_engine_refuses_a_run_the_data_plane_governs(tmp_path, monkeypatch, configured):
    mod = _runner_module()
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    monkeypatch.setenv("GSD_ENGINE", "rust")
    monkeypatch.delenv("SWARM_PURE_PYTHON", raising=False)
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *PLANNED)
    if configured == "budget":
        plane.create("CF-SWARM-14", "run-1", {})
    else:
        monkeypatch.setenv(config.TRIGGERS_ENV, "bids")
    ctx = SimpleNamespace(emit=lambda *a, **k: None, correlation_id="run-1", root=None)
    with pytest.raises(SwarmError, match="data plane"):
        mod.run(SimpleNamespace(repo=str(tmp_path), swarm_timeout=0), ctx)
    assert plane.store.get("work")["state"] == S.PLANNED.value


# -- round-1 review regressions

def test_a_declined_lane_offer_can_be_offered_again_at_the_same_epoch(tmp_path):
    clock = FakeClock()
    plane = open_plane(tmp_path, clock)
    each(lambda n: add_task(plane.store, f"t{n}", *PLANNED, agent_id="A05"), range(3))
    lanes.report_lane(plane, "run-1", actor=Actor("A05"), capabilities=["code.patch"])
    lanes.report_lane(plane, "run-1", actor=Actor("A06"), capabilities=["code.patch"])
    [made] = lanes.offer(plane, "run-1", ttl_s=10)
    clock.advance(11)
    lanes.sweep(plane)
    assert plane.require("CF-SWARM-07", made.key).state == "declined"
    [again] = lanes.offer(plane, "run-1", ttl_s=10)
    assert (again.key, again.state, again.target) == (made.key, "offered", "A06")
    lanes.accept(plane, again.key, actor=Actor("A06"))
    assert lanes.commit(plane, again.key, actor=Actor("A06")).state == "migrated"


@pytest.mark.parametrize(("code", "expected"), [
    ("dataplane.invalid-input", "region:refused"), ("dataplane.wrong-state", "region:refused"),
    ("dataplane.unavailable", None)], ids=["invalid-input", "wrong-state", "down"])
def test_a_refused_region_lease_defers_but_an_unreachable_store_does_not(tmp_path, code, expected):
    remote = _remote(tmp_path, lambda tool, args: substrate_client.Outcome(
        "ok", {"ok": False, "code": code, "error": "no"}))
    regions = fleet.Regions(remote, "h1", "o/r")
    task = {"task_id": "t", "notes_json": {"claims": ["swarm/api/*.py"]}}
    assert regions.admit(task, "A05@h1:g", "A05") == expected


def test_a_winning_hedge_acks_the_primary_cancel_and_the_task_can_be_hedged_again(tmp_path, monkeypatch):
    from swarm.dataplane import hedge as hedge_mod

    _repo(tmp_path)
    plane = open_plane(tmp_path)
    add_task(plane.store, "work", *RUNNING, priority="P0", notes={"isolate": "worktree", "branch": "swarm/p/work"})
    plane.store.conn.execute("UPDATE transitions SET ts=ts-10000")
    plane.store.conn.commit()
    monkeypatch.setattr(substrate_tee, "lookup_graph_id", lambda *a, **k: None)
    run = runner.RunnerPlane(config.Settings(frozenset(), frozenset({"hedge"}), "h1"), repo=tmp_path,
                             store_path=plane.store.path, correlation_id="run-1", task_timeout_s=60, runtime="omp",
                             env={}, run_session=lambda task, agent, tree, watch: ("out", {}, {"state": "IN_REVIEW"}),
                             new_watch=Watched)
    run.dispatched(plane.store.get("work"), "A05")
    run.watching("work", Watched())
    run.flights["work"].started -= 10000
    run.tick()
    run.flights["work"].hedge[3].join(30)
    assert run.take_hedge("work") is not None
    record = plane.require("CF-SWARM-16", "work")
    assert record.state == "cancelled" and hedge_mod.cancels(plane, "work") == []
    tree = tmp_path / "hedge-tree-2"
    (tree / ".git").mkdir(parents=True)
    restarted = hedge_mod.start(plane, "work", actor=A01, agent_id="A06", worktree=tree)
    assert restarted is not None and restarted.state == "racing" and restarted.attempts[-1] == "hedge-2"


def test_the_merge_gate_cannot_read_a_credential_file_in_the_controllers_home(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    home = tmp_path / "home"
    home.mkdir()
    secret = home / "secret.txt"
    secret.write_text(KEY)
    monkeypatch.setenv("HOME", str(home))
    gate = merge_queue.command_gate(repo, [sys.executable, "-c",
                                           f"import pathlib, sys; sys.exit(0 if pathlib.Path({str(secret)!r}).exists() else 1)"])
    assert gate("HEAD") is False
