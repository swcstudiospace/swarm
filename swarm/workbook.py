"""Workbook steps for lanes (Ultrathink E1-E3): fetch, verify, render, step protocol.

A workbook is an ordered list of steps a lane must work through in order. It is
identified by ``(digest, handle)``: the sha256 of the workbook bytes and the
registry handle that names it. Fetching is pluggable: the default fetch reads a
local file when the handle (or ``WorkbookRef.path``) names one, else asks the
substrate registry via ``substrate_client.rest_post`` when ``SUBSTRATE_URL``
is set, else is absent (fail-open: ``verify_workbook`` returns ``None``).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import substrate_client
from .errors import SwarmError, ErrorCode


@dataclass(frozen=True)
class WorkbookRef:
    digest: str
    handle: str
    path: str | None = None


@dataclass(frozen=True)
class WorkbookStep:
    id: str
    tools: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    checks: tuple[str, ...] = ()
    acceptance: str = ""
    #: Loop Contract guard names this step cites (SW-8). A citation is a
    #: contract claim: unknown names refuse at verify time, and the
    #: cited guards are evaluated by swarm.loop_contract.evaluate_guard
    #: when the step's state is recorded.
    guards: tuple[str, ...] = ()
    #: Step ids that must pass before this step may start (U29). Empty for a
    #: step with no prerequisites; unknown ids, self-dependencies and cycles
    #: refuse at verify time (see ``validate_step_dependencies``).
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class Workbook:
    ref: WorkbookRef
    steps: tuple[WorkbookStep, ...] = field(default_factory=tuple)


STEP_STATES = ("pending", "active", "started", "check-passed", "check-failed",
               "evidence-attached", "waived-by-gate")
# ``started`` is the W2-legacy alias of ``active``: it is kept (not renamed) so
# existing callers, stored notes and tests keep working, and it behaves exactly
# like ``active`` in every transition below.
PASS_STATES = ("check-passed", "evidence-attached")
# Legal step transitions. ``waived-by-gate`` is reachable from any other state
# only with a gate ref recorded (see ``transition``); the terminal states have
# no other outgoing transition.
STEP_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "pending": ("active", "started", "waived-by-gate"),
    "active": ("check-passed", "check-failed", "evidence-attached", "waived-by-gate"),
    "started": ("check-passed", "check-failed", "evidence-attached", "waived-by-gate"),
    "check-failed": ("active", "started", "waived-by-gate"),
    "check-passed": ("waived-by-gate",),
    "evidence-attached": ("waived-by-gate",),
    "waived-by-gate": (),
}
TERMINAL_STATES = ("check-passed", "evidence-attached", "waived-by-gate")


def transition(step_state_from: str, to: str, *, gate_ref: Any = None, entity_id: Any = None,
               step_id: Any = None, workbook_digest: Any = None, attempt: Any = None) -> str:
    """Enforce the STEP_TRANSITIONS table; returns ``to`` when legal.

    ``started`` behaves exactly like ``active`` (W2-legacy alias). A move to
    ``waived-by-gate`` is refused unless ``gate_ref`` names the waiving gate.
    Refusals are typed: E-INPUT for an unknown state, E-CONTRACT for an illegal
    pair or a missing gate ref. Pure: emits nothing, stores nothing.
    """
    if step_state_from not in STEP_STATES:
        raise SwarmError(ErrorCode.E_INPUT, f"workbook step: unknown state {step_state_from!r}")
    if to not in STEP_STATES:
        raise SwarmError(ErrorCode.E_INPUT, f"workbook step: unknown state {to!r}")
    if to == "waived-by-gate":
        # Preferred: same signed attestation as the real emit path.
        # entity_id/attempt may be omitted when the envelope itself
        # carries them (payload entity_id, attempt default 0).
        if isinstance(gate_ref, dict):
            from . import loop_contract as _lc_gate

            _ent = entity_id
            if not _ent:
                _env = gate_ref.get("envelope") if isinstance(gate_ref.get("envelope"), dict) else gate_ref
                _pl = _env.get("payload") if isinstance(_env, dict) else {}
                _ent = (_pl.get("entity_id") or _pl.get("task_id")) if isinstance(_pl, dict) else None
            if not _ent or not _lc_gate.gate_attested(
                    gate_ref, entity_id=_ent, workbook_digest=workbook_digest,
                    step_id=step_id, from_state=step_state_from, attempt=attempt):
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {step_state_from} -> waived-by-gate requires a gate ref: a signed gate-verdict attestation",
                )
        else:
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"workbook step {step_state_from} -> waived-by-gate requires a gate ref: a signed gate-verdict attestation bound to entity_id",
            )
    if to not in STEP_TRANSITIONS[step_state_from]:
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"workbook step {step_state_from} -> {to} is not a legal transition",
        )
    return to


def parse_workbook_ref(value: Any) -> WorkbookRef:
    """``'digest:handle'``, a dict with digest/handle (+optional path), or a WorkbookRef."""
    if isinstance(value, WorkbookRef):
        return value
    if isinstance(value, dict):
        digest = str(value.get("digest") or "").strip()
        handle = str(value.get("handle") or "").strip()
        path = value.get("path")
        if not digest or not handle:
            raise SwarmError(ErrorCode.E_INPUT, "workbook_ref needs both digest and handle")
        return WorkbookRef(digest=digest, handle=handle, path=str(path) if path else None)
    if isinstance(value, str) and ":" in value:
        digest, _, handle = value.partition(":")
        digest, handle = digest.strip(), handle.strip()
        if digest and handle:
            return WorkbookRef(digest=digest, handle=handle)
    raise SwarmError(ErrorCode.E_INPUT, f"invalid workbook ref {value!r}: expected 'digest:handle'")


def _object_pairs_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant {value!r}")


def _loads_strict(text: str) -> Any:
    return json.loads(
        text,
        object_pairs_hook=_object_pairs_no_duplicates,
        parse_constant=_reject_json_constant,
    )


def _workbook_bytes(raw: Any) -> bytes:
    if isinstance(raw, bytes):
        return raw
    if isinstance(raw, str):
        return raw.encode("utf-8")
    if isinstance(raw, (dict, list)):
        return json.dumps(raw, sort_keys=True, separators=(",", ":")).encode("utf-8")
    raise SwarmError(ErrorCode.E_INPUT, "workbook fetch returned non-bytes content")


_MAX_STEP_ENTRY_LEN = 1024


def _contains_control_characters(value: str) -> bool:
    # C0/C1 controls and Unicode line/paragraph separators break lines in
    # splitlines() and downstream parsers, so they are refused like CR/LF.
    # Bidi/format controls (Cf) can make rendered text differ from the
    # verified bytes, so they are refused on the same terms.
    return any(
        ord(ch) < 0x20
        or 0x7F <= ord(ch) <= 0x9F
        or ord(ch) in (0x061C, 0x200E, 0x200F, 0x2028, 0x2029)
        or 0x202A <= ord(ch) <= 0x202E
        or 0x2066 <= ord(ch) <= 0x2069
        for ch in value
    )


def _escape_control_characters(value: str) -> str:
    return "".join(
        f"\\u{ord(ch):04x}" if _contains_control_characters(ch) else ch
        for ch in value
    )


def _validate_step_text_fields(step: Any) -> None:
    """Refuse control characters / non-strings in every field render_brief interpolates.

    A directly constructed WorkbookStep bypasses verify_workbook, so
    validate_step_dependencies and render_brief share this check for
    acceptance and tools/skills/checks/guards (depends_on is checked by
    the caller as before).
    """
    if not isinstance(step.acceptance, str):
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"workbook step {step.id!r} acceptance must be a string",
        )
    if _contains_control_characters(step.acceptance):
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"workbook step {step.id!r} acceptance contains control characters",
        )
    if len(step.acceptance) > _MAX_STEP_ENTRY_LEN:
        raise SwarmError(
            ErrorCode.E_CONTRACT,
            f"workbook step {step.id!r} acceptance exceeds {_MAX_STEP_ENTRY_LEN} characters",
        )
    for field_name in ("tools", "skills", "checks", "guards"):
        values = getattr(step, field_name, ())
        if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"workbook step {step.id!r} field {field_name!r} must be a list of strings",
            )
        for entry in values:
            if not isinstance(entry, str):
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {step.id!r} field {field_name!r} entries must be strings, got {entry!r}",
                )
            if _contains_control_characters(entry):
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {step.id!r} field {field_name!r} entry {entry!r} contains control characters",
                )
            if len(entry) > _MAX_STEP_ENTRY_LEN:
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {step.id!r} field {field_name!r} entry exceeds {_MAX_STEP_ENTRY_LEN} characters",
                )


def validate_step_dependencies(steps: Any) -> None:
    """Refuse self-dependencies, unknown dependency ids and dependency cycles.

    Raises E-CONTRACT naming the offending step (and, for a cycle, the cycle
    path). The cycle report is deterministic: steps are visited in declared
    order and dependencies in declared order, so the same input always names
    the same cycle.
    """
    steps = tuple(steps)
    seen: set[str] = set()
    for step in steps:
        if not isinstance(step.id, str) or not step.id:
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                "workbook step id must be a non-empty string",
            )
        if _contains_control_characters(step.id):
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"workbook step id {step.id!r} contains control characters",
            )
        if len(step.id) > _MAX_STEP_ENTRY_LEN:
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"workbook step id exceeds {_MAX_STEP_ENTRY_LEN} characters",
            )
        _validate_step_text_fields(step)
        if step.id in seen:
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"workbook step {step.id!r} is duplicated (duplicate step id)",
            )
        seen.add(step.id)
        if isinstance(step.depends_on, (str, bytes)) or not isinstance(
            step.depends_on, (list, tuple)
        ):
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"workbook step {step.id} depends_on must be a list of step ids",
            )
        for dep in step.depends_on:
            if not isinstance(dep, str):
                raise SwarmError(
                    ErrorCode.E_INPUT,
                    f"workbook step {step.id!r} depends_on entries must be strings, got {dep!r}",
                )
            if _contains_control_characters(dep):
                raise SwarmError(
                    ErrorCode.E_INPUT,
                    f"workbook step {step.id!r} depends_on entries must not "
                    f"contain control characters, got {dep!r}",
                )
            if len(dep) > _MAX_STEP_ENTRY_LEN:
                raise SwarmError(
                    ErrorCode.E_INPUT,
                    f"workbook step {step.id!r} depends_on entries must be at most {_MAX_STEP_ENTRY_LEN} characters",
                )
    ids = seen
    for step in steps:
        for dep in step.depends_on:
            if dep == step.id:
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {step.id} depends on itself (self-dependency)",
                )
            if dep not in ids:
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {step.id} depends on unknown step {dep!r}",
                )
    by_id = {step.id: step for step in steps}
    state: dict[str, int] = {}  # absent/0 unvisited, 1 on stack, 2 done
    # Iterative DFS: an explicit iterator stack keeps a long dependency
    # chain from hitting the Python recursion limit (RecursionError).
    for step in steps:
        if state.get(step.id, 0) != 0:
            continue
        path: list[str] = [step.id]
        state[step.id] = 1
        todo: list[tuple[str, Any]] = [(step.id, iter(by_id[step.id].depends_on))]
        while todo:
            node, deps = todo[-1]
            pushed = False
            for dep in deps:
                if state.get(dep, 0) == 1:
                    cycle = path[path.index(dep):] + [dep]
                    raise SwarmError(
                        ErrorCode.E_CONTRACT,
                        "workbook step dependency cycle: " + " -> ".join(cycle),
                    )
                if state.get(dep, 0) == 0:
                    state[dep] = 1
                    path.append(dep)
                    todo.append((dep, iter(by_id[dep].depends_on)))
                    pushed = True
                    break
            if not pushed:
                todo.pop()
                path.pop()
                state[node] = 2


def serialize_workbook(workbook: Workbook) -> bytes:
    """Canonical workbook bytes for a Workbook (the inverse of the verify parse).

    ``depends_on`` is omitted when empty so legacy steps keep their
    pre-depends_on canonical bytes/digest; verify defaults it to ``()``.
    """
    steps_doc = []
    for step in workbook.steps:
        entry = {
            "id": step.id,
            "tools": list(step.tools),
            "skills": list(step.skills),
            "checks": list(step.checks),
            "acceptance": step.acceptance,
            "guards": list(step.guards),
        }
        if step.depends_on:
            entry["depends_on"] = list(step.depends_on)
        steps_doc.append(entry)
    doc = {"steps": steps_doc}
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _json_skip_ws(text: str, i: int) -> int:
    while i < len(text) and text[i] in " \t\r\n":
        i += 1
    return i


def _json_scan_string(text: str, i: int) -> int:
    j = i + 1
    while j < len(text):
        if text[j] == "\\":
            j += 2
            continue
        if text[j] == '"':
            return j + 1
        j += 1
    raise ValueError("unterminated string")


def _json_scan_value(text: str, i: int) -> int:
    i = _json_skip_ws(text, i)
    if i >= len(text):
        raise ValueError("unexpected end of JSON")
    if text[i] == '"':
        return _json_scan_string(text, i)
    if text[i] in "{[":
        stack: list[str] = []
        j = i
        while j < len(text):
            if text[j] == '"':
                j = _json_scan_string(text, j)
                continue
            if text[j] in "{[":
                stack.append("}" if text[j] == "{" else "]")
            elif text[j] in "}]":
                if not stack or stack[-1] != text[j]:
                    raise ValueError("mismatched container closer")
                stack.pop()
                if not stack:
                    return j + 1
            j += 1
        raise ValueError("unterminated container")
    j = i
    while j < len(text) and text[j] not in ",}] \t\r\n":
        j += 1
    return j


def _json_object_entries(text: str, start: int) -> tuple[list[tuple[str, int, int]], int]:
    """Top-level (key, value_start, value_end) entries of the object at ``start``."""
    if start < 0 or start >= len(text) or text[start] != "{":
        raise ValueError("expected object")
    entries: list[tuple[str, int, int]] = []
    i = _json_skip_ws(text, start + 1)
    if i < len(text) and text[i] == "}":
        return entries, i
    while True:
        i = _json_skip_ws(text, i)
        if text[i] != '"':
            raise ValueError("expected object key")
        key_end = _json_scan_string(text, i)
        key = json.loads(text[i:key_end])
        i = _json_skip_ws(text, key_end)
        if i >= len(text) or text[i] != ":":
            raise ValueError("expected ':' in object")
        value_start = _json_skip_ws(text, i + 1)
        value_end = _json_scan_value(text, value_start)
        entries.append((key, value_start, value_end))
        i = _json_skip_ws(text, value_end)
        if i < len(text) and text[i] == ",":
            i += 1
            continue
        if i < len(text) and text[i] == "}":
            return entries, i
        raise ValueError("expected ',' or '}' in object")


def _json_array_element_spans(text: str, start: int) -> list[tuple[int, int]]:
    if start < 0 or start >= len(text) or text[start] != "[":
        raise ValueError("expected array")
    spans: list[tuple[int, int]] = []
    i = _json_skip_ws(text, start + 1)
    if i < len(text) and text[i] == "]":
        return spans
    while True:
        elem_start = _json_skip_ws(text, i)
        elem_end = _json_scan_value(text, elem_start)
        spans.append((elem_start, elem_end))
        i = _json_skip_ws(text, elem_end)
        if i < len(text) and text[i] == ",":
            i += 1
            continue
        if i < len(text) and text[i] == "]":
            return spans
        raise ValueError("expected ',' or ']' in array")


_WORKBOOK_BACKFILL_MAX_BYTES = 16 * 1024 * 1024


def _nofollow_flag() -> int:
    flag = getattr(os, "O_NOFOLLOW", 0)
    if not flag:
        raise OSError("O_NOFOLLOW unavailable; refusing fail-open traversal")
    return flag


def _rename_exchange(dir_fd: int, a: str, b: str) -> bool:
    """Atomically exchange two names in dir_fd via renameat2(RENAME_EXCHANGE); False if unavailable."""
    try:
        import ctypes, platform, sys
        # renameat2 is Linux-only: syscall numbers/arch names are
        # meaningless on macOS/other platforms, so refuse (the caller
        # falls back to an atomic os.replace there).
        if platform.system() != "Linux" or not sys.platform.startswith("linux"):
            return False
        nr = {"x86_64": 316, "amd64": 316, "aarch64": 276, "arm64": 276, "riscv64": 276}.get(platform.machine().lower())
        if nr is None:
            return False
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.argtypes = [ctypes.c_long, ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        libc.syscall.restype = ctypes.c_long
        r = libc.syscall(nr, ctypes.c_int(dir_fd), ctypes.c_char_p(a.encode()), ctypes.c_int(dir_fd), ctypes.c_char_p(b.encode()), ctypes.c_uint(2))
        if r != 0:
            return False
        return True
    except Exception:
        return False


def _any_symlinked_prefix(path: Path, stop_at: Path | None = None) -> bool:
    """True if any component of ``path`` (lexically absolute) is a symlink.

    Checked on the unresolved path: resolving first would collapse a
    symlinked directory component into its target and hide the escape.
    Every component is checked, including ``stop_at`` itself and its
    ancestors: a boundary derived from the target path alone cannot
    distinguish a planted symlinked ancestor from a benign one, so no
    component is trusted as named. ``stop_at`` is accepted for call-site
    compatibility and ignored.
    """
    absolute = Path(os.path.abspath(path))
    prefix = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        prefix = prefix / part
        if prefix.is_symlink():
            return True
    return False


def _open_no_symlink_traversal(source: Path, stop_at: Path) -> int | None:
    """Open ``source`` by dirfd chain from ``stop_at``, refusing symlinks anywhere.

    ``stop_at`` is pinned first with every component ``O_NOFOLLOW``
    (see ``_open_pinned_directory``), then each directory component
    below it is opened relative to the previous directory fd with
    ``O_NOFOLLOW|O_DIRECTORY`` and the final file with ``O_NOFOLLOW``,
    so swapping an intermediate directory for a symlink after any
    pathname check cannot redirect the read: the opened directory
    inodes are pinned and a swapped-in symlink fails with ``ELOOP``.
    No component at or above ``stop_at`` is followed either.
    Returns the file fd, or ``None`` when traversal/open fails.
    """
    absolute = Path(os.path.abspath(source))
    stop = Path(os.path.abspath(stop_at))
    try:
        _pre_fd = _open_pinned_directory(stop)
        try:
            _pre_identity = _fstat_identity(_pre_fd)
        finally:
            os.close(_pre_fd)
    except OSError:
        return None
    if _any_symlinked_prefix(absolute):
        return None
    try:
        relative = absolute.relative_to(stop)
    except ValueError:
        return None
    if not relative.parts:
        return None
    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | _nofollow_flag()
    )
    dir_fds: list[int] = []
    file_fd = -1
    try:
        current_fd = _open_pinned_directory(stop)
        dir_fds.append(current_fd)
        if _fstat_identity(current_fd) != _pre_identity:
            raise OSError("stop_at changed during traversal")
        for part in relative.parts[:-1]:
            next_fd = os.open(part, dir_flags, dir_fd=current_fd)
            dir_fds.append(next_fd)
            current_fd = next_fd
        file_fd = os.open(
            relative.parts[-1],
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0),
            dir_fd=current_fd,
        )
        return file_fd
    except OSError:
        if file_fd != -1:
            try:
                os.close(file_fd)
            except OSError:
                pass
        return None
    finally:
        for fd in dir_fds:
            try:
                os.close(fd)
            except OSError:
                pass


def _open_pinned_directory(path: Path, stop_at: Path | None = None) -> int:
    """Open a directory by dirfd chain from the anchor, NOFOLLOW throughout.

    Every component, including the anchor and ``stop_at`` itself and its
    ancestors, is opened with ``O_NOFOLLOW``: a symlink planted at or
    above the named root fails closed instead of being pinned as the
    trusted root. ``stop_at`` is accepted for call-site compatibility
    and ignored. Raises OSError on failure; caller owns the fd.
    """
    absolute = Path(os.path.abspath(path))
    nofollow = _nofollow_flag()
    base_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fds: list[int] = []
    try:
        current_fd = os.open(absolute.anchor, base_flags | nofollow)
        fds.append(current_fd)
        for part in absolute.parts[1:]:
            next_fd = os.open(part, base_flags | nofollow, dir_fd=current_fd)
            fds.append(next_fd)
            current_fd = next_fd
        result = current_fd
        fds.remove(result)
        return result
    finally:
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass


def _fstat_identity(fd: int) -> tuple[int, int]:
    info = os.fstat(fd)
    return (info.st_dev, info.st_ino)


def _open_directory_relative(start_fd: int, parts: tuple[str, ...]) -> int | None:
    """Open ``parts`` below an already-pinned directory fd, O_NOFOLLOW per component.

    Returns a new fd the caller owns, or ``None`` on failure. The start fd
    stays owned by the caller, so a pathname swap above it cannot redirect
    the traversal.
    """
    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | _nofollow_flag()
    )
    fds: list[int] = []
    try:
        current_fd = os.dup(start_fd)
        fds.append(current_fd)
        for part in parts:
            next_fd = os.open(part, dir_flags, dir_fd=current_fd)
            fds.append(next_fd)
            current_fd = next_fd
        result = current_fd
        fds.remove(result)
        return result
    except OSError:
        return None
    finally:
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass


def _open_file_relative(start_fd: int, parts: tuple[str, ...]) -> int | None:
    """Open the final component of ``parts`` below a pinned directory fd, O_NOFOLLOW."""
    if not parts:
        return None
    dir_fd = _open_directory_relative(start_fd, parts[:-1])
    if dir_fd is None:
        return None
    try:
        return os.open(
            parts[-1],
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0),
            dir_fd=dir_fd,
        )
    except OSError:
        return None
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


def backfill_depends_on_file(path: Any) -> bool:
    """Add ``"depends_on": []`` to every step lacking the key; return True if changed.

    A file whose steps all carry the key is left untouched and returns False,
    so a second run is a byte-identical no-op. Handles a ``{"steps": [...]}``
    document and a bare step list. Unreadable or non-JSON input, a missing
    steps list, or a non-object step entry fails loud (E-INPUT). The resolved
    target must be a regular file inside the directory containing ``path`` at
    most ``_WORKBOOK_BACKFILL_MAX_BYTES`` bytes; a FIFO/device, an oversized
    file, or a symlink escaping that directory is refused (E-INPUT) before
    anything is read or replaced.

    Only the missing key is inserted into the existing text, so key order,
    whitespace/pretty-printing, non-ASCII characters and any trailing
    newline are preserved. The rewrite is atomic: the new text is written
    to a temporary file in the same directory and ``os.replace``d over the
    target, so a crash mid-write cannot corrupt the workbook.
    """
    target = Path(path)
    # Resolve once, up front: the atomic replace below writes through a
    # symlink to its real target, so that target must stay inside the tree
    # the caller named (the directory containing ``path``) and be a regular
    # file, checked again immediately before the replace.
    # Keep the allowed root lexical (unresolved): resolving it would
    # collapse a symlinked directory component (e.g. linkdir -> /outside)
    # into its target, making the resolved file look contained.
    _allowed_parent = Path(os.path.abspath(target)).parent
    # Boundary at the caller-named containing directory: ancestors above
    # it (e.g. a symlinked system /tmp) are traversed as named and pinned
    # by inode identity below, while the named directory itself and
    # anything below it are opened NOFOLLOW.
    _allowed_boundary = _allowed_parent
    if _any_symlinked_prefix(_allowed_parent, stop_at=_allowed_boundary):
        raise SwarmError(
            ErrorCode.E_INPUT,
            f"cannot backfill workbook {target}: path traverses a symlinked directory",
        )
    # Pin the caller-named lexical parent by dirfd chain and capture its
    # inode identity before resolving: a swap of an intermediate component
    # below the boundary after this pin makes later re-pins fail/mismatch.
    try:
        _pin_fd = _open_pinned_directory(_allowed_parent, stop_at=_allowed_boundary)
        try:
            _pinned_parent_identity = _fstat_identity(_pin_fd)
        finally:
            os.close(_pin_fd)
    except OSError as exc:
        raise SwarmError(
            ErrorCode.E_INPUT, f"cannot backfill workbook {target}: {exc}"
        ) from exc
    if _any_symlinked_prefix(_allowed_parent, stop_at=_allowed_boundary):
        raise SwarmError(
            ErrorCode.E_INPUT,
            f"cannot backfill workbook {target}: path traverses a symlinked directory",
        )
    try:
        write_target = target.resolve()
        allowed_root = _allowed_parent.resolve()
        # Anchor identity to the pre-resolve pinned lexical parent: if a
        # swap shifted the resolved root into another directory, its inode
        # differs from the pinned parent and the write is refused.
        _root_info = allowed_root.stat()
        if (_root_info.st_dev, _root_info.st_ino) != _pinned_parent_identity:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"cannot backfill workbook {target}: changed before replace",
            )
    except SwarmError:
        raise
    except (OSError, RuntimeError) as exc:
        raise SwarmError(
            ErrorCode.E_INPUT, f"cannot backfill workbook {target}: {exc}"
        ) from exc
    if write_target != allowed_root and allowed_root not in write_target.parents:
        raise SwarmError(
            ErrorCode.E_INPUT,
            f"cannot backfill workbook {target}: resolved path {write_target} "
            f"is outside {allowed_root}",
        )
    # Re-validate after resolve(): a swap between the pre-resolve pin and
    # resolve() must not make containment tautological. Re-pin the lexical
    # parent (O_NOFOLLOW below the anchor) and require the pre-resolve inode.
    if _any_symlinked_prefix(_allowed_parent, stop_at=_allowed_boundary):
        raise SwarmError(
            ErrorCode.E_INPUT,
            f"cannot backfill workbook {target}: path traverses a symlinked directory",
        )
    try:
        _repin_fd = _open_pinned_directory(_allowed_parent, stop_at=_allowed_boundary)
        try:
            _repin_identity = _fstat_identity(_repin_fd)
        finally:
            os.close(_repin_fd)
    except OSError as exc:
        raise SwarmError(
            ErrorCode.E_INPUT, f"cannot backfill workbook {target}: changed before replace"
        ) from exc
    if _repin_identity != _pinned_parent_identity:
        raise SwarmError(
            ErrorCode.E_INPUT,
            f"cannot backfill workbook {target}: changed before replace",
        )
    try:
        _rel_parts = write_target.relative_to(allowed_root).parts
    except ValueError as exc:
        raise SwarmError(
            ErrorCode.E_INPUT, f"cannot backfill workbook {target}: {exc}"
        ) from exc
    if not _rel_parts:
        raise SwarmError(
            ErrorCode.E_INPUT,
            f"cannot backfill workbook {target}: not a regular file",
        )
    try:
        if not stat.S_ISREG(write_target.lstat().st_mode):
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"cannot backfill workbook {target}: not a regular file",
            )
    except OSError as exc:
        raise SwarmError(
            ErrorCode.E_INPUT, f"cannot backfill workbook {target}: {exc}"
        ) from exc
    fd: int | None = -1
    try:
        # Re-pin the caller-named lexical parent and require the same
        # inode captured before resolving, then open the resolved target
        # relative to that pinned fd: a swapped intermediate symlink
        # fails (O_NOFOLLOW) or mismatches the pinned identity, so the
        # read can never be redirected to an outside file whose inode
        # would then be trusted.
        _parent_fd = _open_pinned_directory(_allowed_parent, stop_at=_allowed_boundary)
        try:
            if _fstat_identity(_parent_fd) != _pinned_parent_identity:
                raise SwarmError(
                    ErrorCode.E_INPUT,
                    f"cannot backfill workbook {target}: changed before replace",
                )
            fd = _open_file_relative(_parent_fd, _rel_parts)
        finally:
            try:
                os.close(_parent_fd)
            except OSError:
                pass
        if fd is None:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"cannot backfill workbook {target}: path traverses a symlinked directory "
                f"or is not a regular file",
            )
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"cannot backfill workbook {target}: not a regular file",
            )
        if info.st_nlink != 1:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"cannot backfill workbook {target}: hardlinked file refused",
            )
        if info.st_size > _WORKBOOK_BACKFILL_MAX_BYTES:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"cannot backfill workbook {target}: exceeds "
                f"{_WORKBOOK_BACKFILL_MAX_BYTES} bytes",
            )
        # Read to EOF in a loop: a single read may return short (signal
        # interruption, sparse/proc-like regular file) without the file
        # having changed. Growth/truncation during the read is then
        # detected by re-fstat on the same fd, not by length alone.
        _chunks: list[bytes] = []
        _total = 0
        while True:
            _chunk = os.read(fd, min(65536, _WORKBOOK_BACKFILL_MAX_BYTES + 1 - _total))
            if not _chunk:
                break
            _chunks.append(_chunk)
            _total += len(_chunk)
            if _total > _WORKBOOK_BACKFILL_MAX_BYTES:
                raise SwarmError(
                    ErrorCode.E_INPUT,
                    f"cannot backfill workbook {target}: exceeds "
                    f"{_WORKBOOK_BACKFILL_MAX_BYTES} bytes",
                )
        _after = os.fstat(fd)
        # Exclude ctime: the read may bump atime (relatime), which also
        # bumps ctime without the file having changed.
        if (
            _after.st_dev, _after.st_ino, _after.st_size, _after.st_mtime_ns
        ) != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns):
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"cannot backfill workbook {target}: changed while reading",
            )
        info = _after
        raw = b"".join(_chunks)
        os.close(fd)
        fd = -1
        raw_text = raw.decode("utf-8")
        doc = _loads_strict(raw_text)
    except SwarmError:
        raise
    except (OSError, UnicodeDecodeError, RecursionError, ValueError) as exc:
        raise SwarmError(
            ErrorCode.E_INPUT, f"cannot backfill workbook {target}: {exc}"
        ) from exc
    finally:
        if fd is not None and fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
    mode = stat.S_IMODE(info.st_mode)
    # Exclude ctime (as in the read-phase check): a metadata-only change
    # (chmod/xattr/link count) must not spuriously refuse the replace.
    identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    steps = doc.get("steps") if isinstance(doc, dict) else doc
    if not isinstance(steps, list):
        raise SwarmError(
            ErrorCode.E_INPUT, f"cannot backfill workbook {target}: no steps list"
        )
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"cannot backfill workbook {target}: step {index} is not an object",
            )
    missing = [i for i, step in enumerate(steps) if "depends_on" not in step]
    if not missing:
        return False
    try:
        doc_start = _json_skip_ws(raw_text, 0)
        if isinstance(doc, dict):
            entries, _ = _json_object_entries(raw_text, doc_start)
            steps_start = next(vs for k, vs, _ve in entries if k == "steps")
        else:
            steps_start = doc_start
        spans = _json_array_element_spans(raw_text, steps_start)
        if len(spans) != len(steps):
            raise ValueError("steps array span mismatch")
        insertions: list[tuple[int, str]] = []
        for index in missing:
            elem_start, _elem_end = spans[index]
            entries, close = _json_object_entries(raw_text, elem_start)
            if any(k == "depends_on" for k, _vs, _ve in entries):
                continue
            pos = close
            while pos > elem_start and raw_text[pos - 1] in " \t\r\n":
                pos -= 1
            fragment = '"depends_on": []' if raw_text[pos - 1] == "{" else ', "depends_on": []'
            insertions.append((pos, fragment))
        if len(insertions) != len(missing):
            raise ValueError("could not locate every step object to backfill")
        new_text = raw_text
        for pos, fragment in sorted(insertions, reverse=True):
            new_text = new_text[:pos] + fragment + new_text[pos:]
    except (ValueError, IndexError, StopIteration) as exc:
        raise SwarmError(
            ErrorCode.E_INPUT, f"cannot backfill workbook {target}: {exc}"
        ) from exc
    # Re-resolve and re-check immediately before replacing: a retargeted
    # path must still resolve to the same regular file that was read, so
    # the atomic replace cannot be redirected out of the named tree.
    try:
        if target.resolve() != write_target:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"cannot backfill workbook {target}: changed before replace",
            )
        current = write_target.lstat()
        if (
            not stat.S_ISREG(current.st_mode)
            or (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != identity
            or (write_target != allowed_root and allowed_root not in write_target.parents)
        ):
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"cannot backfill workbook {target}: changed before replace",
            )
    except OSError as exc:
        raise SwarmError(
            ErrorCode.E_INPUT, f"cannot backfill workbook {target}: {exc}"
        ) from exc
    tmp_name: str | None = None
    dir_fd: int | None = -1
    try:
        # Anchor the replace to an opened parent dirfd: renameat via dirfds
        # pins the directory inode, so swapping a path component for a
        # symlink after the identity check cannot redirect the replace
        # outside it, and rename never follows a swapped final symlink.
        _parent_fd = _open_pinned_directory(_allowed_parent, stop_at=_allowed_boundary)
        try:
            if _fstat_identity(_parent_fd) != _pinned_parent_identity:
                raise SwarmError(
                    ErrorCode.E_INPUT,
                    f"cannot backfill workbook {target}: changed before replace",
                )
            dir_fd = _open_directory_relative(_parent_fd, _rel_parts[:-1])
        finally:
            try:
                os.close(_parent_fd)
            except OSError:
                pass
        if dir_fd is None or dir_fd == -1:
            raise OSError("changed before replace")
        tmp_fd = -1
        for _attempt in range(100):
            tmp_name = f"{write_target.name}.{secrets.token_hex(16)}.tmp"
            try:
                tmp_fd = os.open(
                    tmp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                    dir_fd=dir_fd,
                )
                break
            except FileExistsError:
                continue
        if tmp_fd == -1:
            raise OSError("could not create temporary file for backfill")
        with os.fdopen(tmp_fd, "wb") as handle:
            tmp_fd = -1
            handle.write(new_text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
            if mode is not None:
                os.fchmod(handle.fileno(), mode)
        assert tmp_name is not None
        current = os.stat(write_target.name, dir_fd=dir_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(current.st_mode)
            or (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != identity
        ):
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"cannot backfill workbook {target}: changed before replace",
            )
        assert tmp_name is not None
        if _rename_exchange(dir_fd, tmp_name, write_target.name):
            # tmp_name now holds the previous destination: verify inode
            # identity and exact content before discarding it; on any
            # mismatch exchange back so the replacement is not kept.
            try:
                _old_fd = os.open(
                    tmp_name,
                    os.O_RDONLY
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_NONBLOCK", 0),
                    dir_fd=dir_fd,
                )
                try:
                    # Validate type/nlink/identity/size from fstat before
                    # reading: a FIFO swapped in must not block the open
                    # read path, and a huge file must not grow memory.
                    _old_info = os.fstat(_old_fd)
                    if (
                        not stat.S_ISREG(_old_info.st_mode)
                        or _old_info.st_nlink != 1
                        or _old_info.st_size > _WORKBOOK_BACKFILL_MAX_BYTES
                        or (_old_info.st_dev, _old_info.st_ino, _old_info.st_size, _old_info.st_mtime_ns) != identity
                    ):
                        _old_raw = None
                    else:
                        _old_chunks = []
                        _old_total = 0
                        while True:
                            _c = os.read(
                                _old_fd,
                                min(65536, _WORKBOOK_BACKFILL_MAX_BYTES + 1 - _old_total),
                            )
                            if not _c:
                                break
                            _old_chunks.append(_c)
                            _old_total += len(_c)
                            if _old_total > _WORKBOOK_BACKFILL_MAX_BYTES:
                                break
                        _old_raw = b"".join(_old_chunks) if _old_total <= _WORKBOOK_BACKFILL_MAX_BYTES else None
                finally:
                    os.close(_old_fd)
            except OSError:
                _old_info = None
                _old_raw = None
            if (
                _old_info is None
                or not stat.S_ISREG(_old_info.st_mode)
                or _old_info.st_nlink != 1
                or (_old_info.st_dev, _old_info.st_ino, _old_info.st_size, _old_info.st_mtime_ns) != identity
                or _old_raw != raw
            ):
                assert tmp_name is not None
                if not _rename_exchange(dir_fd, tmp_name, write_target.name):
                    preserved_name = tmp_name
                    tmp_name = None
                    raise SwarmError(ErrorCode.E_INPUT, f"cannot backfill workbook {target}: changed before replace; failed to restore original file, previous content preserved at {preserved_name}")
                raise SwarmError(ErrorCode.E_INPUT, f"cannot backfill workbook {target}: changed before replace")
            assert tmp_name is not None
            os.unlink(tmp_name, dir_fd=dir_fd)
            tmp_name = None
        else:
            # Fallback (non-Linux / no RENAME_EXCHANGE): preserve the
            # original inode under a hardlink backup, replace, then
            # verify the destination identity/content post-replace; on
            # any mismatch restore the backup (preserving whatever is
            # displaced aside) and fail, mirroring the exchange path.
            _new_bytes = new_text.encode("utf-8")
            assert tmp_name is not None
            _tmp_info = os.stat(tmp_name, dir_fd=dir_fd, follow_symlinks=False)
            _tmp_identity = (_tmp_info.st_dev, _tmp_info.st_ino)
            _backup_name: str | None = None
            for _attempt in range(100):
                _candidate = f"{write_target.name}.{secrets.token_hex(16)}.bak"
                try:
                    os.link(write_target.name, _candidate, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
                except FileExistsError:
                    continue
                _backup_name = _candidate
                break
            if _backup_name is None:
                raise OSError("could not preserve original file for backfill")
            _bak_info = os.stat(_backup_name, dir_fd=dir_fd, follow_symlinks=False)
            if not stat.S_ISREG(_bak_info.st_mode) or (_bak_info.st_dev, _bak_info.st_ino, _bak_info.st_size, _bak_info.st_mtime_ns) != identity:
                os.unlink(_backup_name, dir_fd=dir_fd)
                raise SwarmError(ErrorCode.E_INPUT, f"cannot backfill workbook {target}: changed before replace")
            try:
                assert tmp_name is not None
                os.replace(tmp_name, write_target.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except NotImplementedError as exc:
                try:
                    os.unlink(_backup_name, dir_fd=dir_fd)
                except OSError:
                    pass
                raise OSError("atomic replace unavailable on this platform") from exc
            tmp_name = None
            _verified = False
            try:
                _dst_fd = os.open(write_target.name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=dir_fd)
                try:
                    _dst_info = os.fstat(_dst_fd)
                    if stat.S_ISREG(_dst_info.st_mode) and (_dst_info.st_dev, _dst_info.st_ino) == _tmp_identity and _dst_info.st_size == len(_new_bytes):
                        _verified = os.read(_dst_fd, len(_new_bytes) + 1) == _new_bytes
                finally:
                    os.close(_dst_fd)
            except OSError:
                _verified = False
            if not _verified:
                _displaced: str | None = f"{write_target.name}.{secrets.token_hex(16)}.displaced"
                try:
                    assert _displaced is not None
                    os.rename(write_target.name, _displaced, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                except OSError:
                    _displaced = None
                try:
                    assert _backup_name is not None
                    os.rename(_backup_name, write_target.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                except OSError:
                    raise SwarmError(ErrorCode.E_INPUT, f"cannot backfill workbook {target}: changed before replace; failed to restore original file, previous content preserved at {_backup_name}")
                _backup_name = None
                raise SwarmError(ErrorCode.E_INPUT, f"cannot backfill workbook {target}: changed before replace" + (f"; displaced content preserved at {_displaced}" if _displaced else ""))
            os.unlink(_backup_name, dir_fd=dir_fd)
            _backup_name = None
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
    except SwarmError:
        raise
    except OSError as exc:
        raise SwarmError(
            ErrorCode.E_INPUT, f"cannot backfill workbook {target}: {exc}"
        ) from exc
    finally:
        if tmp_name is not None:
            try:
                if dir_fd is not None and dir_fd != -1:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                else:
                    os.unlink(tmp_name)
            except OSError:
                pass
        if dir_fd is not None and dir_fd != -1:
            try:
                os.close(dir_fd)
            except OSError:
                pass
    return True


_DEPENDENCY_PROSE = re.compile(r"\b(depends on|blocked by)\b", re.IGNORECASE)


def find_dependency_prose_candidates(paths: Any) -> list[dict[str, Any]]:
    """Scan markdown/text files for dependency prose; reads only, writes nothing.

    Returns one ``{path, line, text, match}`` dict per matching line, in file
    order (directories walk *.md/*.markdown/*.txt in sorted order).

    Callers must not pass untrusted roots: only regular files are read,
    symlinked directories and files are never followed (an explicitly
    passed symlink is skipped), and undecodable/binary or unreadable
    files are skipped rather than scanned with replacement characters.
    The returned ``text`` is the full matching line, so treat results as
    potentially sensitive content and do not log them verbatim for
    untrusted inputs.
    """
    files: list[tuple[Path, Path, Path]] = []
    for raw in paths:
        candidate = Path(raw)
        if candidate.is_symlink():
            continue
        absolute = Path(os.path.abspath(candidate))
        if candidate.is_dir():
            # Boundary at the caller-named root: ancestors above it
            # (e.g. a symlinked system /tmp) are traversed as named;
            # the root itself and below are opened NOFOLLOW.
            _boundary = absolute
            if _any_symlinked_prefix(absolute, stop_at=_boundary):
                continue
            stop_at = _boundary
            walked: list[Path] = []
            for root, dirs, names in os.walk(candidate, followlinks=False):
                root_path = Path(root)
                dirs[:] = sorted(
                    d for d in dirs if not (root_path / d).is_symlink()
                )
                for name in sorted(names):
                    p = root_path / name
                    if p.is_symlink() or p.suffix.lower() not in {".md", ".markdown", ".txt"}:
                        continue
                    try:
                        if not stat.S_ISREG(p.lstat().st_mode):
                            continue
                    except OSError:
                        continue
                    walked.append(p)
            for p in sorted(walked):
                files.append((p, Path(os.path.abspath(p)), stop_at))
        else:
            # Explicitly named file: boundary at its containing
            # directory; ancestors above it are traversed as named,
            # the directory itself and below are opened NOFOLLOW.
            _boundary = absolute.parent
            if _any_symlinked_prefix(absolute, stop_at=_boundary):
                continue
            files.append((candidate, absolute, _boundary))
    candidates: list[dict[str, Any]] = []
    for source, open_path, stop_at in files:
        # Open by dirfd chain pinned below stop_at (O_NOFOLLOW per
        # component): no pathname check-then-open window remains, so a
        # swapped-in symlinked intermediate directory or file fails
        # closed and is skipped instead of redirecting the read.
        if _any_symlinked_prefix(open_path, stop_at=stop_at):
            continue
        fd = _open_no_symlink_traversal(open_path, stop_at)
        if fd is None:
            continue
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_size > _WORKBOOK_BACKFILL_MAX_BYTES
            ):
                continue
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                raw = handle.read(_WORKBOOK_BACKFILL_MAX_BYTES + 1)
            if len(raw) > _WORKBOOK_BACKFILL_MAX_BYTES:
                continue
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        finally:
            if fd != -1:
                try:
                    os.close(fd)
                except OSError:
                    pass
        for lineno, line in enumerate(text.splitlines(), start=1):
            match = _DEPENDENCY_PROSE.search(line)
            if match:
                stripped = line.strip()
                if _contains_control_characters(stripped):
                    continue
                candidates.append({
                    "path": str(source),
                    "line": lineno,
                    "text": stripped,
                    "match": match.group(1).lower(),
                })
    return candidates


def format_prose_dependency_report(candidates: Any) -> str:
    """One ``path:line: text`` line per prose candidate."""
    return "\n".join(
        f"{_escape_control_characters(str(c['path']))}:{c['line']}: {_escape_control_characters(str(c['text']))}"
        for c in candidates
    )


def default_fetch(ref: WorkbookRef) -> bytes | None:
    """Local file when named, else the substrate registry when enabled, else absent (fail-open)."""
    candidates = [ref.path] if ref.path else []
    candidates.append(ref.handle)
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate).read_bytes()
    if substrate_client.enabled():
        reply = substrate_client.rest_post(f"/workbooks/{ref.handle}", {})
        if reply is None or reply[0] != 200 or not reply[1]:
            return None
        return reply[1].encode("utf-8")
    return None


def verify_workbook(ref: Any, fetch: Callable[[WorkbookRef], Any] | None = None) -> Workbook | None:
    """Fetch and verify a workbook: ``None`` when absent (fail-open), else a Workbook.

    Raises E-CONTRACT when the fetched bytes do not hash to ``ref.digest``.
    ``fetch`` maps a WorkbookRef to the workbook bytes (or ``None`` when absent).
    """
    ref = parse_workbook_ref(ref)
    raw = fetch(ref) if fetch is not None else default_fetch(ref)
    if raw is None:
        return None
    body = _workbook_bytes(raw)
    digest = hashlib.sha256(body).hexdigest()
    if digest != ref.digest:
        raise SwarmError(ErrorCode.E_CONTRACT, f"workbook digest mismatch: {ref.digest}")
    try:
        doc = _loads_strict(body.decode("utf-8"))
    except (RecursionError, UnicodeDecodeError, ValueError) as exc:
        raise SwarmError(ErrorCode.E_INPUT, f"invalid workbook JSON: {exc}") from exc
    steps_raw = doc.get("steps", []) if isinstance(doc, dict) else doc
    if not isinstance(steps_raw, list):
        raise SwarmError(ErrorCode.E_INPUT, "workbook steps must be a list")

    def str_list(step: Any, field_name: str) -> tuple[str, ...]:
        value = step.get(field_name, [])
        if value is None:
            return ()
        if not isinstance(value, list):
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"workbook step {step.get('id')!r} field {field_name!r} must be a list of strings",
            )
        result: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise SwarmError(
                    ErrorCode.E_INPUT,
                    f"workbook step {step.get('id')!r} field {field_name!r} entries must be strings, got {item!r}",
                )
            if _contains_control_characters(item):
                raise SwarmError(ErrorCode.E_INPUT, f"workbook step {step.get('id')!r} field {field_name!r} entries must not contain control characters, got {item!r}")
            if len(item) > _MAX_STEP_ENTRY_LEN:
                raise SwarmError(ErrorCode.E_INPUT, f"workbook step {step.get('id')!r} field {field_name!r} entries must be at most {_MAX_STEP_ENTRY_LEN} characters")
            result.append(item)
        return tuple(result)

    def coerced_str_list(step: Any, field_name: str) -> tuple[str, ...]:
        # Legacy fields (tools/skills/checks) predate strict typing:
        # earlier producers coerced entries via str(...), so keep loading
        # them (e.g. tools [123] -> ("123",)) instead of failing existing
        # workbooks. depends_on stays strict via str_list above.
        value = step.get(field_name, [])
        if value is None:
            return ()
        if not isinstance(value, (list, tuple)):
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"workbook step {step.get('id')!r} field {field_name!r} must be a list of strings",
            )
        coerced: list[str] = []
        for item in value:
            if isinstance(item, bool) or item is None or not isinstance(item, (str, int)):
                raise SwarmError(
                    ErrorCode.E_INPUT,
                    f"workbook step {step.get('id')!r} field {field_name!r} entries must be strings, got {item!r}",
                )
            if isinstance(item, int) and (item < 0 or len(str(item)) > 20):
                raise SwarmError(ErrorCode.E_INPUT, f"workbook step {step.get('id')!r} field {field_name!r} entries must be non-negative integers of at most 20 digits, got {item!r}")
            entry = item if isinstance(item, str) else str(item)
            if _contains_control_characters(entry):
                raise SwarmError(ErrorCode.E_INPUT, f"workbook step {step.get('id')!r} field {field_name!r} entries must not contain control characters, got {entry!r}")
            if len(entry) > _MAX_STEP_ENTRY_LEN:
                raise SwarmError(ErrorCode.E_INPUT, f"workbook step {step.get('id')!r} field {field_name!r} entries must be at most {_MAX_STEP_ENTRY_LEN} characters")
            coerced.append(entry)
        return tuple(coerced)

    parsed_steps: list[WorkbookStep] = []
    for s in steps_raw:
        if not isinstance(s, dict):
            raise SwarmError(
                ErrorCode.E_INPUT, "workbook step needs a non-empty string id"
            )
        raw_id = s.get("id")
        if not isinstance(raw_id, str) or not raw_id:
            raise SwarmError(
                ErrorCode.E_INPUT, "workbook step needs a non-empty string id"
            )
        if _contains_control_characters(raw_id):
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"workbook step id {raw_id!r} must not contain control characters",
            )
        if len(raw_id) > _MAX_STEP_ENTRY_LEN:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"workbook step id exceeds {_MAX_STEP_ENTRY_LEN} characters",
            )
        step_id = raw_id
        raw_acceptance = s.get("acceptance", "")
        if raw_acceptance is None:
            raw_acceptance = ""
        if isinstance(raw_acceptance, bool) or not isinstance(raw_acceptance, (str, int)):
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"workbook step {step_id!r} field 'acceptance' must be a string, got {raw_acceptance!r}",
            )
        if isinstance(raw_acceptance, int) and (raw_acceptance < 0 or len(str(raw_acceptance)) > 20):
            raise SwarmError(ErrorCode.E_INPUT, f"workbook step {step_id!r} field 'acceptance' must be a non-negative integer of at most 20 digits, got {raw_acceptance!r}")
        acceptance = raw_acceptance if isinstance(raw_acceptance, str) else str(raw_acceptance)
        if _contains_control_characters(acceptance):
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"workbook step {step_id!r} field 'acceptance' must not "
                "contain control characters",
            )
        if len(acceptance) > _MAX_STEP_ENTRY_LEN:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"workbook step {step_id!r} field 'acceptance' must be at most {_MAX_STEP_ENTRY_LEN} characters",
            )
        parsed_steps.append(
            WorkbookStep(
                id=step_id,
                tools=coerced_str_list(s, "tools"),
                skills=coerced_str_list(s, "skills"),
                checks=coerced_str_list(s, "checks"),
                acceptance=acceptance,
                guards=str_list(s, "guards"),
                depends_on=str_list(s, "depends_on"),
            )
        )
    steps = tuple(parsed_steps)
    from . import loop_contract

    for step in steps:
        for guard in step.guards:
            if guard not in loop_contract.GUARD_CATALOGUE:
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {step.id} cites unknown guard {guard!r}; "
                    f"known: {sorted(loop_contract.GUARD_CATALOGUE)}",
                )
    validate_step_dependencies(steps)
    return Workbook(ref=ref, steps=steps)


def _manifest_agents(manifest: Any) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """(agents, baseline_tools, baseline_skills) from a roster list, a roster document,
    or a single agent dict."""
    if isinstance(manifest, dict) and "agents" in manifest:
        baseline = manifest.get("shared_baseline") or {}
        shared = manifest.get("shared_tools") or []
        return (
            list(manifest["agents"]),
            list(baseline.get("tools", []) or [])
            + [t.get("name", "") for t in shared if isinstance(t, dict)],
            list(baseline.get("skills", []) or []),
        )
    if isinstance(manifest, dict) and "id" in manifest:
        return [manifest], [], []
    return list(manifest or []), [], []


def allowed_tools(manifest: Any) -> set[str]:
    agents, baseline, _ = _manifest_agents(manifest)
    names = set(baseline)
    for agent in agents:
        names.update(str(t) for t in agent.get("tools", []) or [])
        for tool in agent.get("registered_tools", []) or []:
            if isinstance(tool, dict) and tool.get("name"):
                names.add(str(tool["name"]))
            elif isinstance(tool, str):
                names.add(tool)
        names.update(str(t) for t in agent.get("skills", []) or [])
    names.discard("")
    return names


def allowed_skills(manifest: Any) -> set[str]:
    agents, _, baseline_skills = _manifest_agents(manifest)
    names = set(baseline_skills)
    for agent in agents:
        names.update(str(t) for t in agent.get("skills", []) or [])
        for skill in agent.get("skills_list", []) or []:
            names.add(str(skill))
    names.discard("")
    return names


def render_brief(workbook: Workbook | None, agents_manifest: Any) -> str:
    """Render the workbook steps in order; refuse a step demanding a tool outside policy.

    ``agents_manifest`` is the agents.json roster (a list, a document, or one agent).
    Raises E-CONTRACT naming the step id for any tool (or skill) outside that policy.
    """
    if workbook is None:
        return ""
    tools_ok = allowed_tools(agents_manifest)
    skills_ok = allowed_skills(agents_manifest)
    # When the manifest names no tools at all there is no policy to check against.
    lines = []
    for step in workbook.steps:
        if not isinstance(step.id, str) or not step.id or _contains_control_characters(step.id) or len(step.id) > _MAX_STEP_ENTRY_LEN:
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"workbook step id {step.id!r} must not contain control characters",
            )
        _validate_step_text_fields(step)
        if isinstance(step.depends_on, (str, bytes)) or not isinstance(step.depends_on, (list, tuple)):
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"workbook step {step.id} depends_on must be a list of step ids",
            )
        for _dep in step.depends_on:
            if not isinstance(_dep, str) or _contains_control_characters(_dep) or len(_dep) > _MAX_STEP_ENTRY_LEN:
                raise SwarmError(ErrorCode.E_CONTRACT, f"workbook step {step.id!r} depends_on entry {_dep!r} contains control characters")
        for tool in step.tools:
            if tools_ok and tool not in tools_ok:
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {step.id} requires tool {tool} outside policy",
                )
        for skill in step.skills:
            if skills_ok and skill not in skills_ok:
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {step.id} requires skill {skill} outside policy",
                )
        lines.append(
            f"Step {step.id}: tools={list(step.tools)} skills={list(step.skills)} "
            f"checks={list(step.checks)} acceptance={step.acceptance} guards={list(step.guards)} "
            f"depends_on={list(step.depends_on)}"
        )
    return "\n".join(lines)


def step_key(digest: str | None, step_id: str) -> str:
    return f"{digest}:{step_id}" if digest else step_id


def validate_workbook_steps(result_steps: Any, recorded: Any, digest: str | None = None,
                            expected_order: Any = None, attempt: Any = None) -> dict[str, Any]:
    """Step protocol: evidence for passing steps, sequential order; returns the merged state.

    ``result_steps`` is the result's ``workbook_steps`` list, ``recorded`` the task
    notes ``workbook_steps`` state (a ``{(digest:)?step_id: {step_id, state, evidence, digest}}``
    dict). ``expected_order`` (the plan-time ``workbook_step_ids``) pins the workbook's
    step order: a ``check-passed``/``evidence-attached`` step must carry evidence and every
    predecessor in that order (or, without one, in the merged order) must already be passing;
    otherwise E-CONTRACT naming the step. Returns a new dict; no error means it may be stored.
    """
    merged: dict[str, Any] = {}
    if isinstance(recorded, dict):
        for key, entry in recorded.items():
            if isinstance(entry, dict):
                merged[str(key)] = dict(entry)
    elif isinstance(recorded, list):
        for entry in recorded:
            if isinstance(entry, dict):
                merged[step_key(entry.get("digest") or digest, str(entry.get("step_id") or ""))] = dict(entry)
    if not isinstance(result_steps, list):
        raise SwarmError(ErrorCode.E_INPUT, "workbook_steps must be a list")
    before_states = {key: entry.get("state") for key, entry in merged.items()}
    before_attempts = {key: entry.get("attempt") for key, entry in merged.items()}
    result_keys: set[str] = set()
    # Merge in result order first so sequential checks see one ordered view.
    for entry in result_steps:
        if not isinstance(entry, dict) or not entry.get("step_id"):
            raise SwarmError(ErrorCode.E_INPUT, "each workbook_steps entry needs a step_id")
        state = str(entry.get("state") or "")
        if state not in STEP_STATES:
            raise SwarmError(
                ErrorCode.E_INPUT,
                f"workbook step {entry['step_id']}: unknown state {state!r}",
            )
        entry_digest = str(entry.get("digest") or digest or "")
        # Authoritative attempt (server-side, when supplied) overrides any
        # agent-supplied entry attempt; downstream emit paths read it here.
        if attempt is not None:
            entry["attempt"] = attempt
        key = step_key(entry_digest or None, str(entry["step_id"]))
        result_keys.add(key)
        merged[key] = {
            "step_id": str(entry["step_id"]),
            "state": state,
            "evidence": entry.get("evidence"),
            "gate_ref": entry.get("gate_ref"),
            "digest": entry_digest,
            "guards": [str(g) for g in entry.get("guards", []) or []],
            "attempt": entry.get("attempt") if entry.get("attempt") is not None else 0,
        }
    # Order: expected (plan-time) step order first, then anything else in merged order.
    keys = list(merged)
    ordered: list[str] = []
    if isinstance(expected_order, list):
        for step_id in expected_order:
            for key in keys:
                if merged[key].get("step_id") == str(step_id) and key not in ordered:
                    ordered.append(key)
    ordered += [key for key in keys if key not in ordered]
    keys = ordered
    position = {key: i for i, key in enumerate(keys)}
    for key in keys:
        entry = merged[key]
        state = entry.get("state")
        if (key in before_states and before_states.get(key) == state
                and key not in result_keys):
            continue  # not re-submitted by this result: keep the recorded verdict.
            # A step re-submitted in this result (even at the same state) is
            # re-attested below: fresh evidence/gate + current attempt.
        if state == "waived-by-gate" and before_states.get(key) is None:
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"workbook step {entry.get('step_id')} cannot be created directly in waived-by-gate: a gate waives an existing step",
            )
        if state == "waived-by-gate":
            from . import loop_contract as _lc_gate2

            _wb_dig, _wb_step = _lc_gate2._entity_gate_binding(key)
            _auth_dig = digest or _wb_dig
            if digest and entry.get("digest") and str(entry.get("digest")) != str(digest):
                raise SwarmError(ErrorCode.E_CONTRACT, f"workbook step {entry.get('step_id')} digest does not match authoritative workbook digest")
            if not _lc_gate2.gate_attested(entry.get("gate_ref"), entity_id=key,
                                            workbook_digest=_auth_dig,
                                            step_id=_wb_step or entry.get("step_id"),
                                            from_state=before_states.get(key),
                                            attempt=entry.get("attempt")):
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {entry.get('step_id')} requires a signed gate-verdict attestation for state waived-by-gate",
                )
        if state not in PASS_STATES:
            continue
        if isinstance(expected_order, list) and str(entry.get("step_id")) in [str(s) for s in expected_order]:
            step_ids = [str(s) for s in expected_order]
            for prior_id in step_ids[: step_ids.index(str(entry.get("step_id")))]:
                if not any(merged[k].get("step_id") == prior_id and merged[k].get("state") in PASS_STATES for k in merged):
                    raise SwarmError(
                        ErrorCode.E_CONTRACT,
                        f"workbook step {entry.get('step_id')} cannot be {state}: prior step "
                        f"{prior_id} is not check-passed/evidence-attached",
                    )
        from . import loop_contract as _lc_ev

        _ev_wb, _ev_step = _lc_ev._entity_gate_binding(key)
        if digest and entry.get("digest") and str(entry.get("digest")) != str(digest):
            raise SwarmError(ErrorCode.E_CONTRACT, f"workbook step {entry.get('step_id')} digest does not match authoritative workbook digest")
        if not _lc_ev.evidence_attested(entry.get("evidence"), entity_id=key,
                                         workbook_digest=digest or _ev_wb,
                                         step_id=_ev_step or entry.get("step_id"),
                                         attempt=entry.get("attempt")):
            raise SwarmError(
                ErrorCode.E_CONTRACT,
                f"workbook step {entry.get('step_id')} requires evidence for state {state}",
            )
        for prior in keys[: position[key]]:
            if merged[prior].get("state") not in PASS_STATES:
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {entry.get('step_id')} cannot be {state}: prior step "
                    f"{merged[prior].get('step_id')} is not check-passed/evidence-attached",
                )
    # SW-8: guards cited by a recorded step are evaluated through the
    # registry's definition (swarm.loop_contract.evaluate_guard) — the
    # same verdict any other layer reaches from the same spec.
    from . import loop_contract as _lc

    for key in keys:
        entry = merged[key]
        if key in before_states and before_states.get(key) == entry.get("state") and key not in result_keys:
            continue  # not re-submitted: guard verdicts were settled when recorded
        cited = entry.get("guards") or []
        if not cited:
            continue
        context = {
            "entity_id": key,
            "state": entry.get("state"),
            "evidence": entry.get("evidence"),
            "prior_states": [merged[k].get("state") for k in keys[: position[key]]],
            "verdict": entry.get("state"),
            "attempt": entry.get("attempt") if entry.get("attempt") is not None else 0,
        }
        for guard in cited:
            verdict = _lc.evaluate_guard(str(guard), context)
            if verdict["verdict"] == "fail":
                raise SwarmError(
                    ErrorCode.E_CONTRACT,
                    f"workbook step {entry.get('step_id')} guard {guard} failed: {verdict['reason']}",
                )

    from . import loop_contract

    # Pre-validate every emission before emitting any: a late
    # SwarmError must not leave earlier events emitted while the
    # merged state is discarded.
    for entry in result_steps:
        _k = step_key(str(entry.get("digest") or digest or "") or None, str(entry["step_id"]))
        _ns = str(entry.get("state") or "")
        if before_states.get(_k) != _ns:
            loop_contract.validate_event(loop_contract.build_transition_event(
                table="swarm.workbook", entity_kind="workbook-step", entity_id=_k,
                frm=before_states.get(_k), to=_ns, evidence=entry.get("evidence"),
                gate_ref=entry.get("gate_ref"), attempt=entry.get("attempt"),
                guards=("workbook.evidence-required", "workbook.sequential-order")
                if _ns in PASS_STATES else ()))
    for entry in result_steps:
        key = step_key(str(entry.get("digest") or digest or "") or None, str(entry["step_id"]))
        new_state = str(entry.get("state") or "")
        if before_states.get(key) != new_state:
            # Fail-closed: a SwarmError from emit_transition surfaces and
            # the merged state is not returned as accepted.
            _drop_before = loop_contract.dropped_events()
            _emitted = loop_contract.emit_transition(
                table="swarm.workbook", entity_kind="workbook-step", entity_id=key,
                frm=before_states.get(key), to=new_state,
                evidence=entry.get("evidence"),
                gate_ref=entry.get("gate_ref"),
                attempt=entry.get("attempt"),
                guards=("workbook.evidence-required", "workbook.sequential-order")
                if new_state in PASS_STATES else (),
            )
            if _emitted is None or loop_contract.dropped_events() != _drop_before:
                raise SwarmError(ErrorCode.E_CONTRACT, f"workbook step {key} transition audit event was dropped; refusing to record merged state without audit trail")
    return merged


def rework_delta(recorded: Any) -> dict[str, Any]:
    """On rework, passed steps' evidence stands; failed/pending steps are dropped."""
    if not isinstance(recorded, dict):
        return {}
    return {key: dict(entry) for key, entry in recorded.items()
            if isinstance(entry, dict) and entry.get("state") in PASS_STATES}
