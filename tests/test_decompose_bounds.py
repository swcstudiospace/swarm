"""Decomposition bounds: validated limits listing offending keys and typed refusal."""
from __future__ import annotations

import pytest

from swarm.decompose_bounds import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_FANOUT,
    DEFAULT_MAX_TOTAL_SUBTASKS,
    DecompositionLimits,
    check_decomposition,
    limits_from_env,
)
from swarm.errors import ErrorCode, SwarmError


def test_defaults_and_validation_list_offending_keys() -> None:
    limits = DecompositionLimits()
    assert limits.validate() is None
    assert limits.max_depth == DEFAULT_MAX_DEPTH
    assert limits.max_fanout == DEFAULT_MAX_FANOUT
    assert limits.max_total_subtasks == DEFAULT_MAX_TOTAL_SUBTASKS
    assert limits.as_dict() == {
        "max_depth": DEFAULT_MAX_DEPTH,
        "max_fanout": DEFAULT_MAX_FANOUT,
        "max_total_subtasks": DEFAULT_MAX_TOTAL_SUBTASKS,
    }
    bad = DecompositionLimits(max_depth=0, max_fanout=-1, max_total_subtasks=True)  # type: ignore[arg-type]
    with pytest.raises(SwarmError) as excinfo:
        bad.validate()
    assert excinfo.value.code is ErrorCode.E_INPUT
    assert excinfo.value.details["offending_keys"] == [
        "max_depth",
        "max_fanout",
        "max_total_subtasks",
    ]


def test_limits_from_env_reads_valid_and_lists_bad_keys() -> None:
    limits = limits_from_env(
        {
            "SWARM_DECOMPOSE_MAX_DEPTH": "2",
            "SWARM_DECOMPOSE_MAX_FANOUT": " 4 ",
            "SWARM_DECOMPOSE_MAX_TOTAL_SUBTASKS": "10",
        }
    )
    assert (limits.max_depth, limits.max_fanout, limits.max_total_subtasks) == (2, 4, 10)
    assert limits_from_env({}) == DecompositionLimits()
    with pytest.raises(SwarmError) as excinfo:
        limits_from_env(
            {
                "SWARM_DECOMPOSE_MAX_DEPTH": "abc",
                "SWARM_DECOMPOSE_MAX_FANOUT": "0",
                "SWARM_DECOMPOSE_MAX_TOTAL_SUBTASKS": "8",
            }
        )
    assert excinfo.value.code is ErrorCode.E_INPUT
    assert excinfo.value.details["offending_keys"] == [
        "SWARM_DECOMPOSE_MAX_DEPTH",
        "SWARM_DECOMPOSE_MAX_FANOUT",
    ]


def test_bounds_accept_edge_values_and_refuse_runaway_values() -> None:
    limits = DecompositionLimits(max_depth=3, max_fanout=2, max_total_subtasks=5)
    check_decomposition(limits, depth=3, fanout=2, total_subtasks=5)
    with pytest.raises(SwarmError) as excinfo:
        check_decomposition(limits, depth=4, fanout=2, total_subtasks=5)
    assert excinfo.value.code is ErrorCode.E_CAPACITY
    assert list(excinfo.value.details["breaches"]) == ["max_depth"]
    with pytest.raises(SwarmError) as excinfo:
        check_decomposition(
            limits, depth=9, fanout=9, total_subtasks=9, parent_task_id="root"
        )
    assert excinfo.value.code is ErrorCode.E_CAPACITY
    assert sorted(excinfo.value.details["breaches"]) == [
        "max_depth",
        "max_fanout",
        "max_total_subtasks",
    ]
    assert excinfo.value.details["parent_task_id"] == "root"


def test_runaway_self_decomposition_and_invalid_values_are_refused() -> None:
    limits = DecompositionLimits()
    with pytest.raises(SwarmError) as excinfo:
        check_decomposition(
            limits,
            depth=1,
            fanout=1,
            total_subtasks=1,
            parent_task_id="task-1",
            child_task_id="task-1",
        )
    assert excinfo.value.code is ErrorCode.E_INPUT
    assert "self-decomposition" in str(excinfo.value)
    check_decomposition(
        limits,
        depth=1,
        fanout=1,
        total_subtasks=1,
        parent_task_id="task-1",
        child_task_id="task-2",
    )
    for bad in ({"depth": -1, "fanout": 1, "total_subtasks": 1}, {"depth": True, "fanout": 1, "total_subtasks": 1}):
        with pytest.raises(SwarmError) as excinfo:
            check_decomposition(limits, **bad)  # type: ignore[arg-type]
        assert excinfo.value.code is ErrorCode.E_INPUT
