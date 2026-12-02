"""Build-output ceiling policy (Phase 5, Python mirror of the Rust ceiling).

Winner (Phase 5.3 / runbook ``Build artifact policy``): per-worktree
``target/`` dirs with a hard ceiling and LRU eviction of idle build output.
This module is the measurement / decision / eviction surface for that
policy; it never touches source files and never evicts a running build.

Semantics mirrored from ``crates/gsd-scheduler/src/build_ceiling.rs``:

* free ``> 20 GiB``  -> ``Normal`` (admit normally, no throttle);
* free ``<= 20 GiB`` -> ``Warn`` (advisory + halved parallelism);
* free ``<= 10 GiB`` -> refuse band: ``would_refuse`` is always reported,
  and new builds are actually refused only when enforcement is armed.
  Enforcement defaults off (``WarnOnly`` in Rust); the script layer arms
  it from ``SWARM_BUILD_ENFORCE=1`` -- this module's default never does.

Accounting has no double-count (Phase 5.3): per-worktree ``target/`` dirs
are disjoint by construction and a shared cache (default ``~/.cargo``)
is counted *once* globally, never attributed per worktree.
"""
from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

try:  # POSIX flock probe for the running-build check; absent elsewhere.
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

__all__ = [
    "BYTES_PER_GIB",
    "GIB",
    "WARN_FREE_BYTES",
    "REFUSE_FREE_BYTES",
    "DEFAULT_WARN_FREE_BYTES",
    "DEFAULT_REFUSE_FREE_BYTES",
    "measure_build_output",
    "ceiling_decision",
    "eviction_plan",
    "execute_eviction",
    "is_running_build",
    "default_running_check",
    "dir_size_bytes",
]

#: Bytes in one GiB; bands are expressed through this, mirroring host_admission.
BYTES_PER_GIB = 1024 * 1024 * 1024
GIB = BYTES_PER_GIB

#: Free-space warn line (Rust ``CeilingLevel::Warn`` trips at ``<=`` this).
WARN_FREE_BYTES = 20 * BYTES_PER_GIB
#: Free-space refuse line (Rust ``CeilingLevel::Refuse`` trips at ``<=`` this).
REFUSE_FREE_BYTES = 10 * BYTES_PER_GIB
DEFAULT_WARN_FREE_BYTES = WARN_FREE_BYTES
DEFAULT_REFUSE_FREE_BYTES = REFUSE_FREE_BYTES


# ---------------------------------------------------------------------------
# Size measurement (only <worktree>/target, never source)
# ---------------------------------------------------------------------------

def dir_size_bytes(path: str | Path) -> int:
    """Bytes of regular files under ``path``, without following symlinks."""
    root = Path(path)
    if not root.exists() or root.is_symlink():
        return 0
    total = 0
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode) and not entry.is_symlink():
                stack.append(Path(entry.path))
            elif stat.S_ISREG(st.st_mode):
                total += int(st.st_size)
    return total


def _worktree_path(item: Any) -> Path:
    if isinstance(item, Mapping):
        raw = item.get("path") or item.get("worktree") or item.get("root") or item.get("wt")
    else:
        raw = getattr(item, "path", item)
    return Path(str(raw))


def measure_build_output(worktrees: Iterable[Any], shared_cache: Any = None, *,
                         shared_cache_path: Any = None) -> dict[str, Any]:
    """Measure per-worktree ``target/`` bytes plus the shared cache, once.

    ``worktrees`` items are paths (``str``/``Path``) or mappings carrying a
    ``path``/``worktree`` key. Only ``<worktree>/target`` is walked -- source
    files in the worktree are never counted. ``shared_cache`` may be a path
    (walked if it exists), an ``int`` byte count, or ``None`` for the default
    ``~/.cargo`` when it exists (0 otherwise). The shared cache contributes
    to ``total_accounted`` exactly once, regardless of worktree count.
    """
    shared_arg = shared_cache_path if shared_cache_path is not None else shared_cache
    if isinstance(shared_arg, bool):  # bool is an int subclass; never a byte count here
        shared_bytes, shared_path = 0, None
    elif isinstance(shared_arg, int):
        shared_bytes, shared_path = int(shared_arg), None
    elif shared_arg is not None:
        shared_path = Path(str(shared_arg)).expanduser()
        shared_bytes = dir_size_bytes(shared_path) if shared_path.exists() else 0
    else:
        default = Path.home() / ".cargo"
        shared_path = default if default.exists() else None
        shared_bytes = dir_size_bytes(default) if default.exists() else 0

    per_worktree: list[dict[str, Any]] = []
    total_worktree = 0
    for item in worktrees or []:
        wt = _worktree_path(item)
        target = wt / "target"
        size = dir_size_bytes(target) if target.is_dir() and not target.is_symlink() else 0
        total_worktree += size
        per_worktree.append({
            "path": str(wt),
            "target": str(target),
            "target_bytes": size,
            "bytes": size,
        })
    total_accounted = total_worktree + shared_bytes
    return {
        "worktrees": per_worktree,
        "per_worktree": per_worktree,
        "shared_cache": str(shared_path) if shared_path is not None else None,
        "shared_cache_bytes": shared_bytes,
        "total_worktree_bytes": total_worktree,
        "total_accounted": total_accounted,
        "total_accounted_bytes": total_accounted,
    }


# ---------------------------------------------------------------------------
# Ceiling decision (mirrors Rust `decide` bands; refusal gated by `enforce`)
# ---------------------------------------------------------------------------

def ceiling_decision(free_bytes: int, total_bytes: int, *, enforce: bool = False,
                     warn_free_bytes: int = WARN_FREE_BYTES,
                     refuse_free_bytes: int = REFUSE_FREE_BYTES) -> dict[str, Any]:
    """Classify one free-space reading against the 20/10 GiB bands.

    Bands trip at ``<=`` (at the line), exactly as in Rust. ``enforce``
    arms the refuse band: at/below 10 GiB ``would_refuse`` is always true,
    but ``refused``/``refuse_new_builds`` only become true with
    ``enforce=True``. Module default is warn-only; callers (the script)
    read ``SWARM_BUILD_ENFORCE=1`` to arm enforcement.
    """
    free, total = int(free_bytes), int(total_bytes)
    warn_b, refuse_b = int(warn_free_bytes), int(refuse_free_bytes)
    free_pct = (100.0 * free / total) if total > 0 else 0.0
    if free <= refuse_b:
        level = "Refuse"
    elif free <= warn_b:
        level = "Warn"
    else:
        level = "Normal"
    warn_active = level != "Normal"
    would_refuse = level == "Refuse"
    refused = bool(would_refuse and enforce)
    divisor = 2 if warn_active else 1
    if level == "Refuse":
        reason = (f"ceiling:refuse:free_bytes={free}:free_pct={free_pct:.1f}"
                  f":refuse_bytes={refuse_b}") if refused else (
                  f"ceiling:would-refuse:free_bytes={free}:free_pct={free_pct:.1f}"
                  f":refuse_bytes={refuse_b}:enforcement=warn-only")
    elif level == "Warn":
        reason = (f"ceiling:warn:free_bytes={free}:free_pct={free_pct:.1f}"
                  f":warn_bytes={warn_b}")
    else:
        reason = f"ceiling:normal:free_bytes={free}:free_pct={free_pct:.1f}"
    return {
        "level": level,
        "band": level,
        "warn_active": warn_active,
        "throttle": warn_active,
        "throttled": warn_active,
        "throttle_divisor": divisor,
        "would_refuse": would_refuse,
        "refused": refused,
        "refuse_new_builds": refused,
        "enforce": bool(enforce),
        "free_bytes": free,
        "total_bytes": total,
        "free_pct": free_pct,
        "warn_free_bytes": warn_b,
        "refuse_free_bytes": refuse_b,
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# Eviction planning (LRU, idle only, running builds never planned)
# ---------------------------------------------------------------------------

def _entry_target_bytes(entry: Mapping[str, Any]) -> int:
    for key in ("target_bytes", "size_bytes", "bytes", "target_size"):
        if entry.get(key) is not None:
            return int(entry[key])
    return 0


def _entry_last_activity(entry: Mapping[str, Any]) -> float:
    for key in ("last_activity", "last_activity_epoch", "last_use_epoch_secs",
                "last_use", "last_activity_secs", "mtime"):
        if entry.get(key) is not None:
            return float(entry[key])
    return 0.0


def _entry_running(entry: Mapping[str, Any]) -> bool:
    for key in ("running_build", "has_live_holder", "live_holder", "running", "is_running"):
        if entry.get(key):
            return True
    return False


def _entry_idle(entry: Mapping[str, Any]) -> bool:
    if _entry_running(entry):
        return False
    if isinstance(entry.get("idle"), bool):
        return bool(entry["idle"])
    state = entry.get("state") or entry.get("status")
    if isinstance(state, str) and state:
        return state.lower() in ("idle", "eligible", "inactive")
    if isinstance(entry.get("eligible"), bool):
        return bool(entry["eligible"])
    if entry.get("live_cwd"):
        return False
    return True


def eviction_plan(entries: Iterable[Mapping[str, Any]], ceiling_bytes: int) -> list[dict[str, Any]]:
    """LRU eviction plan bringing total build output under ``ceiling_bytes``.

    ``entries`` are mappings with a ``path`` and a target size
    (``target_bytes``/``size_bytes``/``bytes``), a last-activity time
    (``last_activity``/``last_activity_epoch``/``last_use_epoch_secs``) and
    optionally ``running_build``/``state``. When the summed target bytes do
    not exceed the ceiling the plan is empty. Otherwise idle, non-running
    entries are listed coldest-first (oldest ``last_activity``, path as
    tie-break) until the remaining total is at/below the ceiling. Running
    builds are never planned, even when that leaves the total over ceiling.
    Each item is ``{path, target_bytes, why}`` (``bytes`` mirrors the size).
    """
    ceiling = int(ceiling_bytes)
    rows = [e for e in (entries or []) if isinstance(e, Mapping)]
    total = sum(_entry_target_bytes(e) for e in rows)
    if total <= ceiling:
        return []
    candidates = [e for e in rows if _entry_idle(e) and not _entry_running(e)]
    candidates.sort(key=lambda e: (_entry_last_activity(e), str(e.get("path") or "")))
    plan: list[dict[str, Any]] = []
    evicted = 0
    for entry in candidates:
        if total - evicted <= ceiling:
            break
        size = _entry_target_bytes(entry)
        path = str(entry.get("path") or entry.get("worktree") or "")
        plan.append({
            "path": path,
            "target_bytes": size,
            "bytes": size,
            "why": "lru-idle-over-ceiling",
        })
        evicted += size
    return plan


# ---------------------------------------------------------------------------
# Eviction execution (only <path>/target, never source, never running)
# ---------------------------------------------------------------------------

def _process_cwd_under(target: Path) -> bool:
    proc = Path("/proc")
    if not proc.is_dir():
        return False
    try:
        resolved = target.resolve()
    except OSError:
        resolved = target
    for child in proc.iterdir():
        if not child.name.isdigit():
            continue
        try:
            cwd = Path(os.readlink(child / "cwd"))
        except OSError:
            continue
        if cwd == resolved or resolved in cwd.parents:
            return True
    return False


def _flock_held(target: Path) -> bool:
    lock_file = target / ".package-cache"
    if fcntl is None or not lock_file.is_file():
        return False
    try:
        fd = os.open(lock_file, os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def default_running_check(target: str | Path) -> bool:
    """Default running-build probe for a ``target/`` dir (or its worktree).

    Running means: any process cwd is under the target dir, or an flock is
    held on ``<target>/.package-cache`` (non-blocking try-lock fails).
    """
    p = Path(target)
    target_dir = p if p.name == "target" else p / "target"
    return _process_cwd_under(target_dir) or _flock_held(target_dir)


# Alias matching the injected-predicate vocabulary of execute_eviction.
is_running_build = default_running_check


def execute_eviction(plan: Iterable[Mapping[str, Any]], *,
                     running_check: Callable[[str], bool] | None = None) -> list[dict[str, Any]]:
    """Execute an eviction plan, deleting only ``<path>/target`` dirs.

    ``running_check`` is an injected predicate receiving the worktree path
    (``str``); when omitted, :func:`default_running_check` probes process
    cwds and the ``.package-cache`` flock. Each plan item yields
    ``{path, freed_bytes, status, removed}`` where ``status`` is one of
    ``removed`` | ``skipped-running`` | ``error``. The resolved target's
    name must be ``target`` and its parent the worktree itself -- anything
    else is an ``error`` item and nothing is deleted. Source files are
    never touched: only the ``target`` directory tree is removed.
    """
    results: list[dict[str, Any]] = []
    for item in plan or []:
        raw_path = str(item.get("path") or item.get("worktree") or "")
        wt = Path(raw_path)
        try:
            resolved_wt = wt.resolve()
        except OSError as exc:
            results.append({"path": raw_path, "freed_bytes": 0, "status": "error",
                            "removed": False, "error": str(exc)})
            continue
        target = resolved_wt / "target"
        # Guard: only ever delete <worktree>/target itself.
        if target.name != "target" or target.parent != resolved_wt:
            results.append({"path": raw_path, "freed_bytes": 0, "status": "error",
                            "removed": False,
                            "error": "resolved target is not <worktree>/target"})
            continue
        try:
            running = (bool(running_check(str(resolved_wt))) if running_check is not None
                       else default_running_check(target))
        except Exception as exc:  # predicate failure: fail closed, do not delete
            results.append({"path": raw_path, "freed_bytes": 0, "status": "error",
                            "removed": False, "error": f"running_check failed: {exc}"})
            continue
        if running:
            results.append({"path": raw_path, "freed_bytes": 0,
                            "status": "skipped-running", "removed": False})
            continue
        if target.is_symlink():
            freed = 0
            try:
                target.unlink()
            except OSError as exc:
                results.append({"path": raw_path, "freed_bytes": 0, "status": "error",
                                "removed": False, "error": str(exc)})
                continue
            results.append({"path": raw_path, "freed_bytes": freed,
                            "status": "removed", "removed": True})
            continue
        if not target.exists():
            results.append({"path": raw_path, "freed_bytes": 0,
                            "status": "removed", "removed": True})
            continue
        if not target.is_dir():
            results.append({"path": raw_path, "freed_bytes": 0, "status": "error",
                            "removed": False, "error": "target exists and is not a directory"})
            continue
        freed = dir_size_bytes(target)
        try:
            shutil.rmtree(target)
        except OSError as exc:
            results.append({"path": raw_path, "freed_bytes": 0, "status": "error",
                            "removed": False, "error": str(exc)})
            continue
        results.append({"path": raw_path, "freed_bytes": freed,
                        "status": "removed", "removed": True})
    return results
