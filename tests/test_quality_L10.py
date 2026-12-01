"""Quality lane L10 (Task Store): proving tests for the verified Tier A fixes in swarm/taskstore.py and swarm/verdicts.py."""
from __future__ import annotations

from pathlib import Path

import pytest

from swarm.taskstore import TaskStore
from swarm.verdicts import check_per_target_keys, gate_risk_class


def _seed(path: Path, *tasks: tuple[str, dict]) -> None:
    store = TaskStore(path)
    try:
        for task_id, kw in tasks:
            store.create(task_id=task_id, correlation_id="c-1", capability="code.backend", **kw)
    finally:
        store.close()


def _seed_root(root: Path, *tasks: tuple[str, dict]) -> None:
    """Seed the store at the path the gate helpers open for `root` (the --root state dir)."""
    store = TaskStore(root=root)
    try:
        for task_id, kw in tasks:
            store.create(task_id=task_id, correlation_id="c-1", capability="code.backend", **kw)
    finally:
        store.close()


# P1-11: add_artifact's read-modify-write of outputs runs under the write lock (inside transaction()).
def test_add_artifact_updates_outputs_inside_a_transaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(tmp_path / "tasks.db", ("T-a", {}))
    store = TaskStore(tmp_path / "tasks.db")
    try:
        depths: list[int] = []
        real_update = store.update

        def recording_update(task_id: str, **fields: object):
            depths.append(store._tx_depth)
            return real_update(task_id, **fields)

        monkeypatch.setattr(store, "update", recording_update)
        store.add_artifact("T-a", kind="file", uri="u-1")
        assert depths == [1]
        assert [o["uri"] for o in store.get("T-a")["outputs"]] == ["u-1"]
    finally:
        store.close()


# P1-17: the gate-script read helpers close the connection they open.
def test_gate_risk_class_closes_the_store_it_opens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_root(tmp_path, ("T-g", {"risk_class": "medium", "notes": {"gate": "review"}}))
    closed: list[Path] = []
    real_close = TaskStore.close

    def tracking_close(self: TaskStore) -> None:
        closed.append(self.path)
        real_close(self)

    monkeypatch.setattr(TaskStore, "close", tracking_close)
    assert gate_risk_class("T-g", root=tmp_path) == "medium"
    assert len(closed) == 1


def test_check_per_target_keys_closes_the_store_it_opens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_root(tmp_path, ("T-t", {}), ("T-g", {"notes": {"gate": "review", "gate_for": ["T-t"]}}))
    closed: list[Path] = []
    real_close = TaskStore.close

    def tracking_close(self: TaskStore) -> None:
        closed.append(self.path)
        real_close(self)

    monkeypatch.setattr(TaskStore, "close", tracking_close)
    check_per_target_keys({"T-t": []}, "T-g", tmp_path)
    assert len(closed) == 1
