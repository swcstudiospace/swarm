"""The Continuum kernel: repetition without loop statements.

CPython has no tail calls, so nothing here recurses. Iteration runs inside generator expressions consumed by
C code (``deque``, ``next``), so the stack stays flat however long a walk is, and a ``StopIteration`` raised by a
step surfaces as ``RuntimeError`` (PEP 479) instead of silently ending the walk. Steps and predicates are therefore
always called from a generator expression, never from a bare ``map``/``starmap``/``takewhile`` driver.

Data traversal prefers comprehensions, ``any``/``all``/``next``/``sum`` and ``itertools``. These helpers cover what
those cannot say: an effect per item, an early exit that carries a value, and repetition until a condition.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from itertools import chain, repeat, takewhile
from typing import Generic, TypeVar, TypeVarTuple, Unpack

T = TypeVar("T")
R = TypeVar("R")
S = TypeVar("S")
Ts = TypeVarTuple("Ts")


def each(apply: Callable[[T], object], items: Iterable[T]) -> None:
    """Call ``apply(item)`` for every item of ``items``, in order.

    ``items`` is iterated live, as a plain ``for`` loop would: items appended by ``apply``
    are visited, items removed by ``apply`` may be skipped. Callers that mutate their own
    input list must snapshot it first (``list(items)``) unless live growth is intended
    (e.g. a breadth-first queue that grows while it is walked)."""
    deque((apply(item) for item in items), maxlen=0)


def each_star(apply: Callable[[Unpack[Ts]], object], items: Iterable[tuple[Unpack[Ts]]]) -> None:
    """``each`` for tuple items, passed to ``apply`` as separate arguments."""
    deque((apply(*item) for item in items), maxlen=0)


def first(step: Callable[[T], R | None], items: Iterable[T]) -> R | None:
    """The first answer of ``step`` over ``items`` that is not ``None``; later items are not visited.

    ``False`` and ``0`` are answers too: a ``step`` that means "continue" returns ``None``."""
    return next((found for found in (step(item) for item in items) if found is not None), None)


def first_star(step: Callable[[Unpack[Ts]], R | None], items: Iterable[tuple[Unpack[Ts]]]) -> R | None:
    """``first`` for tuple items, passed to ``step`` as separate arguments."""
    return next((found for found in (step(*item) for item in items) if found is not None), None)


def unfold(step: Callable[[], R | None]) -> R:
    """Call ``step()`` until it answers something that is not ``None``, and return that answer."""
    return next(found for found in (step() for _ in repeat(None)) if found is not None)


def emit_while(more: Callable[[], object], emit: Callable[[], Iterable[T]]) -> Iterator[T]:
    """Yield from ``emit()`` for as long as ``more()`` holds: the generator form of a while loop, evaluated lazily."""
    return chain.from_iterable(emit() for _ in takewhile(bool, (more() for _ in repeat(None))))


@dataclass(frozen=True, slots=True)
class Land(Generic[R]):
    """The final answer of a continuum."""

    value: R


def drive(step: Callable[[S], S | Land[R]], state: S, observe: Callable[[S, S], None] | None = None) -> R:
    """Advance an explicit ``state`` by ``step`` until it lands; ``observe`` sees every transition before it lands."""

    def advance() -> Land[R] | None:
        nonlocal state
        after = step(state)
        if isinstance(after, Land):
            return after
        if observe is not None:
            observe(state, after)
        state = after
        return None

    return unfold(advance).value
