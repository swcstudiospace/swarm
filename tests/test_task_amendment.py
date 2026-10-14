"""Atomic task amendment: pins, dependencies, acceptance, rollback and policy."""
import hashlib
import json
import os
import threading
from pathlib import Path

import pytest

from conftest import run_script
from swarm.errors import ErrorCode, SwarmError
from swarm.taskstore import TaskStore


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _store(tmp_path: Path) -> TaskStore:
    return TaskStore(path=tmp_path / "tasks.db")


def _plan(store: TaskStore, tid: str, corr: str, *, depends_on=None, acceptance=None, notes=None) -> dict:
    store.create(task_id=tid, correlation_id=corr, capability="code.backend", title=tid, agent_id="A05",
                 depends_on=depends_on or [], acceptance=acceptance or ["original"],
                 risk_class="medium", notes={"pattern": "feature", "gates": ["review"], **(notes or {})})
    store.transition(tid, "VALIDATED", reason="validated")
    store.transition(tid, "PLANNED", reason="planned")
    return store.get(tid)


def _pin_file(root: Path, rel: str, body: bytes) -> dict:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return {"kind": "contract", "uri": rel, "version": "1", "digest": _sha(body)}


def _change(tid: str, **kw) -> dict:
    return {"task_id": tid, "pin_inputs": kw.get("pin_inputs", []),
            "add_dependencies": kw.get("add_dependencies", []),
            "add_acceptance": kw.get("add_acceptance", [])}


def _amend(store, corr, changes, root, reason="pin the contract"):
    return store.amend(corr, reason, changes, root=root)


def test_appends_pin_dependency_and_acceptance_without_touching_history(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    pin = _pin_file(root, "docs/contract.md", b"contract-v1")
    store = _store(tmp_path)
    corr = "corr-amend-1"
    _plan(store, "T-a", corr, acceptance=["keep-me"])
    _plan(store, "T-b", corr)
    before = store.get("T-a")
    history = store.history("T-a")
    result = _amend(store, corr, [_change("T-a", pin_inputs=[pin], add_dependencies=["T-b"],
                                          add_acceptance=["also-this"])], root)
    task = store.get("T-a")
    assert result["idempotent"] is False
    assert task["state"] == before["state"] == "PLANNED"
    assert task["attempt"] == before["attempt"]
    assert task["agent_id"] == "A05" and task["capability"] == "code.backend"
    assert task["risk_class"] == "medium" and task["budget"] == before["budget"]
    assert task["outputs"] == before["outputs"] == []
    assert task["notes_json"]["gates"] == ["review"]
    assert task["acceptance"] == ["keep-me", "also-this"]
    assert task["depends_on"] == ["T-b"]
    assert task["inputs"] == [pin]
    assert store.history("T-a") == history
    audit = task["notes_json"]["amendments"]
    assert audit[-1]["reason"] == "pin the contract"
    assert audit[-1]["before"] == {"inputs": [], "depends_on": [], "acceptance": ["keep-me"]}
    assert audit[-1]["after"] == {"inputs": [pin], "depends_on": ["T-b"], "acceptance": ["keep-me", "also-this"]}
    assert "state" not in audit[-1]


def test_idempotent_repeat_does_not_duplicate_edges_or_audit(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    pin = _pin_file(root, "docs/contract.md", b"contract-v1")
    store = _store(tmp_path)
    corr = "corr-amend-2"
    _plan(store, "T-a", corr)
    _plan(store, "T-b", corr)
    changes = [_change("T-a", pin_inputs=[pin, dict(pin)], add_dependencies=["T-b"], add_acceptance=["c"])]
    _amend(store, corr, changes, root)
    again = _amend(store, corr, changes, root)
    task = store.get("T-a")
    assert again["idempotent"] is True
    assert task["depends_on"] == ["T-b"]
    assert task["acceptance"] == ["original", "c"]
    assert task["inputs"] == [pin]
    assert len(task["notes_json"]["amendments"]) == 1


def test_rollback_when_a_later_change_is_invalid(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    store = _store(tmp_path)
    corr = "corr-amend-3"
    _plan(store, "T-a", corr)
    _plan(store, "T-b", corr, depends_on=["T-a"])
    with pytest.raises(SwarmError) as caught:
        _amend(store, corr, [
            _change("T-b", add_acceptance=["new"]),
            _change("T-a", add_dependencies=["T-b"]),
        ], root)
    assert caught.value.code is ErrorCode.E_CONTRACT
    assert store.get("T-b")["acceptance"] == ["original"]
    assert store.get("T-a")["depends_on"] == []
    assert "amendments" not in store.get("T-b")["notes_json"]


def test_rejects_cycle_self_cross_correlation_and_terminal_dependency(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    store = _store(tmp_path)
    corr = "corr-amend-4"
    other = "corr-other"
    _plan(store, "T-a", corr)
    _plan(store, "T-b", corr, depends_on=["T-a"])
    _plan(store, "T-foreign", other)
    _plan(store, "T-dead", corr)
    store.transition("T-dead", "CANCELLED", reason="dropped")
    with pytest.raises(SwarmError, match="dependency cycle"):
        _amend(store, corr, [_change("T-a", add_dependencies=["T-b"])], root)
    with pytest.raises(SwarmError, match="self dependency"):
        _amend(store, corr, [_change("T-a", add_dependencies=["T-a"])], root)
    with pytest.raises(SwarmError, match="unknown dependency"):
        _amend(store, corr, [_change("T-a", add_dependencies=["T-foreign"])], root)
    with pytest.raises(SwarmError, match="terminal dependency"):
        _amend(store, corr, [_change("T-a", add_dependencies=["T-dead"])], root)
    assert store.get("T-a")["depends_on"] == []


def test_rejects_leased_and_terminal_targets(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    store = _store(tmp_path)
    corr = "corr-amend-5"
    _plan(store, "T-held", corr)
    store.set_notes("T-held", lease={"state": "held", "lease_id": "L1"})
    _plan(store, "T-claimed", corr)
    store.transition("T-claimed", "CLAIMED", reason="lease")
    _plan(store, "T-done", corr)
    store.transition("T-done", "CLAIMED", reason="lease")
    store.transition("T-done", "IN_PROGRESS", reason="work")
    store.transition("T-done", "IN_REVIEW", reason="review")
    for tid in ("T-held", "T-claimed", "T-done"):
        before = store.get(tid)
        with pytest.raises(SwarmError, match="not an unleased amendable task"):
            _amend(store, corr, [_change(tid, add_acceptance=["nope"])], root)
        assert store.get(tid)["acceptance"] == before["acceptance"]
        assert store.get(tid)["state"] == before["state"]


def test_pin_digest_traversal_symlink_and_private_ref(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    body = b"visible-contract"
    pin = _pin_file(root, "docs/contract.md", body)
    outside = tmp_path / "outside.md"
    outside.write_bytes(b"secret-bytes")
    link = root / "docs" / "alias.md"
    link.symlink_to(outside)
    private = root / ".swarm"
    private.mkdir()
    (private / "note.md").write_bytes(b"nope")
    store = _store(tmp_path)
    corr = "corr-amend-6"
    _plan(store, "T-a", corr)
    stale = dict(pin, digest="sha256:" + "ab" * 32)
    sentinel = stale["digest"]
    with pytest.raises(SwarmError, match="pin digest mismatch") as caught:
        _amend(store, corr, [_change("T-a", pin_inputs=[stale])], root)
    assert sentinel not in str(caught.value)
    assert "docs/contract.md" not in str(caught.value)
    for bad in ("../outside.md", "docs/alias.md", ".swarm/note.md", "/etc/passwd", "docs/../../outside.md"):
        forged = {"kind": "contract", "uri": bad, "version": "1", "digest": _sha(b"secret-bytes")}
        with pytest.raises(SwarmError, match="pin rejected") as caught:
            _amend(store, corr, [_change("T-a", pin_inputs=[forged])], root)
        assert bad not in str(caught.value)
        assert "secret-bytes" not in str(caught.value)
    conflict = dict(pin, version="2")
    _amend(store, corr, [_change("T-a", pin_inputs=[pin])], root)
    with pytest.raises(SwarmError, match="pin conflict"):
        _amend(store, corr, [_change("T-a", pin_inputs=[conflict])], root)
    assert store.get("T-a")["inputs"] == [pin]


def test_concurrent_claim_prevents_partial_apply(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    store = _store(tmp_path)
    corr = "corr-amend-7"
    _plan(store, "T-a", corr)
    _plan(store, "T-b", corr)
    box = {}

    def attempt():
        other = TaskStore(path=store.path)
        try:
            other.amend(corr, "race", [_change("T-a", add_dependencies=["T-b"], add_acceptance=["raced"])], root=root)
            box["ok"] = True
        except SwarmError as exc:
            box["error"] = exc.code
        finally:
            other.conn.close()

    with store.transaction():
        thread = threading.Thread(target=attempt)
        thread.start()
        thread.join(0.2)
        store.conn.execute("UPDATE tasks SET state=? WHERE task_id=?", ("CLAIMED", "T-a"))
    thread.join(5)
    assert box.get("ok") is not True
    assert box.get("error") is ErrorCode.E_POLICY
    assert store.get("T-a")["depends_on"] == []
    assert store.get("T-a")["acceptance"] == ["original"]
    assert store.get("T-a")["state"] == "CLAIMED"


def test_script_publishes_snapshot_and_refuses_child_and_dry_run(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    pin = _pin_file(root, "docs/contract.md", b"contract-v1")
    swarm = tmp_path / ".swarm"
    monkeypatch.setenv("SWARM_DIR", str(swarm))
    store = TaskStore(root=root)
    corr = "corramend8"
    _plan(store, "Ta", corr)
    _plan(store, "Tb", corr)
    payload = json.dumps({"changes": [_change("Ta", pin_inputs=[pin], add_dependencies=["Tb"],
                                              add_acceptance=["ship-it"])]})
    env = {"SWARM_DIR": str(swarm)}
    dry = run_script("orch_amend.py", "--root", str(root), "--correlation-id", corr, "--reason", "x",
                     "--changes-json", payload, "--dry-run", "--json", env=env)
    assert dry.returncode == 2 and json.loads(dry.stdout)["error"]["code"] == "E-POLICY"
    child = run_script("orch_amend.py", "--root", str(root), "--correlation-id", corr, "--reason", "x",
                       "--changes-json", payload, "--json", env={**env, "SWARM_CHILD": "1"})
    assert child.returncode == 2 and json.loads(child.stdout)["error"]["code"] == "E-POLICY"
    assert store.get("Ta")["inputs"] == []
    ok = run_script("orch_amend.py", "--root", str(root), "--correlation-id", corr, "--reason", "pin contract",
                    "--changes-json", payload, "--json", env=env)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    body = json.loads(ok.stdout)
    assert body["idempotent"] is False
    assert body["identities"][0]["state"] == "PLANNED"
    assert body["execution_assignment_verified"] is True
    assert body["execution_assignment"]["type"] == "task.assign"
    snapshot = json.loads((swarm / "plans" / f"{corr}.json").read_text())
    amended = next(t for t in snapshot["tasks"] if t["task_id"] == "Ta")
    assert amended["inputs"] == [pin]
    assert amended["depends_on"] == ["Tb"]
    assert amended["state"] == "PLANNED"
