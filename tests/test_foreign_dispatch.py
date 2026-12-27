"""SW-5 (SPE-45258): cross-project dispatch — contract, claim/lease,
waiting-on-foreign taxonomy, and a real graph whose foreign-executor
node is completed by a separate executor process and traced.

The runner harness follows the repo's standard pattern (see
test_substrate_lease / test_substrate_handoff): the store at
tmp_path/.swarm, the runner loaded from scripts/, local sessions
stubbed. The foreign side is NOT stubbed: scripts/foreign_executor.py
runs as a subprocess against the same outbox.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_substrate_lease import CORR, _args, _load, _store

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from swarm import foreign_dispatch as fd  # noqa: E402
from swarm.errors import SwarmError  # noqa: E402
from swarm.taskstore import TaskStore  # noqa: E402

NOW = datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc)


@pytest.fixture()
def runner(monkeypatch, tmp_path):
    monkeypatch.delenv("SUBSTRATE_URL", raising=False)
    monkeypatch.delenv("SUBSTRATE_TOKEN", raising=False)
    # swarm_dir honours SWARM_DIR first; pin it to this test's store.
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    mod = _load("swarm_run")
    mod.build_envelope = lambda **kw: {"msg_type": kw["msg_type"], "payload": kw["payload"]}
    mod.sign_envelope = lambda env, **kw: env
    return mod


def _task(store: TaskStore, tid: str, agent: str, *, deps=(), acceptance=(), **notes) -> dict:
    store.create(task_id=tid, correlation_id=CORR, capability="code.backend", agent_id=agent,
                 title=f"{tid} work", depends_on=list(deps), acceptance=list(acceptance),
                 notes={"gates": [], **notes})
    store.transition(tid, "VALIDATED")
    store.transition(tid, "PLANNED")
    return store.get(tid)


def _envelope(**kw) -> dict:
    base = dict(correlation_id="corr-1", graph_id="g1", node_id="T-f", attempt=1,
                executor={"kind": "external", "target": "ref"}, brief="do the work",
                acceptance=["it is done"], now=NOW)
    base.update(kw)
    return fd.build_dispatch(**base)


# ---- contract (SPE-45260) -------------------------------------------------

def test_build_dispatch_shape_and_ttl_clamp():
    env = _envelope(ttl_s=10)
    assert env["contract"] == "swarm-foreign-dispatch.v1"
    assert env["dispatch_id"] == "fd-T-f-a1"
    assert env["lease"]["ttl_s"] == fd.MIN_TTL_S  # clamped to the lease contract's floor
    assert env["executor"] == {"kind": "external", "target": "ref"}
    assert env["work"]["acceptance"] == ["it is done"]


def test_build_dispatch_rejects_bad_kind_and_bool_ttl():
    with pytest.raises(SwarmError):
        _envelope(executor={"kind": "carrier-pigeon"})
    with pytest.raises(SwarmError):
        _envelope(ttl_s=True)
    with pytest.raises(SwarmError):
        _envelope(executor={"kind": "external", "command": "not-a-list"})


def test_offer_is_idempotent_and_conflict_refused(tmp_path):
    surface = fd.OutboxSurface(tmp_path / "out")
    env = _envelope()
    assert surface.offer(env) == env
    assert surface.offer(env) == env  # same content: no-op
    changed = _envelope(brief="different work")
    with pytest.raises(SwarmError):
        surface.offer(changed)


def test_claim_first_wins_and_heartbeat_is_holder_only(tmp_path):
    surface = fd.OutboxSurface(tmp_path / "out")
    env = _envelope()
    surface.offer(env)
    first = surface.claim(env["dispatch_id"], "worker-1", now=NOW)
    assert first is not None and first["claimed_by"] == "worker-1"
    assert surface.claim(env["dispatch_id"], "worker-2", now=NOW) is None  # first claim wins
    assert surface.heartbeat(env["dispatch_id"], "worker-2", now=NOW) is None  # not the holder
    beaten = surface.heartbeat(env["dispatch_id"], "worker-1", now=NOW + timedelta(seconds=60))
    assert beaten is not None and beaten["expires_at"] > first["expires_at"]


def test_complete_is_holder_only_and_terminal(tmp_path):
    surface = fd.OutboxSurface(tmp_path / "out")
    env = _envelope()
    surface.offer(env)
    surface.claim(env["dispatch_id"], "worker-1", now=NOW)
    with pytest.raises(SwarmError):
        surface.complete(env["dispatch_id"], "worker-2", {"state": "completed"}, now=NOW)
    record = surface.complete(env["dispatch_id"], "worker-1",
                              {"state": "completed", "summary_md": "done", "artifacts": ["a.txt"]}, now=NOW)
    assert record["state"] == "completed" and record["artifacts"] == ["a.txt"]
    assert surface.status(env["dispatch_id"], now=NOW) == "completed"
    assert surface.claim(env["dispatch_id"], "worker-3", now=NOW) is None  # terminal


def test_status_derives_expired_from_the_lease_clock(tmp_path):
    surface = fd.OutboxSurface(tmp_path / "out")
    env = _envelope()
    surface.offer(env)
    assert surface.status(env["dispatch_id"], now=NOW) == "offered"
    surface.claim(env["dispatch_id"], "worker-1", now=NOW, ttl_s=30)
    assert surface.status(env["dispatch_id"], now=NOW + timedelta(seconds=10)) == "claimed"
    assert surface.status(env["dispatch_id"], now=NOW + timedelta(seconds=31)) == "expired"


def test_rework_gets_its_own_dispatch_and_not_the_old_result(tmp_path):
    """SwarmAuditCore-5: a rework keeps the attempt, so the loop must make the id."""
    surface = fd.OutboxSurface(tmp_path / "out")
    first = surface.offer(_envelope())
    surface.claim(first["dispatch_id"], "worker-1", now=NOW)
    surface.complete(first["dispatch_id"], "worker-1", {"state": "completed"}, now=NOW)
    again = surface.offer(_envelope(rework_loops=1, brief="fix the findings"))
    assert again["dispatch_id"] != first["dispatch_id"]
    assert surface.result_of(again["dispatch_id"]) is None


def test_withdrawn_or_aged_offers_cannot_be_claimed(tmp_path):
    surface = fd.OutboxSurface(tmp_path / "out")
    env = surface.offer(_envelope())
    assert surface.claim(env["dispatch_id"], "late", now=NOW + timedelta(days=30)) is None
    surface.withdraw(env["dispatch_id"], now=NOW)
    assert surface.claim(env["dispatch_id"], "worker-1", now=NOW) is None
    assert surface.list_dispatch_ids() == [env["dispatch_id"]]


def test_an_expired_claim_is_taken_over_within_the_window(tmp_path):
    surface = fd.OutboxSurface(tmp_path / "out")
    env = surface.offer(_envelope())
    did = env["dispatch_id"]
    surface.claim(did, "dead", now=NOW, ttl_s=30)
    assert surface.claim(did, "worker-2", now=NOW + timedelta(seconds=10)) is None
    taken = surface.claim(did, "worker-2", now=NOW + timedelta(seconds=31))
    assert taken is not None and surface.claim_of(did)["claimed_by"] == "worker-2"
    with pytest.raises(SwarmError):
        surface.complete(did, "dead", {"state": "completed"}, now=NOW + timedelta(seconds=32))


def test_executor_reports_a_missing_binary_as_failed(tmp_path):
    surface = fd.OutboxSurface(tmp_path / "out")
    env = surface.offer(_envelope(now=datetime.now(timezone.utc),
                                  executor={"kind": "external", "command": [str(tmp_path / "nope")]}))
    subprocess.run([sys.executable, str(ROOT / "scripts" / "foreign_executor.py"), "--outbox", str(surface.root),
                    "--workdir", str(tmp_path), "--once"], capture_output=True, timeout=60, check=True)
    assert surface.status(env["dispatch_id"], now=datetime.now(timezone.utc)) == "failed"


# ---- taxonomy (SPE-45262) ---------------------------------------------------

def test_foreign_wait_attaches_the_foreign_state(tmp_path):
    surface = fd.OutboxSurface(tmp_path / "out")
    env = _envelope()
    surface.offer(env)
    wait = surface.foreign_wait(env["dispatch_id"], now=NOW)
    assert wait["state"] == "waiting-on-foreign" and wait["foreign_state"] == "offered"
    assert wait["claimed_by"] is None and wait["executor"]["kind"] == "external"
    surface.claim(env["dispatch_id"], "worker-1", now=NOW, ttl_s=30)
    wait = surface.foreign_wait(env["dispatch_id"], now=NOW + timedelta(seconds=45))
    assert wait["foreign_state"] == "expired" and wait["claimed_by"] == "worker-1"
    assert wait["lease_expires_at"] is not None
    surface.complete(env["dispatch_id"], "worker-1", {"state": "completed"}, now=NOW)
    assert surface.foreign_wait(env["dispatch_id"], now=NOW) is None  # terminal: no wait


# ---- the proof: a real graph, a real foreign process (SPE-45264) ------------

def _session(agent, prompt, repo, args, *, on_session=None):
    tid = json.loads(prompt.split("```json\n", 1)[1].split("\n```", 1)[0])["payload"]["task_id"]
    return "```json\n" + json.dumps({"task_id": tid, "state": "IN_REVIEW", "summary_md": f"{tid} done"}) + "\n```", \
        {"returncode": 0}


def test_real_graph_foreign_node_completed_by_a_separate_process(tmp_path, runner, monkeypatch):
    store = _store(tmp_path)
    _task(store, "T-local", "A03")
    _task(store, "T-foreign", "A05", deps=["T-local"], acceptance=["the artifact exists"],
          executor={"kind": "external", "target": "ref-exec",
                    "command": [sys.executable, "-c",
                                "open('proof.txt', 'w').write('foreign work')\nprint('artifact: proof.txt')"]})
    repo = tmp_path / "work"
    repo.mkdir()
    outbox = tmp_path / "outbox"
    executor = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts" / "foreign_executor.py"),
         "--outbox", str(outbox), "--kind", "external", "--target", "ref-exec",
         "--workdir", str(repo), "--max-wait-s", "120"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    events: list = []
    try:
        monkeypatch.setattr(runner, "run_agent_headless", _session)
        args = _args(repo=str(repo), max_parallel=2, max_rounds=10, once=False)
        args.claude_bin = sys.executable
        args.foreign_outbox = str(outbox)
        args.foreign_poll_s = 0.2
        args.foreign_wait_s = 60
        ctx = SimpleNamespace(correlation_id=CORR, emit=lambda t, p, **k: events.append((t, p)))
        out = runner.run(args, ctx)
    finally:
        executor.terminate()
        executor.wait(timeout=10)
    assert out["complete"] is True and out["counts"] == {"DONE": 2}
    assert (repo / "proof.txt").read_text() == "foreign work"  # the foreign process did the work
    types = [t for t, _ in events]
    assert "foreign.dispatched" in types and "foreign.completed" in types
    # The surface carries the full lease story for the dispatch.
    surface = fd.OutboxSurface(outbox)
    (dispatch_id,) = surface.list_dispatch_ids()
    claim = surface.claim_of(dispatch_id)
    result = surface.result_of(dispatch_id)
    assert claim["claimed_by"] == "external-worker" and claim["expires_at"] > claim["claimed_at"]
    assert result["state"] == "completed" and result["artifacts"] == ["proof.txt"]
    assert store.get("T-foreign")["state"] == "DONE"


def test_foreign_stall_is_blocked_with_the_wait_attached(tmp_path, runner, monkeypatch):
    store = _store(tmp_path)
    _task(store, "T-local", "A03")
    _task(store, "T-foreign", "A05", deps=["T-local"],
          executor={"kind": "realm", "target": "machine-1"})  # no executor process ever claims it
    repo = tmp_path / "work"
    repo.mkdir()
    events: list = []
    monkeypatch.setattr(runner, "run_agent_headless", _session)
    args = _args(repo=str(repo), max_parallel=2, max_rounds=10, once=False)
    args.claude_bin = sys.executable
    args.foreign_outbox = str(tmp_path / "outbox")
    args.foreign_poll_s = 0.1
    args.foreign_wait_s = 1
    ctx = SimpleNamespace(correlation_id=CORR, emit=lambda t, p, **k: events.append((t, p)))
    out = runner.run(args, ctx)
    assert out["counts"].get("DONE") == 1 and out["counts"].get("BLOCKED") == 1
    foreign = store.get("T-foreign")
    assert foreign["state"] == "BLOCKED"
    wait = foreign["notes_json"]["foreign_wait"]
    assert wait["state"] == "waiting-on-foreign" and wait["foreign_state"] == "offered"
    assert wait["executor"] == {"kind": "realm", "target": "machine-1"}
    assert "foreign.waiting" in [t for t, _ in events]
    # The abandoned offer is withdrawn: a worker started later never runs it.
    surface = fd.OutboxSurface(tmp_path / "outbox")
    assert surface.claim(wait["dispatch_id"], "late", now=datetime.now(timezone.utc)) is None
