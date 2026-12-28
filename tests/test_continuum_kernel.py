"""Behaviour of the loop-free continuum kernel."""
from __future__ import annotations

import pytest

from swarm.continuum.kernel import Land, drive, each, each_star, emit_while, first, first_star, unfold


def test_each_applies_in_order() -> None:
    seen: list[int] = []
    each(seen.append, iter(range(5)))
    assert seen == [0, 1, 2, 3, 4]


def test_each_surfaces_stop_iteration_instead_of_ending_early() -> None:
    empty: list[int] = []
    with pytest.raises(RuntimeError):
        each(lambda _: next(iter(empty)), [1, 2, 3])


@pytest.mark.parametrize("walk", [
    lambda boom: each_star(boom, [(1,)]),
    lambda boom: first_star(boom, [(1,)]),
    lambda boom: list(emit_while(boom, lambda: [1])),
])
def test_starred_and_conditional_walks_surface_stop_iteration(walk) -> None:
    def boom(*_: object) -> None:
        raise StopIteration

    with pytest.raises(RuntimeError):
        walk(boom)


def test_first_stops_at_the_first_answer() -> None:
    visited: list[int] = []

    def step(item: int) -> int | None:
        visited.append(item)
        return item * 10 if item == 2 else None

    assert first(step, [1, 2, 3, 4]) == 20
    assert visited == [1, 2]
    assert first(step, []) is None


def test_starred_helpers_unpack_each_item_and_stop_early() -> None:
    seen: list[str] = []
    each_star(lambda key, value: seen.append(f"{key}={value}"), {"a": 1, "b": 2}.items())
    assert seen == ["a=1", "b=2"]
    visited: list[int] = []

    def step(index: int, letter: str) -> str | None:
        visited.append(index)
        return letter if index == 1 else None

    assert first_star(step, enumerate("xyz")) == "y"
    assert visited == [0, 1]


def test_first_returns_falsy_answers() -> None:
    assert first(lambda item: 0 if item == "b" else None, "abc") == 0


def test_unfold_keeps_the_stack_flat() -> None:
    remaining = 200_000

    def step() -> str | None:
        nonlocal remaining
        remaining -= 1
        return "done" if remaining == 0 else None

    assert unfold(step) == "done"
    assert remaining == 0


def test_emit_while_checks_the_condition_before_each_step_and_streams() -> None:
    stack = [1, 2, 3]
    log: list[str] = []

    def emit() -> list[str]:
        item = stack.pop()
        log.append(f"pop {item}")
        return [f"out {item}"] * 2

    produced = emit_while(lambda: stack, emit)
    assert log == []  # nothing runs until asked
    assert next(produced) == "out 3"
    assert log == ["pop 3"]
    assert list(produced) == ["out 3", "out 2", "out 2", "out 1", "out 1"]


def test_drive_records_every_transition_before_landing() -> None:
    transitions: list[tuple[int, int]] = []

    def step(state: int) -> int | Land[str]:
        return Land(f"landed at {state}") if state == 3 else state + 1

    assert drive(step, 0, lambda before, after: transitions.append((before, after))) == "landed at 3"
    assert transitions == [(0, 1), (1, 2), (2, 3)]
