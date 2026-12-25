"""Per-attempt fencing of claims and results between two runners, and the secrets kept out of agent sessions."""
import importlib.util
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import ROOT

from swarm import hook_trigger, workbook_dispatch
from swarm.errors import ErrorCode, SwarmError
from swarm.results import apply_result
from swarm.taskstore import TaskState as S, TaskStore

SECRETS = ("SWARM_SIGNING_KEY", "SWARM_ED25519_KEY", "SWARM_ED25519_KEY_FILE", "SWARM_HITL_LEDGER_KEY",
           "SWARM_CONTROL_MUTATION_KEY", "SWARM_BINDING_RECEIPT_KEY", "SWARM_GRAPH_FINDING_KEY", "SWARM_WAIT_KIND_KEY",
           "SWARM_WAIT_KIND_KEY_FILE", "SWARM_HITL_LEDGER_KEY_FILE", "SWARM_CONTROL_MUTATION_KEY_FILE",
           "SWARM_BINDING_RECEIPT_KEY_FILE", "SWARM_GRAPH_FINDING_KEY_FILE", "SWARM_PHOENIX_TOKEN")
AGENT = {"id": "A05", "slug": "a05-backend"}


def _runner():
    spec = importlib.util.spec_from_file_location("swarm_run_fencing_under_test", ROOT / "scripts" / "swarm_run.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _planned(path: Path) -> TaskStore:
    store = TaskStore(path)
    store.create(task_id="T1", correlation_id="c1", capability="code.backend")
    store.transition("T1", S.VALIDATED)
    store.transition("T1", S.PLANNED)
    return store


def _peer_claims(path: Path) -> None:
    peer = TaskStore(path)
    peer.transition("T1", S.CLAIMED)
    peer.transition("T1", S.IN_PROGRESS)
    peer.set_notes("T1", running=123.0)


def test_a_claim_lost_to_a_peer_is_skipped_and_leaves_its_task_alone(tmp_path):
    mod = _runner()
    store = _planned(tmp_path / "tasks.db")
    stale = store.get("T1")
    _peer_claims(store.path)
    ctx = SimpleNamespace(emit=lambda *a, **k: None)
    args = SimpleNamespace(dry_run=True, task_timeout=30)

    assert mod.execute_one(store.path, stale, AGENT, args, ctx, tmp_path) == ("T1", "A05", "SKIPPED")
    runner = SimpleNamespace(_internal={}, store_path=store.path, ctx=ctx, leases=None)
    mod.Scheduler._internal_failure(runner, stale, AGENT, RuntimeError("boom"))

    row = store.get("T1")
    assert (row["state"], row["notes_json"]["running"]) == ("IN_PROGRESS", 123.0)


NEW_ATTEMPT = (S.FAILED, S.RETRY, S.CLAIMED, S.IN_PROGRESS)


# How the peer took the task over while this dispatch waited for its workbook ticket:
# - new-attempt: the peer failed, retried and re-claimed it (attempt + 1) and wrote its own mark;
# - same-attempt-rework: no transition (same attempt), only the peer's own mark fences this dispatch;
# - new-attempt-same-mark: the peer re-claimed it but wrote this dispatch's own mark back, so only the attempt fences.
@pytest.mark.parametrize(("peer_moves", "same_mark"), [(NEW_ATTEMPT, False), ((), False), (NEW_ATTEMPT, True)],
                         ids=["new-attempt", "same-attempt-rework", "new-attempt-same-mark"])
def test_a_refused_workbook_dispatch_leaves_a_peers_dispatch_and_mark_alone_however_the_peer_took_over(
        tmp_path, monkeypatch, peer_moves, same_mark):
    mod = _runner()
    store = _planned(tmp_path / "tasks.db")
    store.set_notes("T1", workbook_ref={"digest": "d"})

    peer_mark = {"running": 123.0, "running_token": "peer"}

    def peer_takes_over_then_refuse(*_a, **_k):
        peer = TaskStore(store.path)
        if same_mark:  # new-attempt-same-mark: copy the running/running_token execute_one just wrote, before the moves
            peer_mark.update({k: peer.get("T1")["notes_json"][k] for k in peer_mark})
        for state in peer_moves:
            peer.transition("T1", state)
        peer.set_notes("T1", running_deadline=456.0, **peer_mark)
        raise SwarmError(ErrorCode.E_POLICY, "no ticket")

    monkeypatch.setattr(workbook_dispatch, "issue_ticket", peer_takes_over_then_refuse)
    ctx = SimpleNamespace(emit=lambda *a, **k: None)
    args = SimpleNamespace(dry_run=True, task_timeout=30)

    # in every case the refusal must not fail the task nor clear the peer's mark: state, mark and deadline stay the peer's
    assert mod.execute_one(store.path, store.get("T1"), AGENT, args, ctx, tmp_path) == ("T1", "A05", "IN_PROGRESS")
    notes = store.get("T1")["notes_json"]
    assert {k: notes[k] for k in ("running", "running_token", "running_deadline")} == {**peer_mark, "running_deadline": 456.0}


@pytest.mark.parametrize("outputs", [[], [{"kind": "code.patch", "uri": "file://x"}]], ids=["result", "failing-intake"])
def test_a_headless_result_of_an_older_attempt_leaves_the_newer_one_alone(tmp_path, outputs):
    store = _planned(tmp_path / "tasks.db")
    store.transition("T1", S.CLAIMED)
    store.transition("T1", S.IN_PROGRESS)
    old = store.get("T1")
    store.transition("T1", S.FAILED)
    store.transition("T1", S.RETRY)
    store.transition("T1", S.CLAIMED)
    store.transition("T1", S.IN_PROGRESS)
    newer = store.get("T1")

    state = apply_result(store, old, agent_id="A05", meta={}, emit=lambda *a, **k: None, mode="headless",
                         result={"task_id": "T1", "state": "IN_REVIEW", "outputs": outputs})

    assert state == "IN_PROGRESS" and store.get("T1") == newer


def test_no_signing_secret_reaches_an_agent_or_follow_on_session(tmp_path, monkeypatch, capsys):
    mod = _runner()
    # every name the runner and follow-on paths strip as a controller secret is exercised here
    assert set(hook_trigger.CONTROL_SECRET_ENV) <= set(SECRETS)
    # delimited values: no secret's value is a substring of another's (SWARM_ED25519_KEY vs SWARM_ED25519_KEY_FILE)
    for name in SECRETS:
        monkeypatch.setenv(name, f"<leak:{name}>")
    args = SimpleNamespace(runtime="claude", claude_bin="claude", model=None, max_turns=1, allowed_tools="",
                           permission_mode="default", approval_mode="write")

    _argv, env, _cwd = mod.headless_command("claude", AGENT, tmp_path, tmp_path / ".swarm", args)

    assert [n for n in SECRETS if n in env or f"<leak:{n}>" in "\0".join(env.values())] == []
    follow_on = hook_trigger._follow_on_env()
    assert [n for n in SECRETS if n in follow_on or f"<leak:{n}>" in "\0".join(follow_on.values())] == []
    # the dry-run replay line must unset every name the live session drops, or a replay from the runner's shell leaks it
    mod.dry_run_invocation({"task_id": "T1", "attempt": 1}, AGENT, tmp_path, tmp_path / ".swarm", args)
    text = capsys.readouterr().err
    # matched on the raw output, not on whitespace tokens: the line's layout may change, the unsets may not
    for n in SECRETS:
        name = rf"(?<![A-Za-z0-9_]){re.escape(n)}(?![A-Za-z0-9_])"
        mentions = len(re.findall(name, text))
        unsets = len(re.findall(rf"(?:-u\s*|--unset[=\s]\s*)['\"]?{name}", text))
        # every secret name is unset, and each of its mentions is an unset operand, never a bare or assigned name
        assert unsets >= 1 and mentions == unsets, (n, text)
        assert re.search(rf"{name}['\"]?\s*=", text) is None, (n, text)
    # no secret value in any form, *_FILE key-file paths included
    assert [n for n in SECRETS if f"<leak:{n}>" in text] == []


@pytest.mark.parametrize("claimed", ["mine", None], ids=["claimed-with-token", "unclaimed"])
def test_a_legacy_tokenless_running_mark_survives_a_worker_failure_until_recover_stranded_expires_it(tmp_path, claimed):
    mod = _runner()
    store = _planned(tmp_path / "tasks.db")
    _peer_claims(store.path)  # a pre-upgrade runner: `running` with no running_token and no deadline
    task = store.get("T1")
    if claimed is not None:
        task["claimed"] = (task["attempt"], claimed)
    ctx = SimpleNamespace(emit=lambda *a, **k: None)
    runner = SimpleNamespace(_internal={}, store_path=store.path, ctx=ctx, leases=None)

    assert mod.Scheduler._internal_failure(runner, task, AGENT, RuntimeError("boom")).outcome == "IN_PROGRESS"
    row = store.get("T1")
    assert (row["state"], row["notes_json"]["running"]) == ("IN_PROGRESS", 123.0)

    assert mod.recover_stranded(store, "c1", now=123.0 + mod.STRANDED_STALE_S - 1) == []
    assert mod.recover_stranded(store, "c1", now=123.0 + mod.STRANDED_STALE_S + 1) == ["T1"]
    row = store.get("T1")
    assert (row["state"], row["notes_json"].get("running")) == ("FAILED", None)
