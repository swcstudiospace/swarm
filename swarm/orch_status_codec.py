"""Typed codec for the ``orch_status_invoke`` bytes boundary (schema v1).

Mirrors ``schemas/orch_status_invoke.v1.json`` and the hand-written Rust codec in
``crates/gsd-route/src/orch_status_wire.rs`` (``decode_request`` / ``encode_request`` /
``encode_reply_wire`` / ``decode_reply_wire``). Stdlib only.

The wire is the one the host in ``crates/gsd-adapter/src/strangler_seam.rs`` builds today:
one JSON object, ``json.dumps(..., indent=2)`` rendering, keys in the canonical host order
on encode. Decode validates fields in the same order and with the same messages as the
Rust guest, so the first fault reported here is the fault the guest would report.

Encode always emits the full canonical field set (the host form), so a host-built request
round-trips byte-identically. Decoding a minimal request (absent ``now_wall`` /
``event_walls``) normalizes those to ``0.0`` / ``{}`` exactly as the guest does; re-encoding
that is a semantic, not byte, identity. The typed decoders reject a non-empty
opposite-mode field (a ``history`` object in list mode, non-empty ``tasks`` in history
mode) with the corresponding bad-field error, rather than ignoring it; absent/null
``history`` in list mode and absent/empty ``tasks`` in history mode are accepted and
re-encoded in canonical host form (``tasks: []`` / ``history: null``), so byte identity
holds for canonical host requests. Oversize integers and non-finite floats (including
overflow literals such as ``1e999``, which ``json.loads`` parses to ``inf``) are checked
over known-field values on every input path (bytes, text or mapping), matching the guest;
unknown top-level keys are ignored entirely, wire checks included.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import reduce
from itertools import accumulate, repeat, starmap, takewhile
from typing import Any, Literal, Mapping, TypeGuard, TypeVar

from .continuum import kernel

__all__ = [
    "HistoryRequest",
    "OrchStatusCodecError",
    "OrchStatusMode",
    "OrchStatusRequest",
    "ReplyWire",
    "VerdictEntry",
    "decode_reply_wire",
    "decode_request",
    "encode_reply_wire",
    "encode_request",
]

OrchStatusMode = Literal["list", "history"]

_I64_MIN = -(2**63)
_I64_MAX = 2**63 - 1
_I32_MIN = -(2**31)
_I32_MAX = 2**31 - 1

# Everything but container brackets: quoted strings (an unterminated one swallows the rest) and runs of other text.
_NOT_BRACKETS = re.compile(r'"[^"\\]*+(?:\\.[^"\\]*+)*+"?|[^"{}\[\]]++', re.DOTALL)
_BRACKET_STEP = {"{": 1, "[": 1, "}": -1, "]": -1}
# Characters json.dumps(ensure_ascii=True) may write as more than one byte.
_ESCAPED_CHARS = re.compile(r"[^ !#-\[\]-~]+")
_ASTRAL_CHAR = re.compile("[\U00010000-\U0010ffff]")

_Item = TypeVar("_Item")
def _pending(children: Iterable[Any], depth: int) -> list[tuple[Any, int]]:
    """``(child, depth)`` for the children a walk still has to visit; harmless scalars are dropped here."""
    if depth > _MAX_DEPTH:
        return [(child, depth) for child in children]
    return [
        (child, depth)
        for child in children
        # exact types by identity: no walk can fault on them, and a metaclass cannot pose as one
        if (kind := type(child)) is not str and kind is not bool and child is not None
        and not (kind is int and _I64_MIN <= child <= _I64_MAX)
        and not (kind is float and math.isfinite(child))
    ]


def _popped(stack: list[_Item]) -> Iterator[_Item]:
    """Pop ``stack`` lazily until it is empty; the consumer may push more between items."""
    # All C: a walk over thousands of nodes pays no Python frame per pop.
    return map(list.pop, takewhile(len, repeat(stack)))


class OrchStatusCodecError(ValueError):
    """A boundary fault with the taxonomy code and the guest's exact message text."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = f"{code}: {message}"


def _input(message: str) -> OrchStatusCodecError:
    return OrchStatusCodecError("E-INPUT", message)


def _contract(message: str) -> OrchStatusCodecError:
    return OrchStatusCodecError("E-CONTRACT", message)


def _bad_field(name: str) -> OrchStatusCodecError:
    return _input(f"request field {name} is missing or has the wrong type")


@dataclass(frozen=True)
class VerdictEntry:
    task_id: str
    rows: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class HistoryRequest:
    task_id: str
    task: dict[str, Any] | None
    transitions: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class OrchStatusRequest:
    mode: OrchStatusMode
    agent: str
    script: str
    correlation: str | None
    db_path: str
    swarm_dir: str
    events: int
    tasks: tuple[dict[str, Any], ...]
    verdicts: tuple[VerdictEntry, ...]
    history: HistoryRequest | None
    now_wall: float | int = 0.0
    event_walls: tuple[tuple[str, tuple[int | float, ...]], ...] = ()


@dataclass(frozen=True)
class ReplyWire:
    exit_code: int
    stdout: str


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> TypeGuard[int | float]:
    return _is_int(value) or isinstance(value, float)


class _TooDeep(Exception):
    """Container nesting beyond the guest parser's depth bound."""


_MAX_DEPTH = 128


_KNOWN_FIELDS = frozenset(
    {
        "mode",
        "agent",
        "script",
        "correlation",
        "db_path",
        "swarm_dir",
        "events",
        "tasks",
        "verdicts",
        "history",
        "now_wall",
        "event_walls",
    }
)


def _check_known_fields(fields: Mapping[str, Any]) -> None:
    """Whole-value wire checks over known fields only, at wire depth 1."""
    try:
        values = [fields[key] for key in fields if key in _KNOWN_FIELDS]
    except Exception:
        raise OverflowError("unreadable mapping") from None

    kernel.each(lambda value: _check_i64(value, 1), values)


class _RawObject(list[tuple[str, Any]]):
    """Parsed JSON object as raw (key, value) pairs, duplicates preserved."""


class _ParsedBigInt:
    """Integer literal beyond the i64 range, kept unconverted by ``parse_int``.

    ``int()`` refuses literals over ``sys.get_int_max_str_digits()`` (4300
    digits) with ``ValueError`` during ``json.loads``, before the scoped
    checks can ignore an unknown field the way the guest parser does. Such
    literals are out of i64 range by construction, so this sentinel carries
    them through parsing: strict known-field walks reject it as overflow,
    the depth-only unknown-field walk ignores it like any other scalar.
    """

    __slots__ = ("literal",)

    def __init__(self, literal: str) -> None:
        self.literal = literal


def _parse_int_literal(text: str) -> Any:
    digits = text[1:] if text.startswith("-") else text
    if len(digits.lstrip("0") or "0") > 19:
        return _ParsedBigInt(text)
    return int(text)


def _faultless(value: Any, depth: int) -> bool:
    """A scalar or empty list within the depth bound: no walk can fault on it, so none is set up."""
    kind = type(value)
    return depth <= _MAX_DEPTH and (
        kind is str or kind is bool or value is None or (kind is list and not value)
        or (kind is int and _I64_MIN <= value <= _I64_MAX))


def _check_parsed_strict(value: Any, depth: int) -> None:
    """Strict raw-parse walk: depth, duplicates, i64 range and finiteness."""
    if _faultless(value, depth):
        return
    stack: list[tuple[Any, int]] = [(value, depth)]

    def check_node(item: Any, item_depth: int) -> None:
        if item_depth > _MAX_DEPTH:
            raise _TooDeep()
        if isinstance(item, _ParsedBigInt):
            raise OverflowError(item.literal)
        if _is_int(item):
            if not (_I64_MIN <= item <= _I64_MAX):
                raise OverflowError(item)
        elif isinstance(item, float):
            if not math.isfinite(item):
                raise OverflowError(item)
        elif isinstance(item, _RawObject):
            fields = dict(item)
            if len(fields) != len(item):
                raise ValueError("duplicate key")
            stack.extend(_pending(fields.values(), item_depth + 1))
        elif isinstance(item, list):
            stack.extend(_pending(item, item_depth + 1))

    kernel.each_star(check_node, _popped(stack))


def _check_parsed_depth(value: Any, depth: int) -> None:
    """Depth-only raw-parse walk for an unknown field on the bytes path."""
    if _faultless(value, depth):
        return
    stack: list[tuple[Any, int]] = [(value, depth)]

    def check_node(item: Any, item_depth: int) -> None:
        if item_depth > _MAX_DEPTH:
            raise _TooDeep()
        if isinstance(item, _RawObject):
            stack.extend(_pending([child for _key, child in item], item_depth + 1))
        elif isinstance(item, list):
            stack.extend(_pending(item, item_depth + 1))

    kernel.each_star(check_node, _popped(stack))


def _convert_parsed(value: Any) -> Any:
    """Materialise raw objects as dicts, first occurrence winning (as obj_get).

    Iterative post-order walk bounded by ``_MAX_DEPTH`` (counting every node,
    as ``_check_parsed_strict`` does), so conversion never recurses over the
    parsed tree regardless of which check ran before it.
    """
    converted: dict[int, Any] = {}
    stack: list[tuple[Any, int, bool]] = [(value, 0, False)]

    def convert_node(item: Any, depth: int, expanded: bool) -> None:
        if depth > _MAX_DEPTH:
            raise _TooDeep()
        if isinstance(item, _RawObject):
            fields = dict(item)
            if len(fields) != len(item):
                first = dict(reversed(item))
                fields = {key: first[key] for key, _child in item}
            if expanded:
                converted[id(item)] = {key: converted.get(id(child), child) for key, child in fields.items()}
            else:
                stack.append((item, depth, True))
                push(fields.values(), depth + 1)
        elif isinstance(item, list):
            if expanded:
                converted[id(item)] = [converted.get(id(child), child) for child in item]
            else:
                stack.append((item, depth, True))
                push(item, depth + 1)

    def push(children: Iterable[Any], depth: int) -> None:
        # Within the bound only containers (``_RawObject`` is a list) need a visit.
        if depth > _MAX_DEPTH:
            stack.extend([(child, depth, False) for child in children])
        else:
            stack.extend([(child, depth, False) for child in children if isinstance(child, list)])

    kernel.each_star(convert_node, _popped(stack))
    return converted.get(id(value), value)


def _check_text_depth(text: str) -> None:
    """Reject container nesting past the guest bound before ``json.loads``.

    Counts ``{``/``[`` outside strings iteratively, so the parser never sees
    input deep enough for its own recursion to run unbounded (the Rust parser
    faults at the same bound mid-parse). A container at bracket depth
    ``_MAX_DEPTH + 1`` sits at node depth ``_MAX_DEPTH``; anything deeper is
    past the bound for every node it contains.
    """
    brackets = _NOT_BRACKETS.sub("", text)
    if len(brackets) > _MAX_DEPTH + 1 and max(accumulate(map(_BRACKET_STEP.__getitem__, brackets))) > _MAX_DEPTH + 1:
        raise _TooDeep()


def _check_and_convert_request(value: Any) -> Any:
    """Bytes/text request checks mirroring Rust ``parse_json_request``.

    Unknown top-level keys keep the guest's ignore-entirely semantics for
    duplicates, oversize ints and non-finite floats, but the parser's depth
    bound still applies to them; known fields get the strict walk, and a
    duplicate known top-level key is invalid JSON. A non-object text is
    strict throughout, at depth 0.
    """
    if not isinstance(value, _RawObject):
        _check_parsed_strict(value, 0)
        return _convert_parsed(value)
    seen_known: set[str] = set()

    def check_field(key: str, child: Any) -> None:
        if key in _KNOWN_FIELDS:
            if key in seen_known:
                raise ValueError(key)
            seen_known.add(key)
            _check_parsed_strict(child, 1)
        else:
            _check_parsed_depth(child, 1)

    kernel.each_star(check_field, value)
    return _convert_parsed(value)


def _check_i64(value: Any, depth: int = 0) -> Any:
    """Reject out-of-i64 integers and non-finite floats.

    Iterative and bounded like the Rust parser, and validation only: the value
    is returned unchanged, preserving mapping subtypes and container identity.
    A float such as ``1e999`` parses to ``inf`` in both parsers; the guest
    encode path refuses non-finite floats with ``E-INPUT``, so decode refuses
    them here as invalid JSON too.
    """
    if _faultless(value, depth):
        return value
    stack: list[tuple[Any, int]] = [(value, depth)]
    seen: set[tuple[int, int]] = set()

    def check_node(item: Any, depth: int) -> None:
        # Same counting as Rust Parser::value / ensure_finite_at: every node
        # (scalars included) deeper than _MAX_DEPTH is refused, so boundary
        # rows are accepted/rejected identically on all three paths.
        if depth > _MAX_DEPTH:
            raise _TooDeep()
        if isinstance(item, _ParsedBigInt):
            raise OverflowError(item.literal)
        if _is_int(item):
            if not (_I64_MIN <= item <= _I64_MAX):
                raise OverflowError(item)
        elif isinstance(item, float):
            if not math.isfinite(item):
                raise OverflowError(item)
        elif isinstance(item, Mapping):
            # Prune per (container, depth), not per path: a shared DAG child
            # repeated at one level is checked once, while a cycle revisits
            # at ever-greater depths and still hits _TooDeep above.
            marker = (id(item), depth)
            if marker in seen:
                return
            seen.add(marker)
            try:
                # JSON objects have string keys; json.dumps would silently
                # coerce e.g. {1: "x"} to {"1": "x"}, which the guest never emits.
                if any(not isinstance(key, str) for key in item):
                    raise OverflowError("non-string key")
                children = list(item.values())
            except OverflowError:
                raise
            except Exception:
                raise OverflowError("unreadable mapping") from None
            stack.extend(_pending(children, depth + 1))
        elif isinstance(item, (list, tuple)):
            marker = (id(item), depth)
            if marker in seen:
                return
            seen.add(marker)
            try:
                children = list(item)
            except Exception:
                raise OverflowError("unreadable sequence") from None
            stack.extend(_pending(children, depth + 1))
        elif item is None or isinstance(item, (str, bool)):
            pass
        else:
            raise OverflowError("non-JSON value")

    kernel.each_star(check_node, _popped(stack))
    return value


class _NonFinite(Exception):
    """A float with no JSON spelling (NaN/Infinity) in an encode row or wall."""


def _has_non_string_key(value: Any, depth: int = 0) -> bool:
    # Depth-aware like Rust has_duplicate_keys_at: prune per (container,
    # depth), never per container alone, so a shared DAG child first seen
    # shallow (or pruned deep) does not mask a fault on a deeper/shallower
    # revisit. A branch deeper than _MAX_DEPTH reports True here (invalid
    # JSON) instead of being silently pruned, mirroring Rust.
    stack: list[tuple[Any, int]] = [(value, depth)]
    seen: set[tuple[int, int]] = set()

    def is_faulty(item: Any, depth: int) -> bool | None:
        if depth > _MAX_DEPTH:
            return True
        if isinstance(item, Mapping):
            marker = (id(item), depth)
            if marker in seen:
                return None
            seen.add(marker)
            try:
                if any(not isinstance(key, str) for key in item):
                    return True
                children = list(item.values())
            except Exception:
                return True
            stack.extend(_pending(children, depth + 1))
        elif isinstance(item, (list, tuple)):
            marker = (id(item), depth)
            if marker in seen:
                return None
            seen.add(marker)
            try:
                children = list(item)
            except Exception:
                return True
            stack.extend(_pending(children, depth + 1))
        return None

    return kernel.first_star(is_faulty, _popped(stack)) is not None


def _check_finite_at(value: Any, depth: int) -> None:
    """Encode-phase check mirroring Rust ``ensure_finite_at`` at a wire depth.

    Depth and oversize/non-string-key faults raise as ``invalid JSON`` faults;
    a non-finite float raises ``_NonFinite`` so encode can report the guest's
    distinct non-finite message instead.
    """
    stack: list[tuple[Any, int]] = [(value, depth)]
    seen: set[tuple[int, int]] = set()

    def check_node(item: Any, item_depth: int) -> None:
        # A non-finite float is the distinct encode fault even past the
        # depth bound; classify it before the depth check (Rust likewise).
        if isinstance(item, float) and not math.isfinite(item):
            raise _NonFinite()
        if item_depth > _MAX_DEPTH:
            raise _TooDeep()
        if _is_int(item):
            if not (_I64_MIN <= item <= _I64_MAX):
                raise OverflowError(item)
        elif isinstance(item, float):
            if not math.isfinite(item):
                raise _NonFinite()
        elif isinstance(item, Mapping):
            # Classify every Mapping alike, exactly as _check_i64 does:
            # rejecting non-dict mappings only here made encode and decode
            # disagree on the same nested MappingProxy value. Nested
            # non-dict mappings inside a row are rejected at the row stage
            # (_has_nested_non_dict_mapping / _check_row_values), so this
            # walk only judges finiteness, depth, integers and keys.
            marker = (id(item), item_depth)
            if marker in seen:
                return
            seen.add(marker)
            try:
                if any(not isinstance(key, str) for key in item):
                    raise OverflowError("non-string key")
                children = list(item.values())
            except OverflowError:
                raise
            except Exception:
                raise OverflowError("unreadable mapping") from None
            stack.extend(_pending(children, item_depth + 1))
        elif isinstance(item, (list, tuple)):
            marker = (id(item), item_depth)
            if marker in seen:
                return
            seen.add(marker)
            try:
                children = list(item)
            except Exception:
                raise OverflowError("unreadable sequence") from None
            stack.extend(_pending(children, item_depth + 1))
        elif item is None or isinstance(item, (str, bool)):
            pass
        else:
            raise OverflowError("non-JSON value")

    kernel.each_star(check_node, _popped(stack))


def _loads(
    data: bytes | str, *, code: str, utf8_message: str, json_message: str, known_only: bool = False
) -> Any:
    if isinstance(data, (bytes, bytearray)):
        try:
            text = bytes(data).decode("utf-8")
        except UnicodeDecodeError:
            raise OrchStatusCodecError(code, utf8_message) from None
    else:
        text = data

    def _reject_constant(name: str) -> Any:
        raise ValueError(name)

    def _object_pairs(pairs: list[tuple[str, Any]]) -> Any:
        if known_only:
            # Preserve duplicates; _check_and_convert_request rejects only
            # those in known fields, as the Rust parser + scoped checks do.
            return _RawObject(pairs)
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate key")
        return obj

    try:
        _check_text_depth(text)
        value = json.loads(
            text,
            parse_int=_parse_int_literal,
            parse_constant=_reject_constant,
            object_pairs_hook=_object_pairs,
        )
        if known_only:
            return _check_and_convert_request(value)
        return _check_i64(value)
    except (ValueError, OverflowError, RecursionError, _TooDeep):
        raise OrchStatusCodecError(code, json_message) from None


def _str_of(fields: Mapping[str, Any], key: str, name: str | None = None) -> str:
    value = fields.get(key)
    if not isinstance(value, str):
        raise _bad_field(name or key)
    return value


def _int_of(fields: Mapping[str, Any], key: str) -> int:
    value = fields.get(key)
    if not _is_int(value):
        raise _bad_field(key)
    return value


def _list_of(fields: Mapping[str, Any], key: str, name: str | None = None) -> list[Any]:
    value = fields.get(key)
    # Accept tuples too: the natural programmatic shape mirroring the
    # dataclasses (OrchStatusRequest.tasks is a tuple), as _check_i64 does.
    if not isinstance(value, (list, tuple)):
        raise _bad_field(name or key)
    return list(value)


def _check_row_values(row: Mapping[str, Any], depth: int = 0) -> None:
    """Self-contained row walk: depth bound, i64/finiteness, string keys.

    Prunes per (container, depth) like ``_check_i64`` so a shared DAG is
    checked once per level while a cycle revisits at ever-greater depths
    and hits ``_MAX_DEPTH`` instead of being silently pruned by identity.
    """
    stack: list[tuple[Any, int]] = [(row, depth)]
    seen: set[tuple[int, int]] = set()

    def check_node(item: Any, item_depth: int) -> None:
        if item_depth > _MAX_DEPTH:
            raise _input("invalid JSON")
        if _is_int(item):
            if not (_I64_MIN <= item <= _I64_MAX):
                raise _input("invalid JSON")
            return
        if isinstance(item, float):
            if not math.isfinite(item):
                raise _input("invalid JSON")
            return
        if item is None or isinstance(item, (str, bool)):
            return
        if isinstance(item, dict):
            marker = (id(item), item_depth)
            if marker in seen:
                return
            seen.add(marker)
            try:
                if any(not isinstance(key, str) for key in item):
                    raise _input("invalid JSON")
                children = list(item.values())
            except OrchStatusCodecError:
                raise
            except Exception:
                raise _input("invalid JSON") from None
            stack.extend(_pending(children, item_depth + 1))
        elif isinstance(item, (list, tuple)):
            marker = (id(item), item_depth)
            if marker in seen:
                return
            seen.add(marker)
            try:
                children = list(item)
            except Exception:
                raise _input("invalid JSON") from None
            stack.extend(_pending(children, item_depth + 1))
        else:
            raise _input("invalid JSON")

    kernel.each_star(check_node, _popped(stack))


def _rows_of(items: Any, name: str, depth: int = 0) -> tuple[dict[str, Any], ...]:
    def checked_row(item: Any) -> dict[str, Any]:
        if not isinstance(item, Mapping) or any(not isinstance(k, str) for k in item):
            raise _bad_field(name)
        row = item if isinstance(item, dict) else dict(item)
        _check_row_values(row, depth)
        return row

    return tuple(map(checked_row, items))


def _now_wall_of(fields: Mapping[str, Any]) -> float | int:
    value = fields.get("now_wall")
    if value is None:
        return 0.0
    if _is_number(value):
        return value
    raise _bad_field("now_wall")


def _event_walls_of(
    fields: Mapping[str, Any],
) -> tuple[tuple[str, tuple[int | float, ...]], ...]:
    value = fields.get("event_walls", None)
    if value is None:
        return ()
    if not isinstance(value, Mapping):
        raise _bad_field("event_walls")

    def lane_walls(lane: Any, entries: Any) -> tuple[str, tuple[int | float, ...]]:
        if not isinstance(entries, (list, tuple)) or not all(_is_number(item) for item in entries):
            raise _bad_field("event_walls")
        return lane, tuple(entries)

    return tuple(starmap(lane_walls, value.items()))


def decode_request(data: bytes | str | Mapping[str, Any]) -> OrchStatusRequest:
    """Decode one request (bytes, text or an already-parsed mapping) into typed fields.

    Raises :class:`OrchStatusCodecError` with the guest's code and message on the first
    fault, in the guest's validation order.
    """
    if isinstance(data, Mapping):
        try:
            _check_known_fields(data)
            fields = data
        except (OverflowError, RecursionError, _TooDeep):
            raise OrchStatusCodecError("E-INPUT", "invalid JSON") from None
    elif isinstance(data, (bytes, bytearray, str)):
        value = _loads(
            data,
            code="E-INPUT",
            utf8_message="request is not valid UTF-8",
            json_message="invalid JSON",
            known_only=True,
        )
        if not isinstance(value, dict):
            raise _bad_field("request")
        fields = value
    else:
        raise _bad_field("request")

    mode_text = _str_of(fields, "mode")
    agent = _str_of(fields, "agent")
    script = _str_of(fields, "script")
    if "correlation" not in fields:
        raise _bad_field("correlation")
    correlation_value = fields.get("correlation")
    if correlation_value is None:
        correlation: str | None = None
    elif isinstance(correlation_value, str):
        correlation = correlation_value
    else:
        raise _bad_field("correlation")
    db_path = _str_of(fields, "db_path")
    swarm_dir = _str_of(fields, "swarm_dir")
    events = _int_of(fields, "events")
    now_wall = _now_wall_of(fields)
    event_walls = _event_walls_of(fields)

    seen: set[str] = set()

    def verdict_entry(entry: Any) -> VerdictEntry:
        if not isinstance(entry, Mapping):
            raise _bad_field("verdicts")
        task_id = _str_of(entry, "task_id")
        rows = _rows_of(_list_of(entry, "rows"), "verdicts rows", 4)
        if task_id in seen:
            raise _input("request field verdicts has a duplicate task entry")
        seen.add(task_id)
        return VerdictEntry(task_id=task_id, rows=rows)

    verdicts = tuple(map(verdict_entry, _list_of(fields, "verdicts")))

    if mode_text == "list":
        mode: OrchStatusMode = "list"
        if fields.get("history") is not None:
            raise _bad_field("history")
        tasks = _rows_of(_list_of(fields, "tasks"), "tasks", 2)
        history: HistoryRequest | None = None
    elif mode_text == "history":
        mode = "history"
        tasks_value = fields.get("tasks", [])
        if not isinstance(tasks_value, (list, tuple)) or tasks_value:
            raise _bad_field("tasks")
        tasks = ()
        history_value = fields.get("history")
        if not isinstance(history_value, Mapping):
            raise _bad_field("history")
        task_id = _str_of(history_value, "task_id", "history.task_id")
        if "task" not in history_value:
            raise _bad_field("history.task")
        task_value = history_value.get("task")
        if task_value is None:
            task: dict[str, Any] | None = None
        elif isinstance(task_value, Mapping) and all(isinstance(k, str) for k in task_value):
            task = task_value if isinstance(task_value, dict) else dict(task_value)
            _check_row_values(task, 2)
        else:
            raise _bad_field("history.task")
        transitions = _rows_of(
            _list_of(history_value, "transitions", "history.transitions"),
            "history.transitions",
            3,
        )
        history = HistoryRequest(task_id=task_id, task=task, transitions=transitions)
    else:
        raise _input('request field mode must be "list" or "history"')

    return OrchStatusRequest(
        mode=mode,
        agent=agent,
        script=script,
        correlation=correlation,
        db_path=db_path,
        swarm_dir=swarm_dir,
        events=events,
        tasks=tuple(tasks),
        verdicts=verdicts,
        history=history,
        now_wall=now_wall,
        event_walls=event_walls,
    )


def _has_nested_non_dict_mapping(row: dict[str, Any], depth: int) -> bool:
    """True if a descendant of the (already converted) top row is a
    non-dict ``Mapping``.

    Decode converts only the top row (``dict(row)``) and then rejects a
    nested non-dict mapping in ``_check_row_values`` as invalid JSON, so
    encode reports the same fault at row-validation time instead of
    deferring it to the finite walk. Depth-aware pruning mirrors
    ``_has_non_string_key``.
    """
    try:
        stack: list[tuple[Any, int]] = [(child, depth + 1) for child in row.values()]
    except Exception:
        return True
    seen: set[tuple[int, int]] = set()

    def is_faulty(item: Any, item_depth: int) -> bool | None:
        if item_depth > _MAX_DEPTH:
            return True
        if isinstance(item, Mapping):
            if not isinstance(item, dict):
                return True
            marker = (id(item), item_depth)
            if marker in seen:
                return None
            seen.add(marker)
            try:
                stack.extend(_pending(item.values(), item_depth + 1))
            except Exception:
                return True
        elif isinstance(item, (list, tuple)):
            marker = (id(item), item_depth)
            if marker in seen:
                return None
            seen.add(marker)
            try:
                stack.extend(_pending(item, item_depth + 1))
            except Exception:
                return True
        return None

    return kernel.first_star(is_faulty, _popped(stack)) is not None


def _request_value(request: OrchStatusRequest) -> dict[str, Any]:
    # Validation order mirrors ``decode_request`` (and Rust
    # ``decode_request``), so the first fault encode reports is the fault
    # decode would report for the same combined-fault input: scalar field
    # types in header order, then verdicts (each entry's rows, then its
    # duplicate task id), then the mode value, then the opposite-mode
    # field, then the mode's own rows. Duplicate event-wall lanes and the
    # finite checks keep the Rust ``encode_request`` positions after the
    # mode rows. The typed Rust fields need no scalar checks; the Python
    # scalar/container checks stand where the guest's field reads do.
    if not isinstance(request, OrchStatusRequest):
        raise _bad_field("request")

    def _rows(rows: Any, name: str, depth: int) -> tuple[dict[str, Any], ...]:
        if not isinstance(rows, (list, tuple)):
            raise _bad_field(name)

        def validated_row(row: Any) -> dict[str, Any]:
            if not isinstance(row, Mapping):
                raise _bad_field(name)
            if _has_non_string_key(row, depth):
                raise _input("invalid JSON")
            converted = row if isinstance(row, dict) else dict(row)
            if _has_nested_non_dict_mapping(converted, depth):
                raise _input("invalid JSON")
            return converted

        return tuple(map(validated_row, rows))

    if not isinstance(request.mode, str):
        raise _bad_field("mode")
    if not isinstance(request.agent, str):
        raise _bad_field("agent")
    if not isinstance(request.script, str):
        raise _bad_field("script")
    if request.correlation is not None and not isinstance(request.correlation, str):
        raise _bad_field("correlation")
    if not isinstance(request.db_path, str):
        raise _bad_field("db_path")
    if not isinstance(request.swarm_dir, str):
        raise _bad_field("swarm_dir")
    if not _is_int(request.events):
        raise _bad_field("events")
    if not (_I64_MIN <= request.events <= _I64_MAX):
        raise _input("invalid JSON")
    if not _is_number(request.now_wall):
        raise _bad_field("now_wall")
    if _is_int(request.now_wall) and not (_I64_MIN <= request.now_wall <= _I64_MAX):
        raise _input("invalid JSON")
    if not isinstance(request.event_walls, (list, tuple)):
        raise _bad_field("event_walls")

    def validated_walls(item: tuple[str, tuple[int | float, ...]]) -> tuple[str, tuple[int | float, ...]]:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise _bad_field("event_walls")
        lane, walls = item[0], item[1]
        if (
            not isinstance(lane, str)
            or not isinstance(walls, (list, tuple))
            or not all(_is_number(wall) for wall in walls)
        ):
            raise _bad_field("event_walls")
        if any(_is_int(wall) and not (_I64_MIN <= wall <= _I64_MAX) for wall in walls):
            raise _input("invalid JSON")
        return lane, tuple(walls)

    event_walls_validated = list(map(validated_walls, request.event_walls))

    if not isinstance(request.verdicts, (list, tuple)):
        raise _bad_field("verdicts")
    seen_task_ids: set[str] = set()

    def validated_verdict(entry: VerdictEntry) -> tuple[str, tuple[dict[str, Any], ...]]:
        if not isinstance(entry, VerdictEntry):
            raise _bad_field("verdicts")
        if not isinstance(entry.task_id, str):
            raise _bad_field("task_id")
        rows_value = _rows(entry.rows, "verdicts rows", 4)
        if entry.task_id in seen_task_ids:
            raise _input("request field verdicts has a duplicate task entry")
        seen_task_ids.add(entry.task_id)
        return entry.task_id, rows_value

    verdicts_validated = list(map(validated_verdict, request.verdicts))

    if request.mode not in ("list", "history"):
        raise _input('request field mode must be "list" or "history"')

    tasks_value: tuple[dict[str, Any], ...] = ()
    history_value: Any = None
    history_task: dict[str, Any] | None = None
    transitions_value: tuple[dict[str, Any], ...] = ()
    if request.mode == "list":
        if request.history is not None:
            raise _bad_field("history")
        tasks_value = _rows(request.tasks, "tasks", 2)
    else:
        if not isinstance(request.tasks, (list, tuple)) or request.tasks:
            raise _bad_field("tasks")
        if request.history is None or not isinstance(request.history, HistoryRequest):
            raise _bad_field("history")
        if not isinstance(request.history.task_id, str):
            raise _bad_field("history.task_id")
        task_row = request.history.task
        if task_row is not None:
            if not isinstance(task_row, Mapping):
                raise _bad_field("history.task")
            if _has_non_string_key(task_row, 2):
                raise _input("invalid JSON")
            task_row = task_row if isinstance(task_row, dict) else dict(task_row)
            if _has_nested_non_dict_mapping(task_row, 2):
                raise _input("invalid JSON")
        history_task = task_row
        transitions_value = _rows(request.history.transitions, "history.transitions", 3)
        history_value = {
            "task_id": request.history.task_id,
            "task": task_row,
            "transitions": transitions_value,
        }
    # A duplicate lane must never be silently dropped by the mapping.
    event_walls_obj: dict[str, list[Any]] = {lane: list(walls) for lane, walls in event_walls_validated}
    if len(event_walls_obj) != len(event_walls_validated):
        raise _input("invalid JSON")

    def _nonfinite() -> OrchStatusCodecError:
        return _input("request contains a non-finite number")

    if isinstance(request.now_wall, float) and not math.isfinite(request.now_wall):
        raise _nonfinite()
    if any(
        isinstance(wall, float) and not math.isfinite(wall)
        for _lane, walls in event_walls_validated
        for wall in walls
    ):
        raise _nonfinite()

    def _finite_at(value: Any, depth: int) -> None:
        try:
            _check_finite_at(value, depth)
        except _NonFinite:
            raise _nonfinite() from None
        except (OverflowError, RecursionError, _TooDeep):
            raise _input("invalid JSON") from None

    kernel.each(lambda row: _finite_at(row, 2), tasks_value)
    kernel.each(
        lambda row: _finite_at(row, 4),
        (row for _task_id, rows_value in verdicts_validated for row in rows_value),
    )
    if history_task is not None:
        # Whole task object at wire depth 2 (values at 3), one walk
        # matching _has_non_string_key(task_row, 2) above, the Rust
        # task-at-2/values-at-3 checks, and the final _check_i64 walk
        # from the request root, so boundary-depth faults agree.
        _finite_at(history_task, 2)
    kernel.each(lambda row: _finite_at(row, 3), transitions_value)
    return {
        "mode": request.mode,
        "agent": request.agent,
        "script": request.script,
        "correlation": request.correlation,
        "db_path": request.db_path,
        "swarm_dir": request.swarm_dir,
        "events": request.events,
        "tasks": tasks_value,
        "verdicts": [
            {"task_id": task_id, "rows": rows_value}
            for task_id, rows_value in verdicts_validated
        ],
        "history": history_value,
        "now_wall": request.now_wall,
        "event_walls": event_walls_obj,
    }


def encode_request(request: OrchStatusRequest) -> bytes:
    """Render a typed request exactly as the host builder does (canonical key order).

    Raises :class:`OrchStatusCodecError` in the guest's ``encode_request`` order:
    a non-finite float is ``request contains a non-finite number`` (NaN/Infinity
    have no JSON spelling the guest parser accepts), while an integer outside
    the i64 range, a non-string mapping key or excessive depth anywhere is
    ``invalid JSON``.
    """
    try:
        value = _request_value(request)
    except OrchStatusCodecError:
        raise
    except Exception:
        # A hostile Mapping/sequence in a row can raise arbitrary errors
        # from its iteration/conversion hooks; the documented contract is
        # OrchStatusCodecError, never the caller's raw exception.
        raise _input("invalid JSON") from None
    try:
        _check_i64(value)
    except (OverflowError, RecursionError, _TooDeep):
        raise _input("invalid JSON") from None
    try:
        # The pruned checks above validate a shared DAG in linear time, but
        # json.dumps expands sharing: [dag, dag] repeated ~60 levels would
        # hang/OOM exponentially. Bound the expanded *byte* count (string
        # and key lengths included, not just node count: one shared 1MB
        # string under ~18 doubling levels is ~262k leaves but ~262GB of
        # output), computed once per distinct container (saturating
        # early), before rendering.
        _memo: dict[int, int] = {}
        _active: set[int] = set()
        _str_costs: dict[int, tuple[str, int]] = {}

        def _str_bytes(text: str) -> int:
            hit = _str_costs.get(id(text))
            if hit is not None and hit[0] is text:
                return hit[1]
            escaped = len(text) - len(_ESCAPED_CHARS.sub("", text))
            # Six bytes per escaped or non-ASCII character, twelve past the BMP.
            cost = 2 + len(text) + 5 * escaped + 6 * len(_ASTRAL_CHAR.findall(text))
            _str_costs[id(text)] = (text, cost)
            return cost

        def _expanded(item: Any, depth: int) -> int:
            if depth > _MAX_DEPTH:
                raise OverflowError("expanded size")
            if isinstance(item, str):
                return _str_bytes(item)
            if isinstance(item, Mapping):
                try:
                    entries = list(item.items())
                except Exception:
                    raise OverflowError("expanded size") from None
                children: Any = entries
            elif isinstance(item, (list, tuple)):
                children = list(item)
            elif isinstance(item, bool) or item is None:
                return 5
            elif isinstance(item, (int, float)):
                return 24
            else:
                return 8
            key = id(item)
            if key in _memo:
                return _memo[key]
            if key in _active:
                raise OverflowError("expanded size")
            _active.add(key)

            def add_child(total: int, child: Any) -> int:
                if isinstance(item, Mapping):
                    key_text, child_value = child
                    total += _str_bytes(key_text) if isinstance(key_text, str) else 8
                    total += _expanded(child_value, depth + 1)
                else:
                    total += _expanded(child, depth + 1)
                # Separator plus the newline+indent json.dumps emits.
                total += 2 * depth + 4
                if total > 1_000_000:
                    raise OverflowError("expanded size")
                return total

            total = reduce(add_child, children, 2)
            _active.discard(key)
            _memo[key] = total
            return total

        _expanded(value, 0)
        return json.dumps(value, indent=2, ensure_ascii=True, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError):
        # Non-JSON row values (sets, bytes, custom objects, nested
        # MappingProxy values) slip past the finite/i64 walks, which ignore
        # unknown types; dumps is where they surface.
        raise _input("invalid JSON") from None


def encode_reply_wire(reply: ReplyWire) -> bytes:
    """Render the reply wire object ``{"exit_code": n, "stdout": "..."}`` (no trailing newline)."""
    if not _is_int(reply.exit_code):
        raise _contract("reply exit_code must be an integer")
    if not (_I32_MIN <= reply.exit_code <= _I32_MAX):
        raise _contract("reply exit_code is out of range")
    if not isinstance(reply.stdout, str):
        raise _contract("reply stdout must be a string")
    return json.dumps(
        {"exit_code": reply.exit_code, "stdout": reply.stdout}, indent=2, ensure_ascii=True
    ).encode("utf-8")


def decode_reply_wire(data: bytes | str) -> ReplyWire:
    """Decode the reply wire object; anything but exactly the two fields is ``E-CONTRACT``."""
    value = _loads(
        data,
        code="E-CONTRACT",
        utf8_message="reply is not valid UTF-8",
        json_message="reply is not valid JSON",
    )
    if not isinstance(value, dict):
        raise _contract("reply must be a JSON object")
    if len(value) != 2:
        raise _contract("reply must hold exactly exit_code and stdout")
    exit_code = value.get("exit_code")
    if not _is_int(exit_code):
        raise _contract("reply exit_code must be an integer")
    if not (_I32_MIN <= exit_code <= _I32_MAX):
        raise _contract("reply exit_code is out of range")
    stdout = value.get("stdout")
    if not isinstance(stdout, str):
        raise _contract("reply stdout must be a string")
    return ReplyWire(exit_code=exit_code, stdout=stdout)
