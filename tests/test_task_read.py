"""U12: Task Store read helper — pagination partitions the filtered set, filters
narrow via the existing TaskStore.list surface, bad params are typed E-INPUT,
and reads never mutate the store (opened read-only)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from swarm import task_read
from swarm.errors import SwarmError
from swarm.task_read import list_tasks, main, task_history
from swarm.taskstore import TaskStore


def _seed(tmp_path: Path) -> Path:
    """5 tasks: T-1..T-3 under c-1, T-4..T-5 under c-2; T-4/T-5 moved to VALIDATED."""
    db = tmp_path / "tasks.db"
    with TaskStore(db) as store:
        for tid, corr in [("T-1", "c-1"), ("T-2", "c-1"), ("T-3", "c-1"), ("T-4", "c-2"), ("T-5", "c-2")]:
            store.create(task_id=tid, correlation_id=corr, capability="code.backend", title=tid)
        store.transition("T-4", "VALIDATED")
        store.transition("T-5", "VALIDATED")
    return db


def _ids(page: dict) -> list[str]:
    return [t["task_id"] for t in page["tasks"]]


def test_pagination_pages_partition_all_tasks(tmp_path: Path):
    db = _seed(tmp_path)
    pages = [list_tasks(db, limit=2, offset=o) for o in (0, 2, 4)]
    assert [p["total"] for p in pages] == [5, 5, 5]
    assert [len(p["tasks"]) for p in pages] == [2, 2, 1]
    seen = [tid for p in pages for tid in _ids(p)]
    assert len(seen) == len(set(seen)) == 5  # disjoint, no gap
    # order is TaskStore.list's order (dag_depth, created_at)
    with TaskStore(db, read_only=True) as store:
        assert seen == [t["task_id"] for t in store.list()]
    assert list_tasks(db, limit=2, offset=6) == {"tasks": [], "total": 5, "limit": 2, "offset": 6}


def test_filters_narrow(tmp_path: Path):
    db = _seed(tmp_path)
    assert _ids(list_tasks(db, state="VALIDATED")) == ["T-4", "T-5"]
    assert _ids(list_tasks(db, state="CREATED")) == ["T-1", "T-2", "T-3"]
    assert _ids(list_tasks(db, correlation_id="c-1")) == ["T-1", "T-2", "T-3"]
    both = list_tasks(db, correlation_id="c-2", state="CREATED")
    assert both["tasks"] == [] and both["total"] == 0
    paged = list_tasks(db, correlation_id="c-1", limit=2, offset=2)
    assert _ids(paged) == ["T-3"] and paged["total"] == 3


@pytest.mark.parametrize("kwargs", [
    {"limit": 0}, {"limit": -1}, {"limit": 1001}, {"limit": "two"}, {"limit": 2.5}, {"limit": True},
    {"offset": -1}, {"offset": "x"}, {"offset": 2**63}, {"offset": 10**20},
    {"state": "NOPE"}, {"state": ""}, {"state": 3},
    {"correlation_id": ""}, {"correlation_id": "   "}, {"correlation_id": 3},
])
def test_bad_params_refused_typed(tmp_path: Path, kwargs):
    db = _seed(tmp_path)
    with pytest.raises(SwarmError) as ei:
        list_tasks(db, **kwargs)
    assert str(ei.value).startswith("E-INPUT")


def test_string_params_accepted(tmp_path: Path):
    db = _seed(tmp_path)
    page = list_tasks(db, limit="2", offset="4")
    assert _ids(page) == ["T-5"] and page["limit"] == 2 and page["offset"] == 4


def test_reads_do_not_mutate_store(tmp_path: Path):
    db = _seed(tmp_path)
    before = db.read_bytes()
    list_tasks(db, limit=2)
    task_history(db, "T-4")
    assert db.read_bytes() == before
    assert not Path(f"{db}-wal").exists() and not Path(f"{db}-shm").exists()


def test_history_returns_transitions_and_refuses_unknown_task(tmp_path: Path):
    db = _seed(tmp_path)
    out = task_history(db, "T-4")
    assert out["task_id"] == "T-4"
    assert [h["to_state"] for h in out["history"]] == ["CREATED", "VALIDATED"]
    assert [h["to_state"] for h in task_history(db, "T-1")["history"]] == ["CREATED"]
    with pytest.raises(SwarmError) as ei:
        task_history(db, "T-nope")
    assert str(ei.value).startswith("E-INPUT")
    with pytest.raises(SwarmError) as ei:
        task_history(db, "  ")
    assert str(ei.value).startswith("E-INPUT")


def test_missing_store_is_typed_e_dep(tmp_path: Path):
    with pytest.raises(SwarmError) as ei:
        list_tasks(tmp_path / "absent.db")
    assert str(ei.value).startswith("E-DEP")


def test_cli_list_history_and_typed_error(tmp_path: Path, capsys):
    db = _seed(tmp_path)
    assert main(["--store", str(db), "--limit", "2", "--offset", "4"]) == 0
    assert json.loads(capsys.readouterr().out)["tasks"][0]["task_id"] == "T-5"

    assert main(["--store", str(db), "--task-id", "T-4"]) == 0
    assert json.loads(capsys.readouterr().out)["history"][-1]["to_state"] == "VALIDATED"

    assert main(["--store", str(db), "--limit", "0"]) == 1
    assert json.loads(capsys.readouterr().out)["error"].startswith("E-INPUT")


@pytest.mark.parametrize("kwargs", [
    {"limit": "--5"}, {"limit": "²"}, {"limit": "9" * 5000}, {"offset": "--1"},
    {"offset": "²"}, {"offset": "9" * 5000},
])
def test_malformed_integer_strings_are_typed_e_input(tmp_path: Path, kwargs, capsys):
    db = _seed(tmp_path)
    with pytest.raises(SwarmError) as ei:
        list_tasks(db, **kwargs)
    assert str(ei.value).startswith("E-INPUT")
    # Real CLI forms: separate-token and '=' values starting with '--' are
    # values, not options, and must fail typed E-INPUT (never argparse exit 2).
    assert main(["--store", str(db), "--limit", "--5"]) == 1
    assert json.loads(capsys.readouterr().out)["error"].startswith("E-INPUT")
    assert main(["--store", str(db), "--limit=--5"]) == 1
    assert json.loads(capsys.readouterr().out)["error"].startswith("E-INPUT")
    assert main(["--store", str(db), "--task-id", "--help"]) == 1
    assert json.loads(capsys.readouterr().out)["error"].startswith("E-INPUT")
    assert main(["--store", str(db), "--task-id=--store"]) == 1
    assert json.loads(capsys.readouterr().out)["error"].startswith("E-INPUT")


def test_pagination_partitions_equal_timestamp_rows(tmp_path: Path):
    import sqlite3
    db = _seed(tmp_path)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE tasks SET dag_depth=0, created_at=1.0")
    pages = [list_tasks(db, limit=2, offset=o) for o in (0, 2, 4)]
    seen = [tid for p in pages for tid in _ids(p)]
    assert seen == [f"T-{i}" for i in range(1, 6)]  # task_id tiebreaker, disjoint + complete
    with TaskStore(db, read_only=True) as store:
        assert seen == [t["task_id"] for t in store.list()]


def test_missing_store_error_does_not_leak_path(tmp_path: Path):
    with pytest.raises(SwarmError) as ei:
        list_tasks(tmp_path / "absent.db")
    assert str(ei.value).startswith("E-DEP")
    assert str(tmp_path) not in str(ei.value)


@pytest.mark.parametrize("kwargs", [{"limit": 0}, {"limit": -5}, {"offset": -1}, {"offset": 2**63}, {"limit": 2**63}])
def test_store_list_rejects_bad_limit_offset(tmp_path: Path, kwargs):
    db = _seed(tmp_path)
    with TaskStore(db, read_only=True) as store:
        with pytest.raises(SwarmError) as ei:
            store.list(**kwargs)
    assert str(ei.value).startswith("E-INPUT")


def test_total_and_page_come_from_one_snapshot(tmp_path: Path, monkeypatch):
    db = _seed(tmp_path)
    count = TaskStore.count

    with TaskStore(db) as writer:
        # WAL: the writer can commit while the read transaction is open, so only the snapshot keeps the two reads alike
        assert writer.conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"

        def count_then_write(self, **kwargs):
            total = count(self, **kwargs)
            writer.create(task_id="T-6", correlation_id="c-2", capability="code.backend", title="T-6")
            return total

        monkeypatch.setattr(TaskStore, "count", count_then_write)
        page = list_tasks(db)
        monkeypatch.undo()
        assert page["total"] == 5 and _ids(page) == ["T-1", "T-2", "T-3", "T-4", "T-5"]
        assert list_tasks(db)["total"] == 6  # the write landed; only the running read was shielded from it


@pytest.mark.parametrize("read", [lambda db: list_tasks(db), lambda db: task_history(db, "T-4")], ids=["list", "history"])
def test_a_read_over_its_time_budget_is_typed_e_dep(tmp_path: Path, monkeypatch, read):
    db = _seed(tmp_path)
    monkeypatch.setattr(task_read, "_PROGRESS_OPS", 1)
    monkeypatch.setattr(task_read, "_SCAN_BUDGET_S", -1.0)
    with pytest.raises(SwarmError) as ei:
        read(db)
    assert str(ei.value).startswith("E-DEP") and "time budget" in str(ei.value)


def test_read_snapshot_joins_a_transaction_it_does_not_own(tmp_path: Path):
    db = _seed(tmp_path)
    with TaskStore(db, read_only=True) as store:
        store.conn.execute("BEGIN")
        with task_read._read_snapshot(store):
            assert store.count() == 5
        assert store.conn.in_transaction  # still the caller's to end
        store.conn.execute("ROLLBACK")
        with task_read._read_snapshot(store):
            assert store.conn.in_transaction
        assert not store.conn.in_transaction


@pytest.mark.parametrize("sql", ["UPDATE tasks SET depends_on='{not json' WHERE task_id='T-4'", "ALTER TABLE tasks RENAME TO gone"],
                         ids=["corrupt-cell", "missing-table"])
def test_a_damaged_store_is_typed_e_dep_without_its_path(tmp_path: Path, capsys, sql):
    import sqlite3
    db = _seed(tmp_path)
    conn = sqlite3.connect(db)
    with conn:
        conn.execute(sql)
    conn.close()
    for argv in (["--store", str(db)], ["--store", str(db), "--task-id", "T-4"]):
        assert main(argv) == 1
        error = json.loads(capsys.readouterr().out)["error"]
        assert error.startswith("E-DEP") and str(tmp_path) not in error


@pytest.mark.parametrize("argv", [[], ["--store"], ["--store", "x.db", "--nope"], ["--store", "x.db", "stray"]])
def test_cli_argument_errors_are_typed_e_input(capsys, argv):
    assert main(argv) == 1
    assert json.loads(capsys.readouterr().out)["error"].startswith("E-INPUT")
