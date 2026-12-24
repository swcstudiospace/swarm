"""Unit tests for the Swarm continuum adapter mapping tables.

Pure-python: no plane, no bridge. Covers the shared contract's
state_map for every Swarm stage/verdict/hold value, the phase and task
event planners, node identity sanitising, and loud refusal of unknown
values.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from swarm import continuum_adapter as adapter
from swarm import continuum_reconcile as reconcile
from swarm.gates import make_verdict
from swarm.phase_state_store import PhaseStateStore
from swarm.scheduler_ports import (
    HOLD_TRANSITIONS,
    LEGAL_TRANSITIONS,
    STAGE_TRANSITIONS,
    VERDICT_TRANSITIONS,
    HoldKind,
    PhaseVerdict,
    WorkflowStage,
)
from swarm.taskstore import TaskStore

REPO = Path(adapter.__file__).resolve().parent.parent
CONTRACT = json.loads(
    (Path(adapter.__file__).parent / "gspl_continuum_contract.json")
    .read_text(encoding="utf-8"))


def row(stage, **kw):
    base = {"phase_id": "9.1", "stage": stage, "correlation_id": "corr-1",
            "holds": [], "awaiting": None, "debt": [], "evidence": {}}
    base.update(kw)
    return base


# --- contract coverage ----------------------------------------------------

def test_contract_state_map_matches_adapter_for_swarm_values():
    swarm_values = (
        {stage.value for stage in WorkflowStage}
        | {verdict.value for verdict in PhaseVerdict}
        | {kind.value for kind in HoldKind}
        | {to for _, to in LEGAL_TRANSITIONS}
        | {frm for frm, _ in LEGAL_TRANSITIONS}
    )
    # 'unverified' is a verdict, never a stage: VERDICT_TO_PHASE_STATE
    # parks it at stage 'verification', and the contract state_map has
    # no entry for it. It is the one verdict value with no stage map.
    swarm_values.discard("unverified")
    assert "unverified" not in CONTRACT["state_map"]
    for value in swarm_values:
        assert value in adapter.STATE_MAP, f"{value} unmapped"
        if value in CONTRACT["state_map"]:
            assert adapter.STATE_MAP[value] == CONTRACT["state_map"][value], \
                f"{value}: adapter {adapter.STATE_MAP[value]} != " \
                f"contract {CONTRACT['state_map'][value]}"


def test_every_legal_transition_endpoint_is_mapped():
    for table in (STAGE_TRANSITIONS, VERDICT_TRANSITIONS, HOLD_TRANSITIONS):
        for frm, to in table:
            assert adapter.kernel_state_for(frm)
            assert adapter.kernel_state_for(to)


def test_unknown_phase_value_refused_loudly():
    with pytest.raises(ValueError):
        adapter.kernel_state_for("bogus_stage")
    with pytest.raises(ValueError):
        adapter.next_phase_event("active", row("bogus"), row("executing"))
    with pytest.raises(ValueError):
        adapter.next_phase_event("active", row("executing"), row("bogus"))


def test_unknown_task_state_refused_loudly():
    with pytest.raises(ValueError):
        adapter.task_kernel_state_for("BOGUS")
    with pytest.raises(ValueError):
        adapter.next_task_event("active", {"state": "BOGUS"},
                                {"state": "DONE"})


# --- node identity -----------------------------------------------------------

def test_phase_node_identity_and_sanitising():
    assert adapter.phase_node_id("corr.1 x", "14.4") == \
        "swarm-phases-corr~2e1~20x/phase-14~2e4"
    assert adapter.task_node_id("corr 2", "T.7") == \
        "swarm-tasks-corr~202/task-T~2e7"
    # Distinct identifiers stay distinct, and none can move the graph/node boundary.
    assert len({adapter.sanitise(s) for s in ("a.b", "a-b", "a b", "a~2eb", "a/b")}) == 5
    assert "/" not in adapter.sanitise("a/b") and "." not in adapter.sanitise("a.b")


# --- phase planner -------------------------------------------------------------

def test_fresh_phase_discussing_activates():
    step = adapter.next_phase_event("proposed", row("undiscussed"),
                                    row("discussing"))
    assert step["event"]["type"] == "ACTIVATE"


def test_intra_active_is_documented_noop():
    step = adapter.next_phase_event("active", row("executing"),
                                    row("verification"))
    assert step["done"] and "intra-active" in step["why"]


def test_human_needed_gates_with_awaiting_question():
    step = adapter.next_phase_event(
        "active", row("discussing"),
        row("human_needed", awaiting={"kind": "user_ruling",
                                      "detail": "pick one"}))
    assert step["event"] == {"type": "GATE", "question": "user_ruling: pick one"}


def test_human_needed_exit_is_gate_approve():
    step = adapter.next_phase_event("gated", row("human_needed"),
                                    row("verification"))
    # The note states what happened locally; it does not assert that a human approved anything.
    assert step["event"] == {"type": "GATE_APPROVE", "note": "local transition human_needed -> verification"}


def test_passed_lands_only_from_active():
    assert adapter.next_phase_event("active", row("verification"),
                                    row("passed"))["land"] is True
    step = adapter.next_phase_event("proposed", row("undiscussed"),
                                    row("passed"))
    assert step["event"]["type"] == "ACTIVATE"  # activation comes first


def test_blocked_hold_entry_blocks_from_current_state():
    for k in ("active", "gated"):
        step = adapter.next_phase_event(k, row("executing"),
                                        row("blocked_hold"))
        assert step["event"]["type"] == "BLOCK"


def test_hold_exit_resumes():
    step = adapter.next_phase_event("held", row("blocked_hold"),
                                    row("verification"))
    assert step["event"]["type"] == "RESUME"


def test_gaps_found_hold_reasons():
    step = adapter.next_phase_event("active", row("verification"),
                                    row("gaps_found"))
    assert step["event"] == {"type": "HOLD", "reason": "rework: gaps_found"}
    step = adapter.next_phase_event("active", row("executing"),
                                    row("gaps_found"))
    assert step["event"] == {"type": "HOLD", "reason": "verdict: gaps_found"}
    step = adapter.next_phase_event("active", row("executing"),
                                    row("failed"))
    assert step["event"] == {"type": "HOLD", "reason": "verdict: failed"}


def test_gaps_or_failed_from_human_needed_is_gate_reject():
    for target in ("gaps_found", "failed"):
        step = adapter.next_phase_event("gated", row("human_needed"),
                                        row(target))
        assert step["event"]["type"] == "GATE_REJECT"


def test_rework_reentry_is_repropose_then_activate():
    step = adapter.next_phase_event("held", row("gaps_found"),
                                    row("verification"))
    assert step["event"]["type"] == "REPROPOSE"
    step = adapter.next_phase_event("proposed", row("gaps_found"),
                                    row("verification"))
    assert step["event"]["type"] == "ACTIVATE"
    step = adapter.next_phase_event("held", row("failed"), row("executing"))
    assert step["event"]["type"] == "REPROPOSE"


def test_holds_list_changes():
    frm = row("executing")
    to = row("executing", holds=[{"kind": "blocked_hold"}])
    assert adapter.holds_change_events("active", frm, to) == \
        [{"type": "BLOCK", "reason": "hold added: blocked_hold"}]
    to = row("executing", holds=[{"kind": "paused_user_choice"}])
    assert adapter.holds_change_events("active", frm, to) == \
        [{"type": "HOLD", "reason": "hold added: paused_user_choice"}]
    frm = row("executing", holds=[{"kind": "held"}])
    assert adapter.holds_change_events("held", frm, row("executing")) == \
        [{"type": "RESUME"}]
    assert adapter.holds_change_events("active", frm, row("executing")) == []


# --- task planner --------------------------------------------------------------

def trow(state, **kw):
    base = {"task_id": "T1", "state": state, "correlation_id": "corr-1",
            "notes_json": {}}
    base.update(kw)
    return base


def test_task_activation_and_review_noop():
    step = adapter.next_task_event("proposed", trow("PLANNED"),
                                   trow("CLAIMED"))
    assert step["event"]["type"] == "ACTIVATE"
    step = adapter.next_task_event("active", trow("IN_PROGRESS"),
                                   trow("IN_REVIEW"))
    assert step["done"] and "IN_REVIEW" in step["why"]


def test_task_rework_cycle():
    step = adapter.next_task_event("active", trow("IN_REVIEW"),
                                   trow("CHANGES_REQUESTED"))
    assert step["event"] == {"type": "HOLD", "reason": "rework"}
    step = adapter.next_task_event("held", trow("CHANGES_REQUESTED"),
                                   trow("IN_PROGRESS"))
    assert step["event"]["type"] == "REPROPOSE"
    step = adapter.next_task_event("proposed", trow("CHANGES_REQUESTED"),
                                   trow("IN_PROGRESS"))
    assert step["event"]["type"] == "ACTIVATE"


def test_task_gate_block_and_hold_reasons():
    step = adapter.next_task_event("active", trow("IN_PROGRESS"),
                                   trow("ESCALATED"), reason="needs a human")
    assert step["event"] == {"type": "GATE", "question": "needs a human"}
    step = adapter.next_task_event("active", trow("IN_PROGRESS"),
                                   trow("BLOCKED"))
    assert step["event"]["type"] == "BLOCK"
    for target in ("FAILED", "RETRY", "CANCELLED"):
        step = adapter.next_task_event("active", trow("IN_PROGRESS"),
                                       trow(target))
        assert step["event"] == {"type": "HOLD", "reason": target}


def test_task_landings_need_active():
    assert adapter.next_task_event("active", trow("IN_REVIEW"),
                                   trow("APPROVED"))["land"] is True
    assert adapter.next_task_event("active", trow("APPROVED"),
                                   trow("DONE"))["land"] is True
    step = adapter.next_task_event("landed", trow("APPROVED"), trow("DONE"))
    assert step["done"]  # DONE after APPROVED: already landed, no-op


# --- opt-in ----------------------------------------------------------------------

@pytest.mark.parametrize("value", [None, "0"])
def test_mirroring_is_off_unless_enabled(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("SWARM_CONTINUUM_MIRROR", raising=False)
    else:
        monkeypatch.setenv("SWARM_CONTINUUM_MIRROR", value)
    assert adapter.mirror_phase_transition(
        None, row("undiscussed"), row("discussing")) == \
        {"mirrored": False, "disabled": True}
    assert adapter.mirror_task_transition(
        trow("CREATED"), trow("CLAIMED")) == \
        {"mirrored": False, "disabled": True}
    assert adapter.drive_event("g/n", "t", "o", {"type": "ACTIVATE"}) == \
        {"mirrored": False, "disabled": True}


@pytest.mark.skipif(
    shutil.which("node") is None
    or subprocess.run(["node", "-e", "require.resolve('xstate')"], cwd=REPO,
                      capture_output=True).returncode != 0,
    reason="needs node with the optional xstate dependency installed")
def test_enabled_mirror_keeps_the_password_off_argv_and_quotes_literals(monkeypatch, tmp_path):
    argv_log = tmp_path / "argv.log"
    stubs = {"bendsql": f"printf '%s\\n' \"$*\" >> '{argv_log}'", "python": "echo seq=1"}
    for name, body in stubs.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    (tmp_path / "pass").write_text("pw-only-in-env")
    for key, value in {
        "SWARM_CONTINUUM_MIRROR": "1",
        "CONTINUUM_BENDSQL": str(tmp_path / "bendsql"),
        "CONTINUUM_PYTHON": str(tmp_path / "python"),
        "CONTINUUM_PASS_FILE": str(tmp_path / "pass"),
    }.items():
        monkeypatch.setenv(key, value)
    result = adapter.drive_event("g/o'brien\\", "t", "o", {"type": "ACTIVATE", "at": "2026-01-01\u0000"})
    assert result["mirrored"] is True and result["state"] == "active"
    argv = argv_log.read_text()
    assert "pw-only-in-env" not in argv
    # The quote is doubled and the trailing backslash escaped, so the literal stays closed.
    assert "'g/o''brien\\\\'" in argv


# --- store, outbox and evidence ------------------------------------------------

def _mirroring(monkeypatch, tmp_path):
    (tmp_path / "pass").write_text("pw")
    monkeypatch.setenv("SWARM_CONTINUUM_MIRROR", "1")
    monkeypatch.setenv("CONTINUUM_PASS_FILE", str(tmp_path / "pass"))


def test_mirror_runs_only_after_the_enclosing_transaction_commits(monkeypatch, tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    calls = []
    monkeypatch.setattr(adapter, "mirror_task_transition", lambda before, after, **kw: calls.append(
        (before["state"], after["state"], store.conn.in_transaction)))
    store.create(task_id="t1", correlation_id="c1", capability="code.backend")
    with pytest.raises(RuntimeError), store.transaction():
        store.transition("t1", "VALIDATED")
        raise RuntimeError("abort")
    assert calls == []
    with store.transaction():
        store.transition("t1", "VALIDATED")
        assert calls == []
    assert calls == [("CREATED", "VALIDATED", False)]


def test_unreachable_plane_outboxes_instead_of_recreating(monkeypatch, tmp_path):
    _mirroring(monkeypatch, tmp_path)
    seen = []
    monkeypatch.setattr(adapter, "_bridge", lambda args, timeout=60: seen.append(args[0]) or (1, {}, "refused"))
    result = adapter._mirror_task(trow("CREATED"), trow("CLAIMED"), outbox_dir=tmp_path)
    assert result["outboxed"] is True
    assert seen == ["state"]


def test_flush_replays_only_signed_entries_against_their_store(monkeypatch, tmp_path):
    _mirroring(monkeypatch, tmp_path)
    store = TaskStore(tmp_path / "tasks.db")
    forged = {"op": "task_transition", "before": trow("IN_REVIEW"), "after": trow("DONE"), "db": str(store.path)}
    (tmp_path / "continuum-outbox.jsonl").write_text(json.dumps(forged) + "\n")
    assert adapter._append_outbox({"op": "task_transition", "before": trow("CREATED"), "after": trow("CLAIMED"),
                                   "db": str(store.path)}, tmp_path)
    replayed = []
    monkeypatch.setattr(adapter, "_mirror_task", lambda before, after, **kw: replayed.append(
        (after["state"], kw["store"].path)) or {"mirrored": True})
    assert adapter.flush_outbox(tmp_path) == {"replayed": 1, "remaining": 0, "rejected": 1}
    assert replayed == [("CLAIMED", store.path)]
    assert "DONE" in (tmp_path / "continuum-outbox.rejected.jsonl").read_text()


def test_only_verified_verdicts_are_landing_evidence(monkeypatch, tmp_path):
    monkeypatch.setenv("SWARM_SIGNING_KEY", "unit-test-signing-key-0123456789abcdef")
    store = TaskStore(tmp_path / "tasks.db")
    store.create(task_id="t1", correlation_id="c1", capability="code.backend")
    signed = make_verdict(gate="review", task_id="t1", agent_id="A09", correlation_id="c1")
    forged = {**signed, "sig": "hmac:AAAA"}
    for env in (signed, forged):
        store.conn.execute("INSERT INTO verdicts (task_id, gate, verdict, envelope_json) VALUES (?,?,?,?)",
                           ("t1", "review", env["payload"]["verdict"], json.dumps(env)))
    rows = adapter._task_verdict_rows(store, store.get("t1"))
    assert [json.loads(r["envelope_json"])["sig"] for r in rows] == [signed["sig"]]


def test_verdicts_are_judged_as_of_the_transition(monkeypatch, tmp_path):
    monkeypatch.setenv("SWARM_SIGNING_KEY", "unit-test-signing-key-0123456789abcdef")
    store = TaskStore(tmp_path / "tasks.db")
    store.create(task_id="t1", correlation_id="c1", capability="code.backend")
    for verdict in ("pass", "fail"):
        env = make_verdict(gate="review", task_id="t1", agent_id="A09", correlation_id="c1",
                           verdict=verdict, expires_s=60)
        store.conn.execute("INSERT INTO verdicts (task_id, gate, verdict, envelope_json) VALUES (?,?,?,?)",
                           ("t1", "review", verdict, json.dumps(env)))
    issued = env["payload"]["issued_at"]

    def evidence(transition_at):
        row = {**store.get("t1"), "updated_at": transition_at}
        return [r["verdict"] for r in adapter._task_verdict_rows(store, row)]

    assert evidence(issued + 1) == ["pass"]  # current then, however late the replay
    assert evidence(issued + 3600) == []  # already lapsed at the transition: neither pass nor fail counts


def _stubs(monkeypatch, tmp_path, bendsql):
    for name, body in {"bendsql": bendsql, "python": "echo seq=1"}.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    _mirroring(monkeypatch, tmp_path)
    monkeypatch.setenv("CONTINUUM_BENDSQL", str(tmp_path / "bendsql"))
    monkeypatch.setenv("CONTINUUM_PYTHON", str(tmp_path / "python"))


@pytest.mark.skipif(
    shutil.which("node") is None
    or subprocess.run(["node", "-e", "require.resolve('xstate')"], cwd=REPO,
                      capture_output=True).returncode != 0,
    reason="needs node with the optional xstate dependency installed")
def test_a_retried_step_appends_nothing_and_keeps_the_ledger_timestamp(monkeypatch, tmp_path):
    log = tmp_path / "queries.log"
    _stubs(monkeypatch, tmp_path, f"printf '%s\\n' \"$*\" >> '{log}'\n"
           "case \"$*\" in *'ORDER BY seq DESC'*) printf '1\\tACTIVATE\\t2026-01-01T00:00:00Z\\n' ;; esac")
    result = adapter.drive_event("g/n", "t", "o", {"type": "ACTIVATE"})
    assert result["record"]["at"] == "2026-01-01T00:00:00Z"
    queries = log.read_text()
    assert "DELETE FROM continuum_transitions" not in queries
    assert "INSERT INTO continuum_transitions" not in queries
    assert "REPLACE INTO continuum_snapshots" in queries


@pytest.mark.skipif(
    shutil.which("node") is None
    or subprocess.run(["node", "-e", "require.resolve('xstate')"], cwd=REPO,
                      capture_output=True).returncode != 0,
    reason="needs node with the optional xstate dependency installed")
def test_a_ledger_db_that_is_not_a_bare_name_never_reaches_a_query(monkeypatch, tmp_path):
    log = tmp_path / "queries.log"
    _stubs(monkeypatch, tmp_path, f"echo called >> '{log}'")
    monkeypatch.setenv("CONTINUUM_LEDGER_DB", "x; DROP DATABASE y")
    assert "invalid CONTINUUM_LEDGER_DB" in adapter.drive_event("g/n", "t", "o", {"type": "ACTIVATE"})["error"]
    assert not log.exists()


def test_reconcile_reports_nodes_that_have_no_snapshot(monkeypatch, tmp_path):
    def rows(query):
        if "UNION" in query:
            return [["g/ledger-only"]]
        if query.startswith("SELECT seq"):
            return [["1", "active"]] if "ledger-only" in query else []
        return []

    async def flow(graphs):
        return {"g/flow-only": 1}

    monkeypatch.setattr(reconcile, "sql_rows", rows)
    monkeypatch.setattr(reconcile, "flow_counts", flow)
    out = tmp_path / "report.json"
    assert reconcile.main(["reconcile", str(out), "g"]) == 1
    nodes = json.loads(out.read_text())["graphs"]["g"]["nodes"]
    assert {node: entry["match"] for node, entry in nodes.items()} == {"g/flow-only": False, "g/ledger-only": False}


@pytest.mark.skipif(
    shutil.which("node") is None
    or subprocess.run(["node", "-e", "require.resolve('xstate')"], cwd=REPO,
                      capture_output=True).returncode != 0,
    reason="needs node with the optional xstate dependency installed")
def test_a_snapshot_behind_the_ledger_never_rewrites_history(monkeypatch, tmp_path):
    log = tmp_path / "queries.log"
    stubs = {"bendsql": (f"printf '%s\\n' \"$*\" >> '{log}'\n"
                         "case \"$*\" in *'ORDER BY seq DESC'*) printf '3\\tHOLD\\n' ;; esac"),
             "python": "echo seq=1"}
    for name, body in stubs.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    _mirroring(monkeypatch, tmp_path)
    monkeypatch.setenv("CONTINUUM_BENDSQL", str(tmp_path / "bendsql"))
    monkeypatch.setenv("CONTINUUM_PYTHON", str(tmp_path / "python"))
    result = adapter.drive_event("g/n", "t", "o", {"type": "ACTIVATE"})
    assert "ahead of its snapshot" in result["error"]
    assert "INSERT INTO continuum_transitions" not in log.read_text()


def test_planner_drives_a_held_or_gated_node_back_to_active():
    assert adapter.next_task_event("held", trow("CHANGES_REQUESTED"), trow("IN_REVIEW"))["event"]["type"] == "RESUME"
    assert adapter.next_task_event("gated", trow("ESCALATED"), trow("IN_PROGRESS"))["event"]["type"] == "GATE_APPROVE"
    assert adapter.next_task_event("gated", trow("CHANGES_REQUESTED"), trow("IN_PROGRESS"))["event"]["type"] == "GATE_APPROVE"


def test_flush_keeps_a_nodes_order_and_what_is_queued_meanwhile(monkeypatch, tmp_path):
    _mirroring(monkeypatch, tmp_path)
    for task, state in (("T1", "CLAIMED"), ("T1", "IN_REVIEW"), ("T2", "CLAIMED")):
        assert adapter._append_outbox({"op": "task_transition", "before": trow("CREATED", task_id=task),
                                       "after": trow(state, task_id=task)}, tmp_path)
    tried = []

    def replay(entry, outbox_dir):
        tried.append((entry["after"]["task_id"], entry["after"]["state"]))
        if len(tried) == 1:
            adapter._append_outbox({"op": "task_transition", "before": trow("CREATED", task_id="T3"),
                                    "after": trow("CLAIMED", task_id="T3")}, tmp_path)
            return {"mirrored": False, "error": "plane down"}
        return {"mirrored": True}

    monkeypatch.setattr(adapter, "_replay", replay)
    assert adapter.flush_outbox(tmp_path) == {"replayed": 1, "remaining": 2, "rejected": 0}
    assert tried == [("T1", "CLAIMED"), ("T2", "CLAIMED")]
    queued = [json.loads(line)["after"] for line in (tmp_path / "continuum-outbox.jsonl").read_text().splitlines()]
    assert [(row["task_id"], row["state"]) for row in queued] == [("T1", "CLAIMED"), ("T1", "IN_REVIEW"), ("T3", "CLAIMED")]


def test_phase_writes_of_both_kinds_are_mirrored_once(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(adapter, "mirror_phase_transition", lambda store, before, after, **kw: seen.append(
        (before["stage"], after["stage"], kw.get("evidence_digest"))))
    store = PhaseStateStore(tmp_path / "phase.db")
    store.transition_phase("9.1", "discussing", correlation_id="c1")
    for stage in ("discussed", "planning", "planned", "executing", "verification"):
        store.transition_phase("9.1", stage, correlation_id="c1")
    digest = "a" * 64
    store.apply_verdict("9.1", "passed", correlation_id="c1", evidence_digest=digest)
    store.apply_verdict("9.1", "passed", correlation_id="c1", evidence_digest=digest)  # redelivery
    assert seen[0][:2] == ("undiscussed", "discussing")
    assert seen[-1] == ("verification", "passed", digest)
    assert [s[1] for s in seen].count("passed") == 1
