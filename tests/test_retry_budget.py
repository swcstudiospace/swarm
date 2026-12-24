"""U9: RETRY-edge budget metadata, enforcement, exhaustion, per-attempt metrics."""
from __future__ import annotations

import pytest

from swarm.errors import ErrorCode, SwarmError
from swarm.taskstore import (
    RETRY_EDGES,
    RETRY_EXHAUSTION_STATE,
    TaskState,
    retry_backoff_s,
    retry_budget_for,
)


def _store(tmp_path, **kw):
    from swarm.taskstore import TaskStore

    return TaskStore(tmp_path / "tasks.db", **kw)


def _planned(store, tid, **kw):
    store.create(task_id=tid, correlation_id="c", capability="code.backend", **kw)
    store.transition(tid, "VALIDATED")
    store.transition(tid, "PLANNED")
    return tid


def _assert_contract(fn):
    with pytest.raises(SwarmError) as exc:
        fn()
    assert exc.value.code is ErrorCode.E_CONTRACT


def test_retry_edges_pinned_from_legal_transitions():
    from swarm.taskstore import LEGAL_TRANSITIONS

    assert RETRY_EXHAUSTION_STATE is TaskState.ESCALATED
    for frm in (TaskState.CLAIMED, TaskState.IN_PROGRESS, TaskState.FAILED):
        assert (frm, TaskState.RETRY) in RETRY_EDGES
        assert TaskState.RETRY in LEGAL_TRANSITIONS[frm]
    # Re-dispatch exits and every non-RETRY target are not budget edges.
    assert (TaskState.RETRY, TaskState.CLAIMED) not in RETRY_EDGES
    assert (TaskState.IN_REVIEW, TaskState.CHANGES_REQUESTED) not in RETRY_EDGES


def test_budget_defaults_reuse_retry_primitives():
    budget = retry_budget_for((TaskState.CLAIMED, TaskState.RETRY), task_max_attempts=3)
    assert budget == {"max_attempts": 3, "base_s": 0.1, "cap_s": 5.0, "jitter": 0.25}
    # Task row budget wins when no override names the edge.
    assert retry_budget_for((TaskState.FAILED, TaskState.RETRY), task_max_attempts=5)["max_attempts"] == 5
    # Overrides merge over the defaults, per edge only.
    over = retry_budget_for((TaskState.FAILED, TaskState.RETRY), task_max_attempts=3,
                            overrides={(TaskState.FAILED, TaskState.RETRY): {"max_attempts": 1, "jitter": 0.0}})
    assert over == {"max_attempts": 1, "base_s": 0.1, "cap_s": 5.0, "jitter": 0.0}
    assert retry_budget_for((TaskState.CLAIMED, TaskState.RETRY), task_max_attempts=3,
                            overrides={(TaskState.FAILED, TaskState.RETRY): {"max_attempts": 1}})["max_attempts"] == 3


def test_backoff_s_delegates_to_swarm_retry_shape():
    budget = retry_budget_for((TaskState.CLAIMED, TaskState.RETRY), task_max_attempts=3,
                              overrides={(TaskState.CLAIMED, TaskState.RETRY): {"jitter": 0.0}})
    # Deterministic (jitter 0) exponential shape identical to swarm.retry.backoff_s.
    assert retry_backoff_s(budget, 1) == 0.1
    assert retry_backoff_s(budget, 2) == 0.2
    assert retry_backoff_s(budget, 3) == 0.4
    assert retry_backoff_s(budget, 99) == 5.0  # capped


def test_unknown_edge_and_bad_config_are_loud():
    _assert_contract(lambda: retry_budget_for((TaskState.DONE, TaskState.RETRY)))
    _assert_contract(lambda: retry_budget_for((TaskState.RETRY, TaskState.CLAIMED)))
    _assert_contract(lambda: retry_budget_for(("bogus", "RETRY")))
    for bad in ({"max_attempts": 0}, {"max_attempts": True}, {"max_attempts": 1.5},
                {"base_s": 0}, {"cap_s": -1.0}, {"jitter": 1.5}, {"jitter": -0.1},
                {"unknown_field": 1}, {"base_s": float("inf")}):
        _assert_contract(lambda bad=bad: retry_budget_for(
            (TaskState.CLAIMED, TaskState.RETRY),
            overrides={(TaskState.CLAIMED, TaskState.RETRY): bad}))
    _assert_contract(lambda: retry_budget_for(
        (TaskState.CLAIMED, TaskState.RETRY),
        overrides={(TaskState.DONE, TaskState.RETRY): {"max_attempts": 1}}))


def test_store_rejects_unknown_retry_budget_at_construction(tmp_path):
    _assert_contract(lambda: _store(tmp_path, retry_budgets={(TaskState.DONE, TaskState.RETRY): {"max_attempts": 1}}))
    _assert_contract(lambda: _store(tmp_path, retry_budgets={(TaskState.CLAIMED, TaskState.RETRY): {"jitter": 2}}))


def test_under_budget_retries_pass_and_metrics_increment(tmp_path):
    store = _store(tmp_path)
    tid = _planned(store, "T1")
    store.transition(tid, "CLAIMED")
    store.transition(tid, "RETRY")
    assert store.get(tid)["state"] == "RETRY"
    store.transition(tid, "CLAIMED")  # attempt 2
    store.transition(tid, "IN_PROGRESS")
    store.transition(tid, "RETRY")  # first use of the IN_PROGRESS edge
    assert store.get(tid)["state"] == "RETRY"

    per_task = store.retry_metrics(tid)
    assert per_task["attempts_by_edge"] == {
        "CLAIMED->RETRY": 1, "IN_PROGRESS->RETRY": 1, "FAILED->RETRY": 0}
    assert per_task["exhausted"] == 0
    assert store.retry_metrics()["attempts_by_edge"] == per_task["attempts_by_edge"]


def test_exhaustion_escalates_with_typed_reason(tmp_path):
    store = _store(tmp_path, retry_budgets={(TaskState.FAILED, TaskState.RETRY): {"max_attempts": 1}})
    tid = _planned(store, "T1")
    store.transition(tid, "FAILED")
    store.transition(tid, "RETRY")  # 1st FAILED->RETRY: within budget
    assert store.get(tid)["state"] == "RETRY"
    store.transition(tid, "PLANNED")
    store.transition(tid, "FAILED")
    row = store.transition(tid, "RETRY")  # 2nd: budget exhausted
    assert row["state"] == "ESCALATED"
    reasons = [h["reason"] for h in store.history(tid)]
    assert any("retry budget exhausted" in r for r in reasons)
    metrics = store.retry_metrics(tid)
    assert metrics["attempts_by_edge"]["FAILED->RETRY"] == 2
    assert metrics["exhausted"] == 1
    # ESCALATED cannot re-enter RETRY: the budget cannot be bypassed from the rest state.
    _assert_contract(lambda: store.transition(tid, "RETRY"))


def test_default_edge_budget_follows_task_max_attempts(tmp_path):
    store = _store(tmp_path)
    tid = _planned(store, "T1", max_attempts=1)
    store.transition(tid, "FAILED")
    store.transition(tid, "RETRY")
    assert store.get(tid)["state"] == "RETRY"
    store.transition(tid, "PLANNED")
    store.transition(tid, "FAILED")
    assert store.transition(tid, "RETRY")["state"] == "ESCALATED"


def test_per_edge_budgets_are_independent(tmp_path):
    budgets = {
        (TaskState.CLAIMED, TaskState.RETRY): {"max_attempts": 1},
        (TaskState.IN_PROGRESS, TaskState.RETRY): {"max_attempts": 3},
    }
    store = _store(tmp_path, retry_budgets=budgets)
    tid = _planned(store, "T1")
    store.transition(tid, "CLAIMED")
    store.transition(tid, "RETRY")  # CLAIMED edge: 1st of 1, ok
    store.transition(tid, "CLAIMED")  # attempt 2
    store.transition(tid, "IN_PROGRESS")
    store.transition(tid, "RETRY")  # IN_PROGRESS edge: 1st of its own budget, ok
    assert store.get(tid)["state"] == "RETRY"
    metrics = store.retry_metrics(tid)
    assert metrics["attempts_by_edge"] == {
        "CLAIMED->RETRY": 1, "IN_PROGRESS->RETRY": 1, "FAILED->RETRY": 0}
    assert metrics["exhausted"] == 0


def test_exhaustion_refuses_when_retry_escalated_not_legal(tmp_path, monkeypatch):
    import swarm.taskstore as ts

    store = _store(tmp_path, retry_budgets={(TaskState.FAILED, TaskState.RETRY): {"max_attempts": 1}})
    tid = _planned(store, "T1")
    store.transition(tid, "FAILED")
    store.transition(tid, "RETRY")
    store.transition(tid, "PLANNED")
    store.transition(tid, "FAILED")
    legal = {k: set(v) for k, v in ts.LEGAL_TRANSITIONS.items()}
    legal[TaskState.RETRY].discard(TaskState.ESCALATED)
    monkeypatch.setattr(ts, "LEGAL_TRANSITIONS", legal)
    _assert_contract(lambda: store.transition(tid, "RETRY"))
    assert store.get(tid)["state"] == "FAILED"


def test_retry_window_resets_on_progress_and_default_caps_total(tmp_path):
    store = _store(tmp_path, retry_budgets={(TaskState.IN_PROGRESS, TaskState.RETRY): {"max_attempts": 1}},
                   )
    tid = _planned(store, "T1", max_attempts=5)
    store.transition(tid, "CLAIMED")
    store.transition(tid, "IN_PROGRESS")
    store.transition(tid, "RETRY")
    store.transition(tid, "CLAIMED")
    store.transition(tid, "IN_PROGRESS")
    store.transition(tid, "IN_REVIEW")  # progress resets the window
    store.transition(tid, "CHANGES_REQUESTED")
    store.transition(tid, "IN_PROGRESS")
    store.transition(tid, "RETRY")  # fresh window: allowed despite prior IN_PROGRESS attempt
    assert store.get(tid)["state"] == "RETRY"
    # Default (no per-edge override): total across edges caps at task max_attempts.
    tid2 = _planned(store, "T2", max_attempts=1)
    store.transition(tid2, "CLAIMED")
    store.transition(tid2, "RETRY")
    store.transition(tid2, "PLANNED")
    store.transition(tid2, "FAILED")
    assert store.transition(tid2, "RETRY")["state"] == "ESCALATED"


def test_metrics_ignore_spoofed_reason_and_backoff_validation(tmp_path):
    store = _store(tmp_path)
    tid = _planned(store, "T1")
    store.transition(tid, "FAILED")
    store.transition(tid, "RETRY")
    store.transition(tid, "ESCALATED", reason="Retry Budget Exhausted spoofed")
    assert store.retry_metrics(tid)["exhausted"] == 0
    budget = retry_budget_for((TaskState.CLAIMED, TaskState.RETRY), task_max_attempts=3)
    _assert_contract(lambda: retry_backoff_s(budget, 0))
    _assert_contract(lambda: retry_backoff_s({"base_s": 0.1, "cap_s": 5.0, "jitter": 0.0}, 1))
    _assert_contract(lambda: retry_backoff_s(budget, 1, edge=(TaskState.DONE, TaskState.RETRY)))
