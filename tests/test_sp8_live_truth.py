"""SP-8 live-truth: derived live.json, atomic regenerate, cross-project view.

Acceptance coverage (see .planning/phases/SP-8-live-truth/PLAN.md):
- concurrent regenerate() writers + reads never observe torn JSON (writers spawn,
  readers always parse);
- regenerate-from-state round trip (delete live.json → regenerate → byte-consistent);
- cross-project view shows waiting-with-reason + foreign attribution;
- stale labelling when derivation is unavailable; transitions refresh
  live.json via `telemetry.refresh_live` (the frozen SW-1 transition
  write-effect, restored exactly as on origin/main — not a Python-only
  effect); `live_truth` derives on read for `--cross-project`/`swarm_live`
  and `regenerate` is the operator-triggered atomic write.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path


from conftest import run_script
from swarm.clock import FakeClock
from swarm.schema import load_schema, validate


def _seed_store(tmp_path: Path, *, with_waiting: bool = False):
    """One graph (c1): T-run IN_PROGRESS, T-q PLANNED; optionally a foreign-waiting task."""
    from swarm.taskstore import TaskStore

    store = TaskStore(root=tmp_path)
    store.create(task_id="T-run", correlation_id="c1", capability="code.backend", agent_id="a05-backend")
    store.create(task_id="T-q", correlation_id="c1", capability="qa", agent_id="a08-qa")
    for st in ("VALIDATED", "PLANNED", "CLAIMED", "IN_PROGRESS"):
        store.transition("T-run", st)
    for st in ("VALIDATED", "PLANNED"):
        store.transition("T-q", st)
    if with_waiting:
        store.create(
            task_id="T-f",
            correlation_id="c1",
            capability="code.backend",
            agent_id="a05-backend",
            notes={
                "foreign_wait": {
                    "state": "waiting-on-foreign",
                    "foreign_state": "queued-foreign",
                    "dispatch_id": "d1",
                    "executor": {"kind": "substrate-lane", "target": "graph-9"},
                    "claimed_by": "worker-3",
                    "lease_expires_at": 1893456000,
                }
            },
        )
        for st in ("VALIDATED", "PLANNED"):
            store.transition("T-f", st)
    store.create(task_id="T-b", correlation_id="c2", capability="code.backend", agent_id="a05-backend")
    store.create(task_id="T-blocked", correlation_id="c2", capability="qa", agent_id="a08-qa",
                 depends_on=["T-b"])
    for st in ("VALIDATED", "PLANNED", "BLOCKED"):
        store.transition("T-blocked", st)
    return store


def _live_path(tmp_path: Path) -> Path:
    return tmp_path / ".swarm" / "live.json"


# -- derivation + regeneration -------------------------------------------------


def test_derive_is_schema_valid_and_truthful(tmp_path, monkeypatch):
    from swarm import live_truth

    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    store = _seed_store(tmp_path)
    doc, stale, _reason = live_truth.derive_live_truth_or_stale(
        tmp_path, correlation_id="c1", clock=FakeClock()
    )
    assert stale is False
    assert validate(doc, load_schema("swarm.live.v1")) == []
    assert doc["producer"] == "derived" and doc["stale"] is False
    assert {r["task_id"]: r["state"] for r in doc["runs"]} == {"T-run": "running", "T-q": "queued"}
    assert doc["seq"] >= 1
    store.close()


def test_regenerate_writes_canonical_live_json(tmp_path, monkeypatch):
    from swarm import live_truth, telemetry

    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    store = _seed_store(tmp_path)
    assert _live_path(tmp_path).exists()  # seeding transitions refreshed live.json via telemetry.refresh_live
    doc, wrote = live_truth.regenerate(tmp_path, correlation_id="c1", clock=FakeClock())
    assert wrote is True
    on_disk = _live_path(tmp_path).read_bytes()
    assert on_disk == live_truth.canonical_bytes(doc)
    assert telemetry.read_live(tmp_path) is not None
    store.close()


def test_regenerate_round_trip_is_byte_consistent(tmp_path, monkeypatch):
    """Delete live.json → regenerate with the same clock → identical bytes."""
    from swarm import live_truth

    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    store = _seed_store(tmp_path)
    clock = FakeClock(start_wall=1_800_000_000.0)
    _doc1, wrote1 = live_truth.regenerate(tmp_path, correlation_id="c1", clock=clock)
    assert wrote1 is True
    before = _live_path(tmp_path).read_bytes()

    _live_path(tmp_path).unlink()
    assert not _live_path(tmp_path).exists()
    _doc2, wrote2 = live_truth.regenerate(tmp_path, correlation_id="c1", clock=clock)
    assert wrote2 is True
    assert _live_path(tmp_path).read_bytes() == before
    assert json.loads(before)["seq"] == json.loads(_live_path(tmp_path).read_text())["seq"]
    store.close()

def test_transitions_refresh_live_json_via_telemetry(tmp_path, monkeypatch):
    """Frozen SW-1 transition write-effect: transitions refresh live.json.

    The Rust leg declares the same effect, so the Python leg keeps
    origin/main's exact `_notify_committed` (`telemetry.refresh_live`).
    The refreshed document is truthful and schema-valid.
    """
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    from swarm import telemetry
    from swarm.taskstore import TaskStore

    store = TaskStore(root=tmp_path)
    store.create(task_id="T-x", correlation_id="c9", capability="qa", agent_id="a08-qa")
    store.transition("T-x", "VALIDATED")
    assert _live_path(tmp_path).exists()
    seq1 = telemetry.read_live(tmp_path)["seq"]
    store.transition("T-x", "PLANNED")
    doc = telemetry.read_live(tmp_path)
    assert doc is not None and validate(doc, load_schema("swarm.live.v1")) == []
    assert doc["seq"] > seq1
    assert doc["correlation_id"] == "c9"
    store.close()


def test_transitions_refresh_keeps_latest_state_in_live_json(tmp_path, monkeypatch):
    """A refreshed live.json reflects the loop's latest committed state."""
    from swarm import live_truth, telemetry

    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    store = _seed_store(tmp_path)
    doc = telemetry.read_live(tmp_path)
    assert doc is not None and validate(doc, load_schema("swarm.live.v1")) == []
    # Unscoped refresh is scoped to the latest correlation (c2).
    assert {r["task_id"]: r["state"] for r in doc["runs"]} == {"T-b": "waiting_dependency", "T-blocked": "waiting_dependency"}
    seq = doc["seq"]
    store.transition("T-q", "CLAIMED")
    doc2 = telemetry.read_live(tmp_path)
    assert doc2 is not None and doc2["seq"] > seq
    # The same committed state derives on read for c1.
    truth, stale, _ = live_truth.derive_live_truth_or_stale(tmp_path, correlation_id="c1", clock=FakeClock())
    assert stale is False
    assert {r["task_id"]: r["state"] for r in truth["runs"]} == {"T-run": "running", "T-q": "starting"}  # CLAIMED maps to starting
    store.close()




def test_derive_on_read_shows_latest_state(tmp_path, monkeypatch):
    """Derive-on-read reflects the latest state (with a refresh-written file present)."""
    from swarm import live_truth
    from swarm.taskstore import TaskStore

    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    store = TaskStore(root=tmp_path)
    store.create(task_id="T-x", correlation_id="c9", capability="qa", agent_id="a08-qa")
    store.transition("T-x", "VALIDATED")
    doc, stale, _ = live_truth.derive_live_truth_or_stale(tmp_path, correlation_id="c9", clock=FakeClock())
    assert stale is False and validate(doc, load_schema("swarm.live.v1")) == []
    seq1 = doc["seq"]
    store.transition("T-x", "PLANNED")
    assert _live_path(tmp_path).exists()  # the frozen transition refresh wrote it
    _live_path(tmp_path).unlink()  # force the derive path: prove derivation alone is truthful
    doc2, source, stale2 = live_truth.read_truth(tmp_path, correlation_id="c9", clock=FakeClock())
    assert source == "task-store" and stale2 is False
    assert doc2["seq"] > seq1  # seq grows with the loop's real progress
    assert not _live_path(tmp_path).exists()  # the read above was pure
    store.close()


def test_read_paths_are_pure_no_writes(tmp_path, monkeypatch):
    """derive / read_truth / cross_project_view never create or rewrite live.json."""
    from swarm import live_truth

    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    store = _seed_store(tmp_path)
    before = _live_path(tmp_path).read_bytes()
    live_truth.derive_live_truth_or_stale(tmp_path, correlation_id="c1", clock=FakeClock())
    _d, source, stale = live_truth.read_truth(tmp_path, clock=FakeClock())
    assert source == "live.json" and stale is False  # the fresh refresh-written file is read, not derived
    _d2, source2, stale2 = live_truth.read_truth(tmp_path, correlation_id="c1", clock=FakeClock())
    assert source2 == "task-store" and stale2 is False  # the file is c2-scoped: c1 derives on read
    live_truth.cross_project_view(tmp_path, clock=FakeClock())
    assert _live_path(tmp_path).read_bytes() == before  # no read rewrote it
    _live_path(tmp_path).unlink()
    live_truth.derive_live_truth_or_stale(tmp_path, correlation_id="c1", clock=FakeClock())
    live_truth.read_truth(tmp_path, correlation_id="c1", clock=FakeClock())
    live_truth.cross_project_view(tmp_path, clock=FakeClock())
    assert not _live_path(tmp_path).exists()  # and no read created one
    store.close()


# -- torn reads -----------------------------------------------------------------


def test_concurrent_writers_and_readers_never_observe_torn_json(tmp_path, monkeypatch):
    """Spawn writers regenerating live.json while readers parse every read.

    Every observed file must parse as complete JSON (atomic rename), be
    schema-valid, and carry a monotonic-consistent seq for its state.
    Writers use the operator-triggered `regenerate` API.
    """
    from swarm import live_truth

    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    store = _seed_store(tmp_path)
    clock = FakeClock(start_wall=1_800_000_000.0)
    live_truth.regenerate(tmp_path, correlation_id="c1", clock=clock)

    errors: list[str] = []
    stop = threading.Event()

    def writer() -> None:
        try:
            for _ in range(30):
                live_truth.regenerate(tmp_path, correlation_id="c1", clock=clock)
        except Exception as exc:  # noqa: BLE001 - writer failures are test failures
            errors.append(f"writer: {type(exc).__name__}: {exc}")

    def reader() -> None:
        while not stop.is_set():
            try:
                raw = _live_path(tmp_path).read_bytes()
                doc = json.loads(raw)
                assert isinstance(doc, dict) and doc["schema"] == "swarm.live.v1"
                assert validate(doc, load_schema("swarm.live.v1")) == []
            except FileNotFoundError:
                continue
            except Exception as exc:  # noqa: BLE001 - any torn read lands here
                errors.append(f"reader: {type(exc).__name__}: {exc}")
                return

    writers = [threading.Thread(target=writer) for _ in range(3)]
    readers = [threading.Thread(target=reader) for _ in range(3)]
    for t in readers + writers:
        t.start()
    for t in writers:
        t.join(timeout=30)
    stop.set()
    for t in readers:
        t.join(timeout=30)
    assert errors == []
    json.loads(_live_path(tmp_path).read_text())  # final file parses
    store.close()


def test_concurrent_transitions_refresh_live_json_and_derive_parseable(tmp_path, monkeypatch):
    """Concurrent TaskStore transitions refresh live.json; derive-on-read stays parseable."""
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    from swarm import live_truth
    from swarm.taskstore import TaskStore

    errors: list[str] = []

    def worker(n: int) -> None:
        try:
            store = TaskStore(root=tmp_path)
            store.create(task_id=f"T-{n}", correlation_id="conc", capability="qa", agent_id="a08-qa")
            store.transition(f"T-{n}", "VALIDATED")
            store.transition(f"T-{n}", "PLANNED")
            store.close()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert errors == []
    parsed = json.loads(_live_path(tmp_path).read_text())
    assert parsed["schema"] == "swarm.live.v1"  # the refresh-written file parses as complete JSON
    doc, stale, _ = live_truth.derive_live_truth_or_stale(tmp_path, correlation_id="conc", clock=FakeClock())
    assert stale is False and validate(doc, load_schema("swarm.live.v1")) == []
    assert {r["task_id"] for r in doc["runs"]} == {f"T-{n}" for n in range(6)}


# -- stale ----------------------------------------------------------------------


def test_missing_store_yields_stale_labelled_doc(tmp_path, monkeypatch):
    from swarm import live_truth

    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    doc, stale, reason = live_truth.derive_live_truth_or_stale(
        tmp_path, clock=FakeClock(start_wall=1_800_000_000.0)
    )
    assert stale is True and reason
    assert doc["stale"] is True and doc["stale_reason"] == f"FileNotFoundError: {reason}"
    assert doc["stale_at"] == 1_800_000_000.0
    assert doc["runs"] == [] and doc["swarm"]["state"] == "idle"
    assert validate(doc, load_schema("swarm.live.v1")) == []

    doc2, source, stale2 = live_truth.read_truth(tmp_path)
    assert source == "stale" and stale2 is True and doc2["stale"] is True

    _doc3, wrote = live_truth.regenerate(tmp_path, clock=FakeClock())
    assert wrote is False  # nothing to derive from: no file is written as if live
    assert not _live_path(tmp_path).exists()


def test_regenerate_live_alias_is_the_operator_write(tmp_path, monkeypatch):
    """Back-compat: `regenerate_live` is the same operator-triggered `regenerate`."""
    from swarm import live_truth

    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    store = _seed_store(tmp_path)
    assert live_truth.regenerate_live is live_truth.regenerate
    _doc, wrote = live_truth.regenerate_live(tmp_path, correlation_id="c1", clock=FakeClock())
    assert wrote is True and _live_path(tmp_path).exists()
    store.close()


def test_stale_doc_is_never_presented_as_live_by_swarm_live(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    r = run_script("swarm_live.py", "--root", str(tmp_path), "--json",
                   env={"SWARM_DIR": str(tmp_path / ".swarm")})
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["source"] == "stale"
    assert out["live"]["stale"] is True
    assert validate(out["live"], load_schema("swarm.live.v1")) == []


# -- cross-project ---------------------------------------------------------------


def test_cross_project_view_shows_waiting_with_reason_and_foreign_attribution(tmp_path, monkeypatch):
    from swarm import live_truth

    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    store = _seed_store(tmp_path, with_waiting=True)
    view = live_truth.cross_project_view(tmp_path, clock=FakeClock(start_wall=1_800_000_000.0))
    assert view["stale"] is False and view["status"] == "ok"
    graphs = {g["correlation_id"]: g for g in view["graphs"]}
    assert set(graphs) == {"c1", "c2"}

    c1 = graphs["c1"]
    assert c1["running"] == ["T-run"]
    assert len(c1["waiting"]) == 1
    w = c1["waiting"][0]
    assert w["task_id"] == "T-f" and w["kind"] == "foreign"
    assert w["project"] == "substrate-lane" and w["foreign_state"] == "queued-foreign"
    assert c1["foreign"] == [
        {"task_id": "T-f", "kind": "foreign", "project": "substrate-lane", "foreign_state": "queued-foreign"}
    ]
    assert "fabric" in c1  # fabric verdict (absent without substrate, never fatal)

    c2 = graphs["c2"]
    assert c2["blocked"] == [{"task_id": "T-blocked", "state": "BLOCKED", "unmet_deps": ["T-b"]}]
    assert "graph c1" in view["summary"] and "graph c2" in view["summary"]  # human view names graphs
    store.close()


def test_cross_project_view_without_store_is_stale_and_empty(tmp_path, monkeypatch):
    from swarm import live_truth

    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    view = live_truth.cross_project_view(tmp_path, clock=FakeClock())
    assert view["stale"] is True and view["graphs"] == [] and view["status"] == "ok"


def test_orch_status_cross_project_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    store = _seed_store(tmp_path, with_waiting=True)
    store.close()
    r = run_script("orch_status.py", "--root", str(tmp_path), "--cross-project", "--json",
                   env={"SWARM_DIR": str(tmp_path / ".swarm")})
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["stale"] is False
    graphs = {g["correlation_id"]: g for g in out["graphs"]}
    assert graphs["c1"]["running"] == ["T-run"]
    assert graphs["c1"]["waiting"][0]["foreign_state"] == "queued-foreign"
    assert "graph c1" in out["summary"]


def test_orch_status_and_swarm_live_converge_on_derived_state(tmp_path, monkeypatch):
    """Scoped convergence: the default wire stays byte-stable (no live keys);
    the opt-in --cross-project surface and swarm_live carry the derived view."""
    monkeypatch.setenv("SWARM_DIR", str(tmp_path / ".swarm"))
    store = _seed_store(tmp_path)
    store.close()
    live = _live_path(tmp_path)
    assert live.exists()  # transitions refreshed live.json (frozen SW-1 effect); readers derive on read

    r1 = run_script("orch_status.py", "--root", str(tmp_path), "--correlation-id", "c1", "--json",
                    env={"SWARM_DIR": str(tmp_path / ".swarm")})
    assert r1.returncode == 0, r1.stderr
    status = json.loads(r1.stdout)
    # Parity law (SW-1): the default wire carries no live/live_stale keys and
    # equals the control dict (the frozen origin/main key set) exactly.
    assert "live" not in status and "live_stale" not in status
    control_keys = {"agent", "script", "status", "correlation_id", "tasks", "counts", "escalated",
                    "complete", "events", "capabilities", "presence", "db", "swarm_dir", "summary"}
    assert set(status) == control_keys
    assert {r["task_id"]: r["state"] for r in status["tasks"]} == {"T-run": "IN_PROGRESS", "T-q": "PLANNED"}

    r1b = run_script("orch_status.py", "--root", str(tmp_path), "--cross-project", "--json",
                     env={"SWARM_DIR": str(tmp_path / ".swarm")})
    assert r1b.returncode == 0, r1b.stderr
    cross = json.loads(r1b.stdout)
    assert cross["stale"] is False
    graphs = {g["correlation_id"]: g for g in cross["graphs"]}
    assert graphs["c1"]["running"] == ["T-run"]
    assert graphs["c2"]["blocked"] == [{"task_id": "T-blocked", "state": "BLOCKED", "unmet_deps": ["T-b"]}]

    r2 = run_script("swarm_live.py", "--root", str(tmp_path), "--correlation-id", "c1", "--json",
                    env={"SWARM_DIR": str(tmp_path / ".swarm")})
    assert r2.returncode == 0, r2.stderr
    out = json.loads(r2.stdout)
    # The refresh-written file is scoped to the latest correlation (c2), so the
    # c1 read derives from the store; both carry the same truthful runs.
    assert out["source"] == "task-store"
    assert {r["task_id"]: r["state"] for r in out["live"]["runs"]} == {"T-run": "running", "T-q": "queued"}
