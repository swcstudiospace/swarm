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
from swarm.scheduler_ports import (
    HOLD_TRANSITIONS,
    LEGAL_TRANSITIONS,
    STAGE_TRANSITIONS,
    VERDICT_TRANSITIONS,
    HoldKind,
    PhaseVerdict,
    WorkflowStage,
)

REPO = Path(adapter.__file__).resolve().parent.parent
CONTRACT = json.loads(
    (Path(adapter.__file__).parent / "gspl_continuum_contract.json")
    .read_text(encoding="utf-8"))


@pytest.fixture
def operator_token_files(tmp_path, monkeypatch):
    # F-8 hermetic: copy the bridge into tmp_path with OPERATOR_HOME
    # pinned to a tmp secrets dir (fixture token files there), stub
    # bendsql/python3 via PATH in the tests. Never reads/writes the
    # real operator home, never skips for missing operator files.
    import shutil as _sh
    src_dir = Path(adapter.__file__).resolve().parent
    secrets = tmp_path / "home" / ".continuum"
    secrets.mkdir(parents=True)
    for name, value in {"bridge.token": "tok",
                        "owner-swarm-phase-store.token": "ownertok",
                        "owner-swarm-taskstore.token": "ownertok",
                        "databend-omega.pass": "pw-only-in-env"}.items():
        (secrets / name).write_text(value + "\n")
    bdir = tmp_path / "hermetic-bridge"
    (bdir / "continuum").mkdir(parents=True)
    bridge_src = (src_dir / "continuum_bridge.mjs").read_text()
    old = "const OPERATOR_HOME = (() => { try { return userInfo().homedir || ''; } catch { return ''; } })();"
    assert old in bridge_src
    # F-1 (Round 8): hermetic bridge pins bendsql/python3 to the tmp
    # stubs by absolute path (trusted-PATH resolution replaced here).
    bridge_src = bridge_src.replace(
        "const BENDSQL = resolveTrustedExecutable('bendsql');",
        f"const BENDSQL = {str(tmp_path / 'bendsql')!r};").replace(
        "const PY = resolveTrustedExecutable('python3');",
        f"const PY = {str(tmp_path / 'python3')!r};")
    (bdir / "continuum_bridge.mjs").write_text(
        bridge_src.replace(old, f"const OPERATOR_HOME = {str(tmp_path / 'home')!r};"))
    _sh.copy(src_dir / "continuum" / "phase-state.machine.mjs",
             bdir / "continuum" / "phase-state.machine.mjs")
    _sh.copy(src_dir / "continuum_publish.py", bdir / "continuum_publish.py")
    (tmp_path / "python3").write_text("#!/bin/sh\necho 'published x seq=1 stream=S'\n")
    (tmp_path / "python3").chmod(0o755)
    monkeypatch.setattr(adapter, "BRIDGE", bdir / "continuum_bridge.mjs")
    yield secrets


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
        "swarm-phases-corr-002e-1-0020-x/phase-14-002e-4"
    assert adapter.task_node_id("corr 2", "T.7") == \
        "swarm-tasks-corr-0020-2/task-T-002e-7"
    assert adapter.sanitise("a.b c\td") == "a-002e-b-0020-c-0009-d"
    # Injective: formerly-colliding ids and NATS wildcards stay distinct.
    parts = {"14.4", "14 4", "14-4", "14/4", "14*4", "14>4", "14\t4"}
    assert len({adapter.sanitise(p) for p in parts}) == len(parts)
    assert adapter.sanitise("14/4") == "14-002f-4"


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
    assert step["event"]["type"] == "GATE_APPROVE"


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
    # F-5: a freshly created (proposed) node must ACTIVATE before the
    # hold can be driven; replanning from active then yields BLOCK/HOLD.
    assert adapter.holds_change_events(
        "proposed", row("executing"),
        row("executing", holds=[{"kind": "blocked_hold"}])) == \
        [{"type": "ACTIVATE"}]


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
    shutil.which("node") is None,
    reason="needs node (vendored machine, no xstate dependency)")
def test_enabled_mirror_keeps_the_password_off_argv_and_quotes_literals(monkeypatch, tmp_path, operator_token_files):
    argv_log = tmp_path / "argv.log"
    stubs = {"bendsql": f"printf '%s\\n' \"$*\" >> '{argv_log}'", "python": "echo seq=1"}
    for name, body in stubs.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    (tmp_path / "pass").write_text("pw-only-in-env")
    # F-2: expected bridge token lives in the real operator home
    # (operator_token_files fixture); the adapter strips
    # CONTINUUM_SECRETS_DIR and resets HOME to the passwd home.
    # F-1/F-9: adapter strips CONTINUUM_BENDSQL/PYTHON/PASS_FILE; the
    # bridge pins them, so stub bendsql via PATH instead.
    import os as _os
    monkeypatch.setenv("PATH", f"{tmp_path}{_os.pathsep}" + _os.environ.get("PATH", ""))
    for key, value in {
        "SWARM_CONTINUUM_MIRROR": "1",
        "CONTINUUM_BRIDGE_CALLER_TOKEN": "tok",
        "CONTINUUM_BRIDGE_CALLER_OWNER_TOKEN": "ownertok",
    }.items():
        monkeypatch.setenv(key, value)
    result = adapter.drive_event("g/obrien", "t'x\\", "o", {"type": "ACTIVATE"})
    assert result["mirrored"] is True and result["state"] == "active"
    argv = argv_log.read_text()
    assert "pw-only-in-env" not in argv
    # The quote is doubled and the trailing backslash escaped, so the literal stays closed.
    assert "'t''x\\\\'" in argv


# --- regression: Round-1 review findings -----------------------------------

def test_holds_additions_replanned_after_first_hold(monkeypatch):
    monkeypatch.setenv("SWARM_CONTINUUM_MIRROR", "1")
    states = iter([{"exists": True, "state": "active"},
                   {"exists": True, "state": "held"}])
    monkeypatch.setattr(adapter, "node_state", lambda node: next(states))
    monkeypatch.setattr(adapter, "_bridge_create",
                        lambda *a: (_ for _ in ()).throw(AssertionError("create")))
    stepped = []
    monkeypatch.setattr(adapter, "_bridge_step",
                        lambda node, t, o, ev: stepped.append(ev) or {"mirrored": True})
    frm = row("executing")
    to = row("executing", holds=[{"kind": "blocked_hold"},
                                 {"kind": "conflict_hold"}])
    result = adapter._mirror_phase(frm, to)
    assert result["mirrored"] is True
    # Both simultaneous holds recorded in the single BLOCK event.
    assert stepped == [{"type": "BLOCK",
                        "reason": "hold added: blocked_hold, conflict_hold"}]
    assert adapter.holds_change_events(
        "active", row("executing"),
        row("executing", holds=[{"kind": "paused_user_choice"},
                                {"kind": "blocked_hold"}])) == \
        [{"type": "BLOCK",
          "reason": "hold added: blocked_hold, paused_user_choice"}]


def test_task_verdict_rows_uses_store_path_and_creates_nothing(tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace
    real_dir = tmp_path / "real"; real_dir.mkdir()
    db = real_dir / "tasks.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE verdicts (id INTEGER PRIMARY KEY, task_id TEXT, envelope_json TEXT)")
    conn.execute("INSERT INTO verdicts VALUES (1, 'T1', 'env')"); conn.commit(); conn.close()
    default_dir = tmp_path / "default"; default_dir.mkdir()
    monkeypatch.setenv("SWARM_DIR", str(default_dir))
    store = SimpleNamespace(path=db)  # no conn, non-default path
    rows = adapter._task_verdict_rows(store, "T1")
    assert [r["envelope_json"] for r in rows] == ["env"]
    assert adapter._task_verdict_rows(None, "T1", tmp_path / "missing.db") == []
    assert not (default_dir / "tasks.db").exists()


def test_reconcile_zero_transition_proposed_matches():
    from swarm import continuum_reconcile as rec
    assert rec.states_match("proposed", "")
    assert rec.states_match("held", "held")
    assert not rec.states_match("active", "")
    assert not rec.states_match("", "")  # missing snapshot never matches (F-10)


def test_approval_marker_requires_token_format():
    assert not adapter._valid_approval_marker("user accepted")
    assert not adapter._valid_approval_marker("yes")
    assert not adapter._valid_approval_marker("approved")
    assert not adapter._valid_approval_marker(None)
    # F-6: bare token-shaped strings never count as approval evidence,
    # however token-like; only a ledger receipt ref has the right shape
    # (resolution is checked separately, fail-closed).
    assert not adapter._valid_approval_marker("ruling-2026-001")
    assert not adapter._valid_approval_marker("aaaaaaaa")
    assert adapter._valid_approval_marker("ledger://receipts/rcpt-1")
    # F-3: a bare ruling token is no longer a valid ruling_ref at all;
    # only a pre-existing ledger receipt ref counts.
    assert not adapter._valid_ruling_ref("ruling-2026-001")
    assert adapter._valid_ruling_ref("ledger://receipts/rcpt-ruling-1")


def test_done_without_verified_verdicts_cannot_land():
    after = trow("DONE", notes_json={"result": {"arbitrary": "self-attested"}})
    assert adapter._task_receipt(after, None) is None


def test_drive_event_never_raises_on_bridge_oserror(monkeypatch):
    monkeypatch.setenv("SWARM_CONTINUUM_MIRROR", "1")

    def boom(*a, **k):
        raise FileNotFoundError("node missing")

    monkeypatch.setattr(adapter, "_bridge_step", boom)
    result = adapter.drive_event("g/n", "t", "o", {"type": "ACTIVATE"})
    assert result["mirrored"] is False and "error" in result


def test_replay_ignores_forged_store_path(tmp_path, monkeypatch):
    forged = tmp_path / "forged.db"
    entry = {"op": "phase_transition",
             "from_row": row("discussing"),
             "to_row": row("verification"),
             "store_path": str(forged)}
    result = adapter._replay(entry, tmp_path)
    assert result["refused"] is True  # canonical tmp_path/tasks.db absent
    assert not forged.exists()


def test_replay_uses_canonical_store_not_queued_path(
        tmp_path, monkeypatch):
    # F-6: a queued store_path naming a non-canonical DB must NOT be
    # honoured on re-read; only <outbox_dir>/tasks.db is trusted.
    import sqlite3
    monkeypatch.delenv("SWARM_CONTINUUM_MIRROR", raising=False)
    db = tmp_path / "custom-phases.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE phase_state (phase_id TEXT PRIMARY KEY, "
        "stage TEXT NOT NULL, verdict TEXT NOT NULL, "
        "holds_json TEXT NOT NULL DEFAULT '[]', awaiting_json TEXT, "
        "debt_json TEXT NOT NULL DEFAULT '[]', "
        "evidence_json TEXT NOT NULL DEFAULT '{}', "
        "updated_at TEXT NOT NULL, correlation_id TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO phase_state VALUES ('9.1', 'verification', '', "
        "'[]', NULL, '[]', '{}', 'now', 'corr-1')")
    conn.commit(); conn.close()
    entry = {"op": "phase_transition", "from_row": row("discussing"),
             "to_row": row("verification"), "store_path": str(db)}
    result = adapter._replay(entry, tmp_path / "elsewhere")
    # Canonical store under the forged outbox dir is absent: re-read
    # fails closed and the queued custom path is never consulted.
    assert result["refused"] is True


def test_resume_actions_record_note():
    machine = (Path(adapter.__file__).parent / "continuum" / "phase-state.machine.mjs").read_text()
    assert machine.count("approvalRef: ev.approvalRef") >= 3


def test_persist_snapshot_is_one_transaction():
    bridge = (Path(adapter.__file__).parent / "continuum_bridge.mjs").read_text()
    assert "BEGIN TRANSACTION; DELETE FROM continuum_snapshots" in bridge
    assert bridge.count("DELETE FROM continuum_snapshots") == 1
    # seedReceipt is insert-only: no DELETE/replace of an existing receipt.
    assert "DELETE FROM continuum_receipts" not in bridge
    assert "RECEIPT_TOOLS.has(tool)" in bridge
    # Node id: allowlist segments, state/board validated, LIKE escaped.
    assert "SEGMENT_RE.test" in bridge
    assert "validateNodeId(nodeId)" in bridge
    assert "likeEscape(prefix)" in bridge
    assert "assertOwner(actor, owner)" in bridge
    assert "assertCallerToken()" in bridge
    # F-7: write modes fail closed when no token is configured.
    assert "CONTINUUM_BRIDGE_TOKEN not configured (fail closed)" in bridge
    # F-6: read-only receipt resolution mode for approval markers.
    assert "mode === 'receipt'" in bridge
    assert bridge.count("assertCallerToken();") >= 5
    assert "ev.at = now();" in bridge
    assert "gatedBypassBlocked(nodeId, ev)" in bridge
    assert "reconcileActor(existing, nodeId)" in bridge
    assert "consumedEvidence.every" in bridge
    assert "if (!row.ts || !gateRow.at) return null;" in bridge
    machine = (Path(adapter.__file__).parent / "continuum" / "phase-state.machine.mjs").read_text()
    assert "approvalRef: ev.approvalRef" in machine


def test_schema_declares_uniqueness_keys():
    schema = (Path(adapter.__file__).parent
              / "continuum_schema.sql").read_text()
    assert "graph_id        VARCHAR NOT NULL PRIMARY KEY" in schema
    assert "PRIMARY KEY (node_id, seq)" in schema
    assert "node_id       VARCHAR NOT NULL PRIMARY KEY" in schema
    assert "receipt_id     VARCHAR NOT NULL PRIMARY KEY" in schema


def test_reconcile_discovers_nodes_from_all_views():
    rec = (Path(adapter.__file__).parent
           / "continuum_reconcile.py").read_text()
    assert "SELECT DISTINCT node_id FROM continuum_transitions" in rec
    assert "for n in flow if n.startswith" in rec


def test_digest_and_debt_evidence_checks():
    assert adapter._valid_digest("a" * 64)
    assert not adapter._valid_digest("not-a-digest")
    assert not adapter._valid_digest(None)
    assert adapter._debt_accepted(
        {"debt": [{"accepted_by": "user"}]})
    assert not adapter._debt_accepted({"debt": []})
    assert not adapter._debt_accepted(
        {"debt": [{"accepted_by": "agent"}]})
    # Unverifiable envelopes are not LAND evidence.
    assert adapter._envelope_digests(
        [{"task_id": "T1", "envelope_json": "not-json"},
         {"task_id": "T1", "envelope_json": "{}"},
         {"task_id": "T1", "envelope_json": None}]) == []


def test_mirror_phase_transition_never_raises_without_store_path(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.delenv("SWARM_CONTINUUM_MIRROR", raising=False)
    result = adapter.mirror_phase_transition(
        SimpleNamespace(), row("undiscussed"), row("discussing"))
    assert result == {"mirrored": False, "disabled": True}


def test_flush_outbox_survives_malformed_and_preserves_appended(
        tmp_path, monkeypatch):
    path = tmp_path / "continuum-outbox.jsonl"
    good = {"op": "phase_transition", "from_row": {}, "to_row": {}}
    path.write_text("{bad json\n" + json.dumps(good) + "\n",
                    encoding="utf-8")

    def fake_replay(entry, outbox_dir=None):
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"op": "late"}) + "\n")
        return {"mirrored": True}

    monkeypatch.setattr(adapter, "_replay", fake_replay)
    result = adapter.flush_outbox(tmp_path)
    assert result["replayed"] == 1
    lines = path.read_text(encoding="utf-8").splitlines()
    assert "{bad json" in lines  # malformed kept, did not abort flush
    assert any(json.loads(l).get("op") == "late" for l in lines
               if l.startswith("{") and "bad" not in l)


def test_flush_outbox_retains_retryable_refusals(tmp_path, monkeypatch):
    path = tmp_path / "continuum-outbox.jsonl"
    entry = {"op": "phase_transition", "from_row": {}, "to_row": {}}
    path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        adapter, "_replay",
        lambda e, d=None: {"mirrored": False, "refused": True, "retryable": True,
                   "why": "LAND refused: no valid verifier_digest"})
    result = adapter.flush_outbox(tmp_path)
    assert result == {"replayed": 0, "remaining": 1}
    assert json.loads(path.read_text().strip()) == entry
    # Malformed entries are refused, not raised, by _replay itself.
    assert adapter._replay({"op": "phase_transition"})["refused"] is True
    assert adapter._replay({"op": "task_transition",
                            "before": {}})["refused"] is True


def test_gate_approve_and_resume_require_approval_evidence(
        monkeypatch):
    monkeypatch.setenv("SWARM_CONTINUUM_MIRROR", "1")
    # Stateful fake plane (F-1): a successful GATE_APPROVE moves the
    # node to active, which both the step payload and re-reads report.
    current = {"state": "gated"}
    monkeypatch.setattr(
        adapter, "node_state",
        lambda node: {"exists": True, "state": current["state"]})
    stepped = []

    def fake_step(node, t, o, ev):
        stepped.append(ev)
        current["state"] = "active"
        return {"mirrored": True, "state": "active"}

    monkeypatch.setattr(adapter, "_bridge_step", fake_step)
    monkeypatch.setattr(adapter, "seed_receipt", lambda *a, **k: {})
    # F-6: only the named ledger receipt resolves; invented refs and
    # bare tokens do not.
    monkeypatch.setattr(
        adapter, "_receipt_resolves",
        lambda ref, corr="", subj="", node="": ref == "ledger://receipts/rcpt-gate-1")
    frm = row("human_needed", awaiting={"kind": "user_ruling",
                                        "detail": "pick"})
    bare = row("verification")  # no approval/ruling evidence anywhere
    result = adapter._mirror_phase(frm, bare)
    assert result["refused"] is True and result["retryable"] is True
    assert stepped == []  # GATE_APPROVE never driven on bare exit
    invented = row("verification",
                   evidence={"gate_approval": "ruling-2026-001"})
    result = adapter._mirror_phase(frm, invented)
    assert result["refused"] is True and stepped == []
    unresolved = row(
        "verification",
        evidence={"gate_approval": "ledger://receipts/rcpt-other"})
    result = adapter._mirror_phase(frm, unresolved)
    assert result["refused"] is True and stepped == []
    approved = row("verification",
                   evidence={"gate_approval": "ledger://receipts/rcpt-gate-1"})
    result = adapter._mirror_phase(frm, approved)
    assert result["mirrored"] is True
    assert [e["type"] for e in stepped] == ["GATE_APPROVE"]


def test_bridge_token_not_consumed_and_forwarded_both_names(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setenv("CONTINUUM_BRIDGE_TOKEN", "tok-1")
    seen = []

    def fake_run(argv, **kw):
        seen.append(dict(kw.get("env") or {}))
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    monkeypatch.setattr(adapter.subprocess, "run", fake_run)
    adapter._bridge(["state", "g/n"])
    adapter._bridge(["state", "g/n"])
    # F-1: adapter presents caller token only; expected name never set.
    assert "CONTINUUM_BRIDGE_TOKEN" not in seen[0]
    assert seen[0]["CONTINUUM_BRIDGE_CALLER_TOKEN"] == "tok-1"
    assert seen[1]["CONTINUUM_BRIDGE_CALLER_TOKEN"] == "tok-1"
    import os
    assert os.environ["CONTINUUM_BRIDGE_TOKEN"] == "tok-1"


def test_receipt_resolves_binds_correlation(monkeypatch):
    def fake_bridge(args, timeout=60):
        assert args[2:] == ["corr-1", "9.1", ""]
        return 0, {"approval_resolves": True, "correlation": "corr-OTHER"}, ""
    monkeypatch.setattr(adapter, "_bridge", fake_bridge)
    assert adapter._receipt_resolves(
        "ledger://receipts/rcpt-1", "corr-1", "9.1") is False

    def fake_bridge2(args, timeout=60):
        return 0, {"approval_resolves": True, "correlation": "corr-1"}, ""
    monkeypatch.setattr(adapter, "_bridge", fake_bridge2)
    assert adapter._receipt_resolves(
        "ledger://receipts/rcpt-1", "corr-1", "9.1") is True


def test_phase_land_seeds_verifier_receipt_first(monkeypatch):
    monkeypatch.setenv("SWARM_CONTINUUM_MIRROR", "1")
    monkeypatch.setattr(adapter, "node_state",
                        lambda node: {"exists": True, "state": "active"})
    seeded, stepped = [], []

    def fake_seed(rid, tool, outcome, detail, correlation=""):
        seeded.append((rid, tool, outcome, correlation))
        return {"results": []}

    def fake_step(node, t, o, ev):
        stepped.append(ev)
        return {"mirrored": True, "state": "landed"}
    monkeypatch.setattr(adapter, "seed_receipt", fake_seed)
    monkeypatch.setattr(adapter, "_bridge_step", fake_step)
    digest = "a" * 64
    # F-3: adapter never seeds; a pre-existing verifier receipt must resolve.
    monkeypatch.setattr(adapter, "_phase_land_receipt",
                        lambda rid, corr, node="": {"resolves": True, "tool": "swarm-phase-verifier",
                                           "caller": "swarm-phase-verifier", "correlation": corr,
                                           "detail": f"digest {digest}"})
    to = row("passed", evidence={"verifier_digest": digest})
    result = adapter._mirror_phase(row("verification"), to,
                                   evidence_digest=digest)
    assert result["mirrored"] is True
    assert seeded == []
    assert stepped[0]["type"] == "LAND"


def test_envelope_digests_strict_correlation_since_and_gates(monkeypatch):
    import swarm.gates as gates
    monkeypatch.setattr(gates, "validate_verdict",
                        lambda env: env["payload"])

    def env(task, corr, verdict, gate, issued):
        return json.dumps({"correlation_id": corr, "sig": "s",
                           "payload": {"task_id": task, "verdict": verdict,
                                       "gate": gate, "issued_at": issued}})

    rows = [
        {"task_id": "T1", "ts": 10.0, "sig": "s",
         "envelope_json": env("T1", "corr-1", "pass", "review", 10.0)},
        {"task_id": "T1", "ts": 500.0, "sig": "s",
         "envelope_json": env("T1", "corr-1", "pass", "review", 500.0)},
        {"task_id": "T1", "ts": 600.0, "sig": "s",
         "envelope_json": env("T1", None, "pass", "review", 600.0)},
    ]
    # Missing correlation and pre-cut-off envelopes never count.
    assert adapter._envelope_digests(rows, "corr-1", since=100.0) == [
        adapter.hashlib.sha256(rows[1]["envelope_json"].encode()).hexdigest()]
    # Required-gate coverage is bind-to-current-transition, not any pass.
    assert adapter._envelope_digests(
        rows, "corr-1", since=100.0, required_gates=("quality",)) == []


def test_bridge_rejects_approval_seed_tools_and_uses_tool_callers():
    bridge = (Path(adapter.__file__).parent
              / "continuum_bridge.mjs").read_text()
    assert "APPROVAL_TOOLS.has(tool)" in bridge
    assert "may not be seeded via the bridge" in bridge
    assert "TOOL_CALLERS[tool]" in bridge
    assert "assertToolToken(tool)" in bridge
    assert "row.correlation !== expectedCorrelation" in bridge
    assert "'swarm-continuum-adapter'," not in bridge


# --- Round-2 review findings (F-1..F-8) ------------------------------------

def test_receipt_resolves_empty_correlation_fails_closed(monkeypatch):
    monkeypatch.setattr(adapter, "_bridge",
                        lambda *a, **k: (0, {"approval_resolves": True,
                                             "correlation": ""}, ""))
    assert adapter._receipt_resolves(
        "ledger://receipts/rcpt-1", "", "9.1") is False


def test_bridge_subject_is_delimited_and_tool_tokens_fail_closed():
    bridge = (Path(adapter.__file__).parent
              / "continuum_bridge.mjs").read_text()
    assert "containsDelimitedToken" in bridge
    assert ".includes(expectedSubject)" not in bridge
    assert "if (!expectedCorrelation || row.correlation !== expectedCorrelation)" in bridge
    assert "per-tool token for '${tool}' not configured (fail closed)" in bridge


def test_replay_candidates_validate_queued_path(tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir()
    custom = home / "custom-phases.db"; custom.write_text("x")
    outside = tmp_path / "outside.db"; outside.write_text("x")
    # F-2: replay trusts only operator-configured stores outside the
    # outbox home — never the queued store_path, never a DB beside the
    # outbox an attacker can plant. With the trusted-store env set it
    # is the sole candidate; without it, only the configured swarm
    # dir's tasks.db.
    # F-2: env trusted-store ignored; only patched _trusted_land_db counts.
    monkeypatch.setenv("SWARM_CONTINUUM_TRUSTED_STORE", str(custom))
    monkeypatch.setattr(adapter, "_trusted_land_db", lambda: outside)
    got = adapter._replay_store_candidates(
        {"store_path": str(custom)}, home)
    assert got == [outside.resolve()]
    assert custom.resolve() not in got


def test_envelope_missing_timestamps_rejected_when_since(monkeypatch):
    import swarm.gates as gates
    monkeypatch.setattr(gates, "validate_verdict", lambda env: env["payload"])

    def env(issued):
        return json.dumps({"correlation_id": "corr-1", "sig": "s",
                           "payload": {"task_id": "T1", "verdict": "pass",
                                       "gate": "review", "issued_at": issued}})
    rows = [{"task_id": "T1", "ts": None, "sig": "s",
             "envelope_json": env(None)},
            {"task_id": "T1", "ts": 600.0, "sig": "s",
             "envelope_json": env(600.0)}]
    assert adapter._envelope_digests(rows, "corr-1", since=100.0) == [
        adapter.hashlib.sha256(rows[1]["envelope_json"].encode()).hexdigest()]


def test_reworked_task_without_verdicts_since_has_no_evidence():
    after = trow("DONE", attempt=2, rework_loops=1,
                 notes_json={"result": {}})
    assert adapter._task_receipt(after, None, None, trow("IN_PROGRESS")) is None


def test_root_lockfile_pins_xstate():
    # F-4: xstate is no longer loaded in the privileged bridge process;
    # the machine is vendored locally, so no third-party tarball (and
    # no integrity-less lock entry) remains.
    lock = json.loads((REPO / "package-lock.json").read_text())
    assert "node_modules/xstate" not in lock["packages"]
    pkg = json.loads((REPO / "package.json").read_text())
    assert "xstate" not in pkg.get("optionalDependencies", {})
    bridge = (Path(adapter.__file__).parent / "continuum_bridge.mjs").read_text()
    assert "import('xstate')" not in bridge and 'from "xstate"' not in bridge \
        and "from 'xstate'" not in bridge
    machine = (Path(adapter.__file__).parent / "continuum"
               / "phase-state.machine.mjs").read_text()
    assert "xstate" not in machine


def test_seed_receipt_disabled_and_task_land_never_seeds(monkeypatch):
    with pytest.raises(adapter.BridgeError):
        adapter.seed_receipt("rcpt-x", "swarm-task-gate-verdicts",
                             "done", "detail", "corr-1")
    src = Path(adapter.__file__).read_text()
    assert 'seeded = seed_receipt(' not in src
    assert "_persisted_consumed_approvals" in src
    assert "per-owner token required for swarm nodes" in (
        Path(adapter.__file__).parent / "continuum_bridge.mjs").read_text()


def test_reworked_zero_or_negative_verdicts_since_has_no_evidence():
    for since in (0, 0.0, -5):
        after = trow("DONE", attempt=2, rework_loops=1,
                     notes_json={"result": {}, "verdicts_since": since})
        assert adapter._task_receipt(after, None, None, trow("IN_PROGRESS")) is None


def test_approval_marker_falls_through_after_consumption(monkeypatch):
    monkeypatch.setattr(adapter, "_resolved_approval_marker",
                        lambda v, c="", s="", n="": v if v in (
                            "ledger://receipts/r1", "ledger://receipts/r2") else "")
    to = row("verification", evidence={"ruling_ref": "ledger://receipts/r1",
                                       "gate_approval": "ledger://receipts/r2"})
    assert adapter._phase_approval_marker(row("x"), to, None) == "ledger://receipts/r1"
    assert adapter._phase_approval_marker(
        row("x"), to, None, exclude={"ledger://receipts/r1"}) == "ledger://receipts/r2"
    after = trow("IN_PROGRESS", notes_json={"ruling_ref": "ledger://receipts/r1",
                                            "gate_approval": "ledger://receipts/r2"})
    assert adapter._task_approval_marker(trow("ESCALATED"), after,
                                         exclude={"ledger://receipts/r1"}) == "ledger://receipts/r2"


def test_bridge_and_reconciler_bind_tool_to_node_kind_and_hyphen_delim():
    bridge = (Path(adapter.__file__).parent / "continuum_bridge.mjs").read_text()
    assert "tool !== 'swarm-phase-verifier'" in bridge
    assert "tool !== 'swarm-task-gate-verdicts'" in bridge
    assert "[^A-Za-z0-9._]" in bridge and "[^A-Za-z0-9._-]" not in bridge
    assert "readSecretFile" in bridge and "process.env.CONTINUUM_BRIDGE_TOKEN;" not in bridge
    rec = (Path(adapter.__file__).parent
           / "continuum_reconcile.py").read_text()
    assert "_TOOL_CALLERS" in rec and "swarm-task-gate-verdicts" in rec


# --- Round-3 review findings: executed behaviour (F-1..F-7) -----------------

def test_prior_episode_approval_ref_never_recounts(monkeypatch):
    monkeypatch.setattr(
        adapter, "_resolved_approval_marker",
        lambda v, c="", s="", n="": v if isinstance(v, str)
        and v.startswith("ledger://receipts/") else "")
    frm = row("human_needed",
              evidence={"gate_approval": "ledger://receipts/r1"})
    to = row("verification",
             evidence={"gate_approval": "ledger://receipts/r1"})
    assert adapter._phase_approval_markers(frm, to, None) == []
    assert adapter._phase_approval_marker(frm, to, "ledger://receipts/r1") == ""
    before = trow("ESCALATED", notes_json={"gate_approval": "ledger://receipts/r1"})
    after = trow("IN_PROGRESS", notes_json={"gate_approval": "ledger://receipts/r1"})
    assert adapter._task_approval_markers(before, after) == []
    # A newly presented ref (delta) still counts.
    fresh = row("verification",
                evidence={"gate_approval": "ledger://receipts/r2"})
    assert adapter._phase_approval_markers(frm, fresh, None) == [
        "ledger://receipts/r2"]


def test_drive_event_gate_and_land_require_receipt_ref(monkeypatch):
    monkeypatch.setenv("SWARM_CONTINUUM_MIRROR", "1")

    def boom(*a, **k):
        raise AssertionError("bridge must not be reached")

    monkeypatch.setattr(adapter, "_bridge_step", boom)
    for ev in ({"type": "GATE_APPROVE"}, {"type": "RESUME"},
               {"type": "LAND"}):
        assert adapter.drive_event("g/n", "t", "o", ev)["refused"] is True


def test_drive_event_repropose_and_activate_from_gated_hold_require_approval(monkeypatch):
    monkeypatch.setenv("SWARM_CONTINUUM_MIRROR", "1")
    monkeypatch.setattr(adapter, "node_state",
                        lambda node: {"exists": True, "state": "held", "hold_origin": "gated"})
    monkeypatch.setattr(adapter, "_bridge_step",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("bridge must not be reached")))
    assert adapter.drive_event("g/n", "t", "o", {"type": "REPROPOSE"})["refused"] is True
    monkeypatch.setattr(adapter, "node_state",
                        lambda node: {"exists": True, "state": "proposed", "gated_unapproved_repropose": True})
    assert adapter.drive_event("g/n", "t", "o", {"type": "ACTIVATE"})["refused"] is True
    monkeypatch.setattr(adapter, "_bridge_step", lambda *a, **k: {"mirrored": True, "state": "active"})
    assert adapter.drive_event("g/n", "t", "o", {"type": "ACTIVATE", "approvalRef": "ledger://receipts/r1"})["mirrored"] is True


def test_task_receipt_historical_envelope_without_episode_binding_refused(
        monkeypatch):
    import swarm.gates as gates
    monkeypatch.setattr(gates, "validate_verdict", lambda env: env["payload"])

    def env(corr, issued):
        return json.dumps({"correlation_id": corr, "sig": "s", "payload": {
            "task_id": "T1", "verdict": "pass", "gate": "review",
            "issued_at": issued}})
    rows = [{"task_id": "T1", "ts": 10.0, "sig": "s",
             "envelope_json": env("corr-1", 10.0)}]
    monkeypatch.setattr(adapter, "_task_verdict_rows",
                        lambda *a, **k: rows)
    # Empty correlation: envelope under any correlation never counts.
    after = trow("DONE", correlation_id="",
                 notes_json={"gates": ["review"], "result": {}})
    assert adapter._task_receipt(after, None, None, trow("APPROVED")) is None
    assert adapter._envelope_digests(rows, "", None, ()) == []
    # Since unset, no required gates, historical envelope: refused.
    after2 = trow("DONE", correlation_id="corr-1",
                  notes_json={"gates": [], "result": {}})
    assert adapter._task_receipt(after2, None, None, trow("APPROVED")) is None
    # Since unset and no row timestamps to derive an episode from: refused.
    after3 = trow("DONE", correlation_id="corr-1",
                  notes_json={"gates": ["review"], "result": {}})
    assert adapter._task_receipt(after3, None, None, trow("APPROVED")) is None


@pytest.mark.skipif(shutil.which("node") is None,
                    reason="needs node (xstate not required)")
def test_bridge_executed_step_refusal_receipt_binding_and_seed_token(
        tmp_path, operator_token_files):
    import os, stat, sys
    detail_file = tmp_path / "detail.txt"
    detail_file.write_text("phase 9.10 ruling")
    stub = tmp_path / "bendsql"
    stub.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "q = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "if 'continuum_receipts' in q and 'SELECT receipt_id' in q:\n"
        f"    d = open({str(detail_file)!r}).read()\n"
        "    print('rcpt-1\\thuman-approval\\tapproved\\t' + d +"
        " '\\twrapper\\tcorr-1\\t2026-01-01T00:00:00Z')\n"
        "elif 'continuum_graphs' in q:\n"
        "    print('x\\tswarm-phase-store')\n"
        "else:\n"
        "    print('')\n")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    pass_file = tmp_path / "pass"; pass_file.write_text("pw")
    # F-2: expected tokens are in the real operator home (fixture);
    # no CONTINUUM_SECRETS_DIR/HOME override is honoured.
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}" + os.environ.get("PATH", ""),
           "CONTINUUM_BRIDGE_CALLER_TOKEN": "tok",
           "CONTINUUM_BRIDGE_CALLER_OWNER_TOKEN": "ownertok"}
    for name in ("CONTINUUM_PHASE_VERIFIER_TOKEN",
                 "CONTINUUM_BRIDGE_CALLER_PHASE_VERIFIER_TOKEN"):
        env.pop(name, None)
    bridge = tmp_path / "hermetic-bridge" / "continuum_bridge.mjs"
    if not bridge.exists():
        bridge = Path(adapter.__file__).parent / "continuum_bridge.mjs"
    node_id = "swarm-phases-corr-002d-1/phase-9-002e-1"
    # Step GATE_APPROVE with no approvalRef: executed refusal, exit 3,
    # before any actor/xstate use. F-5: use the real per-owner credential
    # so the refusal comes from resolveApprovalForNode, not swarmOwnerOk.
    ev_file = tmp_path / "ev.json"
    ev_file.write_text(json.dumps({"type": "GATE_APPROVE"}))
    r = subprocess.run(["node", str(bridge), "step", node_id, "t",
                        "swarm-phase-store", str(ev_file)],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 3 and json.loads(r.stdout)["refused"] is True
    assert "approval ref does not resolve for GATE_APPROVE" in r.stdout, r.stdout
    # With a subject-bound approval receipt the approval check passes and
    # the refusal is the machine's (proposed refuses GATE_APPROVE) instead.
    detail_file.write_text("phase 9.1 ruling")
    ev_file.write_text(json.dumps(
        {"type": "GATE_APPROVE", "approvalRef": "ledger://receipts/rcpt-1"}))
    r = subprocess.run(["node", str(bridge), "step", node_id, "t",
                        "swarm-phase-store", str(ev_file)],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 3 and json.loads(r.stdout)["refused"] is True
    assert "approval ref does not resolve" not in r.stdout, r.stdout
    # Receipt mode executes delimited-subject + correlation binding:
    # '9.1' must not match inside '9.10', must match '9.1' exactly.
    r = subprocess.run(["node", str(bridge), "receipt", "rcpt-1",
                        "corr-1", "9.1"], capture_output=True, text=True,
                       env=env)
    assert json.loads(r.stdout)["approval_resolves"] is False, r.stdout
    detail_file.write_text("phase 9.1 ruling")
    r = subprocess.run(["node", str(bridge), "receipt", "rcpt-1",
                        "corr-1", "9.1"], capture_output=True, text=True,
                       env=env)
    assert json.loads(r.stdout)["approval_resolves"] is True, r.stdout
    r = subprocess.run(["node", str(bridge), "receipt", "rcpt-1",
                        "corr-OTHER", "9.1"], capture_output=True,
                       text=True, env=env)
    assert json.loads(r.stdout)["approval_resolves"] is False
    # Missing caller token: step fails closed before any SQL.
    bad = {**env, "CONTINUUM_BRIDGE_CALLER_TOKEN": "wrong"}
    r = subprocess.run(["node", str(bridge), "step", node_id, "t", "o",
                        str(ev_file)], capture_output=True, text=True,
                       env=bad)
    assert r.returncode != 0 and "not authorised" in (r.stderr + r.stdout)
    r = subprocess.run(["node", str(bridge), "receipt", "rcpt-1",
                        "corr-1", "9.1"], capture_output=True, text=True,
                       env=bad)
    assert r.returncode != 0 and "not authorised" in (r.stderr + r.stdout)
    # F-4: state/board likewise fail closed without the caller token.
    for mode_args in (["state", node_id], ["board", "swarm-phases-"]):
        r = subprocess.run(["node", str(bridge), *mode_args],
                           capture_output=True, text=True, env=bad)
        assert r.returncode != 0 and "not authorised" in (r.stderr + r.stdout), mode_args
    # Seed with generic bridge token only: per-tool token fail-closed.
    r = subprocess.run(["node", str(bridge), "seed-receipt", "rcpt-x",
                        "swarm-phase-verifier", "passed", "detail",
                        "corr-1"], capture_output=True, text=True, env=env)
    assert r.returncode != 0 and "per-tool token" in (r.stderr + r.stdout)


# --- Round-4 review findings (F-2/F-3/F-5/F-6/F-7/F-8) -----------------------

def test_replay_backlog_earlier_transition_replays_with_outbox_dir(
        tmp_path, monkeypatch):
    import sqlite3
    trusted = tmp_path / "trusted"; trusted.mkdir()
    db = trusted / "tasks.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE phase_state (phase_id TEXT PRIMARY KEY, "
        "stage TEXT NOT NULL, verdict TEXT NOT NULL, "
        "holds_json TEXT NOT NULL DEFAULT '[]', awaiting_json TEXT, "
        "debt_json TEXT NOT NULL DEFAULT '[]', "
        "evidence_json TEXT NOT NULL DEFAULT '{}', "
        "updated_at TEXT NOT NULL, correlation_id TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO phase_state VALUES ('9.1', 'verification', '', "
        "'[]', NULL, '[]', '{}', 'now', 'corr-1')")
    conn.execute(
        "CREATE TABLE phase_transitions (id INTEGER PRIMARY KEY "
        "AUTOINCREMENT, phase_id TEXT, from_stage TEXT, to_stage TEXT, "
        "correlation_id TEXT, ts TEXT)")
    conn.execute(
        "INSERT INTO phase_transitions (phase_id, from_stage, to_stage,"
        " correlation_id, ts) VALUES ('9.1', 'executing',"
        " 'human_needed', 'corr-1', 't1'), ('9.1', 'human_needed',"
        " 'verification', 'corr-1', 't2')")
    conn.commit(); conn.close()
    # F-2: sole candidate is pinned _trusted_land_db (patched here).
    monkeypatch.setattr(adapter, "_trusted_land_db", lambda: db)
    captured = {}

    def fake_mirror(frm, to, **kw):
        captured.update(frm=frm, to=to, kw=kw)
        return {"mirrored": True}
    monkeypatch.setattr(adapter, "_mirror_phase", fake_mirror)
    outbox = tmp_path / "outbox"
    # F-4 (Round 8): queued episode ts ('t1') differs from the current
    # committed row's ('now') — the row has advanced past this entry.
    entry = {"op": "phase_transition", "from_row": row("executing"),
             "to_row": row("human_needed", verdict="", updated_at="t1")}
    result = adapter._replay(entry, outbox)
    # F-6: an earlier backlog entry replays (not refused/dropped) and
    # mirrors its own queued episode, not the final committed state.
    assert result["mirrored"] is True
    assert captured["to"].get("stage") == "human_needed"
    # F-5: the replay outbox home is propagated to the mirror.
    assert captured["kw"].get("outbox_dir") == outbox


def test_replay_ignores_planted_db_beside_outbox(tmp_path, monkeypatch):
    import sqlite3
    home = tmp_path / "outbox-home"; home.mkdir()
    # Attacker plants a self-consistent tasks.db beside the outbox.
    db = home / "tasks.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE phase_state (phase_id TEXT PRIMARY KEY, "
        "stage TEXT NOT NULL, verdict TEXT NOT NULL, "
        "holds_json TEXT NOT NULL DEFAULT '[]', awaiting_json TEXT, "
        "debt_json TEXT NOT NULL DEFAULT '[]', "
        "evidence_json TEXT NOT NULL DEFAULT '{}', "
        "updated_at TEXT NOT NULL, correlation_id TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO phase_state VALUES ('9.1', 'verification', '', "
        "'[]', NULL, '[]', '{}', 'now', 'corr-1')")
    conn.execute(
        "CREATE TABLE phase_transitions (id INTEGER PRIMARY KEY "
        "AUTOINCREMENT, phase_id TEXT, from_stage TEXT, to_stage TEXT, "
        "correlation_id TEXT, ts TEXT)")
    conn.execute(
        "INSERT INTO phase_transitions (phase_id, from_stage, to_stage,"
        " correlation_id, ts) VALUES ('9.1', 'discussing',"
        " 'verification', 'corr-1', 't1')")
    conn.commit(); conn.close()
    # Pinned store absent: fail closed; planted beside-outbox DB ignored.
    monkeypatch.setattr(adapter, "_trusted_land_db",
                        lambda: tmp_path / "nowhere" / "tasks.db")
    entry = {"op": "phase_transition", "from_row": row("discussing"),
             "to_row": row("verification")}
    assert adapter._replay(entry, home)["refused"] is True


def test_receipts_ok_missing_gate_ts_and_reused_approval_fail(monkeypatch):
    from swarm import continuum_reconcile as rec
    node = "swarm-phases-corr-002d-1/phase-9-002e-1"
    ledger = [["1", "GATE", "", ""],
              ["2", "GATE_APPROVE", "ledger://receipts/r1",
               "2026-01-01T00:00:00Z"]]
    state = {"global": [["swarm-phases-corr-002d-1/phase-9-002e-1", "2"]]}

    def fake(q):
        if "WHERE evidence_ref" in q:
            return list(state["global"])
        if "FROM continuum_transitions" in q:
            return [list(r) for r in ledger]
        if "continuum_receipts" in q:
            return [["human-approval", "approved", "phase 9.1 ruling",
                     "corr-1", "2026-01-02T00:00:00Z"]]
        return []
    monkeypatch.setattr(rec, "sql_rows", fake)
    # F-7: gating row exists but its timestamp is missing: fail closed.
    assert rec.receipts_ok(node) is False
    ledger[0][3] = "2026-01-01T00:00:00Z"
    assert rec.receipts_ok(node) is True
    # F-7: same approval ref consumed in two ledger rows: fail closed.
    state["global"] = [[node, "2"], [node, "3"]]
    assert rec.receipts_ok(node) is False


def test_bridge_resolve_evidence_binds_episode_fields():
    bridge = (Path(adapter.__file__).parent
              / "continuum_bridge.mjs").read_text()
    # F-3: phase template + task binding/digest recomputation.
    assert "swarm phase verifier digest" in bridge
    assert "verdicts_since" in bridge and "rework_loops" in bridge
    assert "createHash('sha256')" in bridge
    # F-8: quoted-TSV parser, not naive split.
    assert "parseTsvRows" in bridge
    assert "out.split('\\n').map((l) => l.split('\\t'))" not in bridge
    # F-4: node-scoped receipt mode uses the timed/consumed check.
    assert "resolveApprovalForNode(refFull, nodeArg" in bridge


@pytest.mark.skipif(shutil.which("node") is None,
                    reason="needs node (xstate not required)")
def test_bridge_sqlrows_parses_quoted_tab_newline_quote(tmp_path, operator_token_files):
    import os, stat, sys
    stub = tmp_path / "bendsql"
    stub.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "q = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "if 'continuum_receipts' in q:\n"
        "    print('rcpt-1\\thuman-approval\\tapproved\\t'\n"
        "          '\"phase 9.1\\tline1\\nline2 \"\"q\"\"\"\\twrapper'\n"
        "          '\\tcorr-1\\t2026-01-01T00:00:00Z')\n"
        "else:\n"
        "    print('')\n")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}" + os.environ.get("PATH", ""),
           "CONTINUUM_BRIDGE_CALLER_TOKEN": "tok"}
    (tmp_path / "pass").write_text("pw")
    bridge = tmp_path / "hermetic-bridge" / "continuum_bridge.mjs"
    if not bridge.exists():
        bridge = Path(adapter.__file__).parent / "continuum_bridge.mjs"
    r = subprocess.run(["node", str(bridge), "receipt", "rcpt-1",
                        "corr-1", "9.1"], capture_output=True, text=True,
                       env=env)
    payload = json.loads(r.stdout)
    assert payload["detail"] == 'phase 9.1\tline1\nline2 "q"', r.stdout
    assert payload["approval_resolves"] is True


# --- Round-5 review findings (F-1/F-3/F-4) --------------------------------

def test_replay_candidates_default_layout_outbox_is_swarm_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(adapter, "_trusted_land_db", lambda: tmp_path / "tasks.db")
    monkeypatch.setenv("SWARM_CONTINUUM_TRUSTED_STORE", str(tmp_path / "planted.db"))
    got = adapter._replay_store_candidates({}, tmp_path)
    assert got == [(tmp_path / "tasks.db").resolve()]
    got2 = adapter._replay_store_candidates({}, None)
    assert got2 == [(tmp_path / "tasks.db").resolve()]


def test_holds_resume_and_land_bridge_refusals_are_retryable(monkeypatch):
    monkeypatch.setenv("SWARM_CONTINUUM_MIRROR", "1")
    monkeypatch.setattr(adapter, "node_state",
                        lambda n: {"exists": True, "state": "held"})
    monkeypatch.setattr(adapter, "_resolved_approval_marker",
                        lambda v, c="", s="", n="": v if isinstance(v, str)
                        and v.startswith("ledger://receipts/") else "")
    monkeypatch.setattr(adapter, "_bridge_step",
                        lambda *a, **k: {"mirrored": False, "refused": True, "why": "timing"})
    frm = row("executing", holds=[{"kind": "held"}],
              evidence={})
    to = row("executing", evidence={"gate_approval": "ledger://receipts/r1"})
    res = adapter._mirror_phase(frm, to)
    assert res["refused"] is True and res["retryable"] is True
    monkeypatch.setattr(adapter, "node_state",
                        lambda n: {"exists": True, "state": "active"})
    digest = "a" * 64
    monkeypatch.setattr(adapter, "_phase_land_receipt",
                        lambda rid, corr, node="": {"resolves": True, "tool": "swarm-phase-verifier", "caller": "swarm-phase-verifier", "correlation": corr, "detail": f"digest {digest}"})
    res2 = adapter._mirror_phase(row("verification"),
                                 row("passed", evidence={"verifier_digest": digest}))
    assert res2["refused"] is True and res2["retryable"] is True
    monkeypatch.setattr(adapter, "_task_receipt_with_digests",
                        lambda *a, **k: ("rcpt-1", "detail", ["d" * 64]))
    monkeypatch.setattr(adapter, "_task_land_receipt_ok", lambda *a, **k: True)
    res3 = adapter._mirror_task(trow("IN_REVIEW"), trow("APPROVED"))
    assert res3["refused"] is True and res3["retryable"] is True


def test_drive_land_bound_phase_debt_and_stage_guards(monkeypatch):
    digest = "a" * 64
    node = adapter.phase_node_id("corr-1", "9.1")
    cur = {"phase_id": "9.1", "correlation_id": "corr-1", "stage": "verification",
           "debt": [{"accepted_by": "user"}], "evidence": {"verifier_digest": digest}}
    state = {"cur": cur, "detail": f"digest {digest} accepted_by=user"}
    monkeypatch.setattr(adapter, "_reread_phase_row", lambda db, q: state["cur"])
    monkeypatch.setattr(adapter, "_phase_land_receipt",
                        lambda rid, corr, n="": {"detail": state["detail"]})
    exp, _ = adapter._phase_receipt(cur, digest)
    assert adapter._drive_land_bound(node, exp) is False  # stage not landed
    cur = {**cur, "stage": "passed_with_recorded_debt",
           "debt": [{"accepted_by": "agent"}]}
    state["cur"] = cur
    exp, _ = adapter._phase_receipt(cur, digest)
    assert adapter._drive_land_bound(node, exp) is False  # debt not user-accepted
    cur = {**cur, "debt": [{"accepted_by": "user"}]}
    state["cur"] = cur
    state["detail"] = f"digest {digest}"
    assert adapter._drive_land_bound(node, exp) is False  # receipt lacks accepted_by=user
    state["detail"] = f"digest {digest} accepted_by=user"
    assert adapter._drive_land_bound(node, exp) is True
    cur = {**cur, "stage": "passed", "debt": []}
    state["cur"] = cur
    state["detail"] = f"digest {digest}"
    exp, _ = adapter._phase_receipt(cur, digest)
    assert adapter._drive_land_bound(node, exp) is True


# --- Round-6 review findings (F-1..F-6) -------------------------------------

def test_trusted_land_db_ignores_invoker_swarm_dir(tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"; scratch.mkdir()
    monkeypatch.setenv("SWARM_DIR", str(scratch))
    before = adapter._trusted_land_db()
    assert before != scratch / "tasks.db"
    # F-2: TRUSTED_STORE env never repoints it.
    monkeypatch.setenv("SWARM_CONTINUUM_TRUSTED_STORE", str(scratch / "pinned.db"))
    assert adapter._trusted_land_db() == before


def test_bridge_strips_swarm_dir_and_checks_local_episode(monkeypatch):
    from types import SimpleNamespace
    seen = []
    monkeypatch.setenv("SWARM_DIR", "/tmp/scratch-swarm")
    monkeypatch.setattr(adapter.subprocess, "run",
                        lambda argv, **kw: seen.append(dict(kw.get("env") or {}))
                        or SimpleNamespace(returncode=0, stdout="{}", stderr=""))
    adapter._bridge(["state", "g/n"])
    assert "SWARM_DIR" not in seen[0]
    bridge = (Path(adapter.__file__).parent / "continuum_bridge.mjs").read_text()
    assert "localEpisodeOk(nodeId, ev)" in bridge
    assert "continuum_local_check.py" in bridge
    assert "local_episode_ok" in (
        Path(adapter.__file__).parent / "continuum_local_check.py").read_text()


def test_replay_fabricated_queued_fields_refused(tmp_path, monkeypatch):
    import sqlite3
    trusted = tmp_path / "trusted"; trusted.mkdir()
    db = trusted / "tasks.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE phase_state (phase_id TEXT PRIMARY KEY, "
        "stage TEXT NOT NULL, verdict TEXT NOT NULL, "
        "holds_json TEXT NOT NULL DEFAULT '[]', awaiting_json TEXT, "
        "debt_json TEXT NOT NULL DEFAULT '[]', "
        "evidence_json TEXT NOT NULL DEFAULT '{}', "
        "updated_at TEXT NOT NULL, correlation_id TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO phase_state VALUES ('9.1', 'verification', '', "
        "'[]', NULL, '[]', '{}', 'now', 'corr-1')")
    conn.execute(
        "CREATE TABLE phase_transitions (id INTEGER PRIMARY KEY "
        "AUTOINCREMENT, phase_id TEXT, from_stage TEXT, to_stage TEXT, "
        "correlation_id TEXT, ts TEXT)")
    conn.execute(
        "INSERT INTO phase_transitions (phase_id, from_stage, to_stage,"
        " correlation_id, ts) VALUES ('9.1', 'executing',"
        " 'human_needed', 'corr-1', 't1')")
    conn.commit(); conn.close()
    monkeypatch.setattr(adapter, "_trusted_land_db", lambda: db)
    forged = row("human_needed", holds=[{"kind": "blocked_hold"}],
                 evidence={"verifier_digest": "f" * 64})
    entry = {"op": "phase_transition", "from_row": row("executing"),
             "to_row": forged}
    assert adapter._replay(entry, tmp_path / "outbox")["refused"] is True


def test_reconcile_local_episode_ok_against_local_store(tmp_path, monkeypatch):
    import sqlite3
    from swarm import continuum_reconcile as rec
    db = tmp_path / "tasks.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE phase_state (phase_id TEXT PRIMARY KEY, "
        "stage TEXT NOT NULL, verdict TEXT NOT NULL, "
        "holds_json TEXT NOT NULL DEFAULT '[]', awaiting_json TEXT, "
        "debt_json TEXT NOT NULL DEFAULT '[]', "
        "evidence_json TEXT NOT NULL DEFAULT '{}', "
        "updated_at TEXT NOT NULL, correlation_id TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO phase_state VALUES ('9.1', 'human_needed', '', "
        "'[]', '{}', '[]', '{}', 'now', 'corr-1')")
    conn.commit(); conn.close()
    monkeypatch.setattr(rec, "_trusted_db", lambda: db)
    node = adapter.phase_node_id("corr-1", "9.1")
    assert rec.local_episode_ok(node, "gated") is True
    assert rec.local_episode_ok(node, "landed") is False  # kernel landed, local gated: divergence


def test_operator_token_files_never_touch_real_home(operator_token_files, tmp_path):
    # F-8: fixture is hermetic in tmp_path; real operator home untouched.
    assert operator_token_files.name == ".continuum"
    assert operator_token_files.parent.parent == tmp_path / "home"
    assert (operator_token_files / "bridge.token").read_text().strip() == "tok"


# --- Round-7 review findings (F-1..F-8) -------------------------------------

def test_f1_phase_transition_omitted_updated_at_refused(tmp_path):
    import sqlite3
    db = tmp_path / "tasks.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE phase_transitions (id INTEGER PRIMARY KEY, phase_id TEXT, from_stage TEXT, to_stage TEXT, correlation_id TEXT, ts TEXT)")
    conn.execute("INSERT INTO phase_transitions VALUES (1,'9.1','executing','human_needed','corr-1','t1')")
    conn.commit(); conn.close()
    frm = row("executing")
    assert adapter._phase_transition_occurred(db, frm, row("human_needed")) is False
    assert adapter._phase_transition_occurred(db, frm, row("human_needed", updated_at="wrong")) is False
    assert adapter._phase_transition_occurred(db, frm, row("human_needed", updated_at="t1")) is True


def test_f1_task_transition_exact_ts_not_window(tmp_path):
    import sqlite3
    db = tmp_path / "tasks.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE tasks (task_id TEXT, correlation_id TEXT)")
    conn.execute("CREATE TABLE transitions (task_id TEXT, from_state TEXT, to_state TEXT, ts REAL)")
    conn.execute("INSERT INTO tasks VALUES ('T1','corr-1')")
    conn.execute("INSERT INTO transitions VALUES ('T1','CLAIMED','IN_PROGRESS',150.0)")
    conn.commit(); conn.close()
    before = {"task_id": "T1", "state": "CLAIMED", "correlation_id": "corr-1", "updated_at": 100.0}
    assert adapter._task_transition_occurred(db, before, {"task_id": "T1", "state": "IN_PROGRESS", "correlation_id": "corr-1", "updated_at": 999.0}) is False
    assert adapter._task_transition_occurred(db, before, {"task_id": "T1", "state": "IN_PROGRESS", "correlation_id": "corr-1", "updated_at": 150.0}) is True


def test_f2_f3_f4_env_pinning(tmp_path, monkeypatch):
    from swarm import continuum_reconcile as rec, continuum_publish as pub
    monkeypatch.setenv("SWARM_CONTINUUM_TRUSTED_STORE", str(tmp_path / "planted.db"))
    monkeypatch.setenv("CONTINUUM_BENDSQL", "/evil/bendsql")
    monkeypatch.setenv("CONTINUUM_PASS_FILE", "/evil/pass")
    monkeypatch.setenv("CONTINUUM_LEDGER_DB", "evil;DROP")
    monkeypatch.setenv("CONTINUUM_NATS_URL", "nats://evil:1")
    monkeypatch.setenv("CONTINUUM_NATS_CONF", "/evil/conf")
    monkeypatch.setenv("CONTINUUM_NATS_TOKEN_FILE", "/evil/token")
    import importlib
    rec2 = importlib.reload(rec)
    assert rec2.BENDSQL.startswith("/") and rec2.DB == "kanbanos_bridge"
    assert rec2.NATS_URL == "nats://127.0.0.1:4422"
    assert rec2.NATS_CONF == "/etc/omega-plane-nats/nats-server.conf"
    assert rec2._trusted_db().name == "tasks.db" and "planted" not in str(rec2._trusted_db())
    src = Path(pub.__file__).read_text()
    assert "CONTINUUM_NATS_TOKEN_FILE" not in src.split("def _token")[1].split("async def")[0].replace("never", "")
    assert 'os.environ.get("CONTINUUM_NATS_URL"' not in src
    assert 'os.environ.get("CONTINUUM_NATS_CONF"' not in src


def test_f5_reconcile_debt_any_verdict_word():
    src = (Path(adapter.__file__).parent / "continuum_reconcile.py").read_text()
    assert 'tmpl.group(4) not in ("passed", "passed_with_recorded_debt")' in src
    assert '"recordeddebt" in _norm' in src


def test_f6_bridge_no_gate_approve_default():
    bridge = (Path(adapter.__file__).parent / "continuum_bridge.mjs").read_text()
    assert "|| 'GATE_APPROVE')" not in bridge
    assert "['GATE', 'BLOCK', 'HOLD', 'GATE_REJECT']" in bridge


def test_f7_mirror_defer_owner_only(tmp_path, monkeypatch):
    import threading as _th
    from swarm.taskstore import TaskStore
    store = TaskStore(tmp_path / "t.db")
    ran = []
    monkeypatch.setattr(store, "_run_continuum_mirror", lambda b, a, r: ran.append((b, a, r)))
    store._tx_depth = 1
    store._tx_owner = 999999999  # non-owner thread
    store._mirror_or_defer({"task_id": "T"}, {"task_id": "T"}, "x")
    assert ran and store._mirror_pending == []
    ran.clear()
    store._tx_owner = _th.get_ident()
    store._mirror_or_defer({"task_id": "T"}, {"task_id": "T"}, "y")
    assert not ran and len(store._mirror_pending) == 1
    store.close()
