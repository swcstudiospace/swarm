"""Worktree registry projection, reaper report, and guarded reaping.

Python mirror of ``crates/gsd-state/src/worktree_registry.rs``: same idle
threshold (7 days), same eligibility gates. The report is report-only by
default. Deletion exists only in :func:`reap_eligible`, which removes
explicitly listed, still-eligible, non-primary worktrees (no force, no
branch deletion) after re-probing and re-classifying each path.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from .atomic_file import write_text_atomic
from .paths import swarm_dir

# Mirror of IDLE_THRESHOLD_SECS in the Rust audit half.
IDLE_THRESHOLD_SECS = 7 * 24 * 3600
DRY_RUN_ONLY = True
REGISTRY_SCHEMA = "swarm.worktree-registry.v1"
REGISTRY_FILENAME = "worktree-registry.json"

# Hold reason tokens (closed set, mirrored in the report table).
REASON_WIP = "wip"
REASON_UNMERGED_UNPUSHED = "unmerged-unpushed"
REASON_IN_USE = "in-use"
REASON_YOUNG = "young"

# Skip reasons specific to reap_eligible.
REASON_PRIMARY = "primary"
REASON_NOT_REGISTERED = "not-registered"


# ---------------------------------------------------------------------------
# Pure classification (no git, no filesystem: fixtures are plain dicts)
# ---------------------------------------------------------------------------

def _is_inside(path: str, parent: str) -> bool:
    p, par = path.rstrip("/"), parent.rstrip("/")
    return p == par or p.startswith(par + "/")


def _effective_live(entry: Mapping[str, Any], live_cwd_paths: Optional[Iterable[str]]) -> bool:
    if bool(entry.get("live_cwd")):
        return True
    if live_cwd_paths:
        path = str(entry.get("path") or "")
        for cwd in live_cwd_paths:
            cwd_s = str(cwd)
            # Injected set may name the worktree itself or a cwd inside it.
            if path and cwd_s and (_is_inside(path, cwd_s) or _is_inside(cwd_s, path)):
                return True
    return False


def classify(entry: Mapping[str, Any], now: float, idle_threshold_secs: int = IDLE_THRESHOLD_SECS,
             live_cwd_paths: Optional[Iterable[str]] = None) -> dict[str, Any]:
    """Classify one plain-dict entry as ``eligible`` or ``hold``.

    Eligible only when clean_tracked AND (merged OR pushed) AND NOT
    live_cwd AND idle > threshold. Hold reasons are drawn only from
    {wip, unmerged-unpushed, in-use, young}. Never mutates ``entry``.
    """
    out: dict[str, Any] = dict(entry)
    if "clean_tracked" in entry:
        clean = bool(entry.get("clean_tracked"))
    elif "tracked_dirty" in entry:  # Rust probe vocabulary, inverted
        clean = not bool(entry.get("tracked_dirty"))
    else:
        clean = False
    merged = bool(entry.get("merged"))
    pushed = bool(entry.get("pushed"))
    live = _effective_live(entry, live_cwd_paths)

    if entry.get("last_activity_epoch") is not None:
        idle_secs = int(now - float(entry["last_activity_epoch"]))  # type: ignore[arg-type]
    elif entry.get("last_activity") is not None:
        idle_secs = int(now - float(entry["last_activity"]))  # type: ignore[arg-type]
    elif entry.get("idle_secs") is not None:
        idle_secs = int(entry["idle_secs"])  # type: ignore[arg-type]
    else:
        idle_secs = 0

    reasons: list[str] = []
    if not clean:
        reasons.append(REASON_WIP)
    if not (merged or pushed):
        reasons.append(REASON_UNMERGED_UNPUSHED)
    if live:
        reasons.append(REASON_IN_USE)
    if idle_secs <= idle_threshold_secs:
        reasons.append(REASON_YOUNG)

    out.update({
        "clean_tracked": clean,
        "merged": merged,
        "pushed": pushed,
        "live_cwd": live,
        "idle_secs": idle_secs,
        "decision": "eligible" if not reasons else "hold",
        "reasons": reasons,
    })
    if out.get("untracked") is None:
        out["untracked"] = list(entry.get("untracked_scratch") or [])  # type: ignore[arg-type]
    return out


def build_report(entries: Iterable[Mapping[str, Any]], now: float,
                 idle_threshold_secs: int = IDLE_THRESHOLD_SECS,
                 live_cwd_paths: Optional[Iterable[str]] = None) -> dict[str, Any]:
    """Classify every entry (sorted by path) into a dry-run report dict."""
    classified = [classify(e, now, idle_threshold_secs, live_cwd_paths=live_cwd_paths) for e in entries]
    classified.sort(key=lambda e: str(e.get("path") or ""))
    eligible = [e for e in classified if e["decision"] == "eligible"]
    return {
        "dry_run": DRY_RUN_ONLY,
        "generated_at_epoch_secs": int(now),
        "idle_threshold_secs": int(idle_threshold_secs),
        "entries": classified,
        "eligible_count": len(eligible),
        "held_count": len(classified) - len(eligible),
        "eligible_bytes": sum(int(e.get("size_bytes") or 0) for e in eligible),
    }


# ---------------------------------------------------------------------------
# Read-only git probing
# ---------------------------------------------------------------------------

def _git(cwd: str | Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(cwd), *args],
                          capture_output=True, text=True, check=False)


def _parse_worktree_list(text: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for block in text.split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            if not line.strip():
                continue
            key, _, value = line.partition(" ")
            fields[key] = value
        if fields.get("worktree"):
            out.append(fields)
    return out


def _default_ref(repo: Path) -> str | None:
    if _git(repo, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main^{commit}").returncode == 0:
        return "origin/main"
    if _git(repo, "rev-parse", "--verify", "--quiet", "refs/heads/main^{commit}").returncode == 0:
        return "main"
    return None


def _live_cwds() -> set[str]:
    cwds: set[str] = set()
    proc = Path("/proc")
    if not proc.is_dir():
        return cwds
    for child in proc.iterdir():
        if not child.name.isdigit():
            continue
        try:
            cwds.add(str((child / "cwd").resolve()))
        except OSError:
            continue
    return cwds


def dir_size_bytes(path: str | Path) -> tuple[int, int]:
    """(bytes, errors) walking ``path`` without following symlinks.

    Any entry named ``.git`` (the pointer file in a linked worktree or
    the directory in the main worktree) is skipped entirely, so the
    shared git dir is never counted, let alone double-counted.
    """
    total, errors = 0, 0
    stack: list[Path] = [Path(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = list(it)
        except OSError:
            errors += 1
            continue
        for entry in entries:
            if entry.name == ".git":
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                errors += 1
                continue
            if stat.S_ISDIR(st.st_mode) and not entry.is_symlink():
                stack.append(Path(entry.path))
            elif stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total, errors


def probe_worktrees(repo: str | Path, *, now: float | None = None,
                    live_cwd_paths: Optional[Iterable[str]] = None) -> list[dict[str, Any]]:
    """Probe every worktree of ``repo`` with read-only git commands."""
    repo_path = Path(repo).resolve()
    now_epoch = int(time.time()) if now is None else int(now)
    listed = _git(repo_path, "worktree", "list", "--porcelain")
    if listed.returncode != 0:
        return []
    default_ref = _default_ref(repo_path)
    live_set = set(_live_cwds() if live_cwd_paths is None else (str(p) for p in live_cwd_paths))

    entries: list[dict[str, Any]] = []
    for fields in _parse_worktree_list(listed.stdout):
        wt = Path(fields["worktree"])
        head = fields.get("HEAD", "")
        branch = fields.get("branch", "")
        if branch.startswith("refs/heads/"):
            branch = branch[len("refs/heads/"):]

        status = _git(wt, "status", "--porcelain=v1", "--untracked-files=normal")
        clean_tracked, untracked = False, []
        if status.returncode == 0:
            clean_tracked = True
            for line in status.stdout.splitlines():
                if line.startswith("??"):
                    untracked.append(line[3:].strip().strip('"'))
                elif line.strip():
                    clean_tracked = False

        merged = False
        if default_ref and head:
            merged = _git(repo_path, "merge-base", "--is-ancestor", head, default_ref).returncode == 0

        pushed = False
        if head:
            upstream = _git(wt, "rev-parse", "--verify", "--quiet", "@{upstream}")
            pushed = upstream.returncode == 0 and upstream.stdout.strip() == head

        last_activity = 0
        if head:
            log = _git(wt, "log", "-1", "--format=%ct", "HEAD")
            if log.returncode == 0 and log.stdout.strip().isdigit():
                last_activity = int(log.stdout.strip())

        size_bytes, size_errors = dir_size_bytes(wt)
        wt_s = str(wt)
        entries.append({
            "path": wt_s,
            "repo": str(repo_path),
            "branch": branch,
            "head": head,
            "clean_tracked": clean_tracked,
            "untracked": untracked,
            "merged": merged,
            "pushed": pushed,
            "live_cwd": any(_is_inside(cwd, wt_s) for cwd in live_set),
            "last_activity_epoch": last_activity,
            "size_bytes": size_bytes,
            "size_errors": size_errors,
            "idle_secs": max(0, now_epoch - last_activity) if last_activity else now_epoch,
        })
    entries.sort(key=lambda e: e["path"])
    return entries


def reap_eligible(repo: str | Path, paths: Iterable[str | Path], *, now: float | None = None,
                  idle_threshold_secs: int = IDLE_THRESHOLD_SECS,
                  live_cwd_paths: Optional[Iterable[str]] = None) -> list[dict[str, Any]]:
    """Remove explicitly listed worktrees that are still eligible *now*.

    Each path in ``paths`` (and only those paths) is re-probed and
    re-classified at removal time: a stale report is not permission.
    A path is skipped with a reason when it is the repo primary worktree
    (``primary``), when it is not registered/listed by git
    (``not-registered``), or when the fresh classification holds it (the
    hold reasons, e.g. ``wip``). Still-eligible entries are removed with
    ``git worktree remove <path>`` without force; a git refusal is
    recorded per-entry, never forced. After any successful removal,
    ``git worktree prune`` runs exactly once. Branch refs are never
    deleted. Returns one ``{path, removed, reason}`` dict per listed
    path, in the order listed (``reason`` is empty when removed).
    """
    repo_path = Path(repo).resolve()
    now_epoch = int(time.time()) if now is None else int(now)
    results: list[dict[str, Any]] = []
    any_removed = False
    for raw in paths:
        requested = str(Path(raw).resolve())
        listed = _git(repo_path, "worktree", "list", "--porcelain")
        listed_paths = ([str(Path(f["worktree"]).resolve())
                         for f in _parse_worktree_list(listed.stdout)]
                        if listed.returncode == 0 else [])
        primary = listed_paths[0] if listed_paths else str(repo_path)
        if requested == primary:
            results.append({"path": requested, "removed": False, "reason": REASON_PRIMARY})
            continue
        if requested not in listed_paths:
            results.append({"path": requested, "removed": False, "reason": REASON_NOT_REGISTERED})
            continue
        # Re-probe and re-classify this entry at removal time.
        probed = {e["path"]: e for e in probe_worktrees(
            repo_path, now=now_epoch, live_cwd_paths=live_cwd_paths)}
        entry = probed.get(requested)
        if entry is None:
            results.append({"path": requested, "removed": False, "reason": REASON_NOT_REGISTERED})
            continue
        classified = classify(entry, now_epoch, idle_threshold_secs,
                              live_cwd_paths=live_cwd_paths)
        if classified["decision"] != "eligible":
            reason = ",".join(classified.get("reasons") or []) or "not-eligible"
            results.append({"path": requested, "removed": False, "reason": reason})
            continue
        removed = _git(repo_path, "worktree", "remove", requested)
        if removed.returncode != 0:
            detail = (removed.stderr or removed.stdout or "").strip()
            reason = f"remove-failed: {detail}" if detail else "remove-failed"
            results.append({"path": requested, "removed": False, "reason": reason})
            continue
        any_removed = True
        results.append({"path": requested, "removed": True, "reason": ""})
    if any_removed:
        _git(repo_path, "worktree", "prune")
    return results


# ---------------------------------------------------------------------------
# Registry projection (<swarm_dir>/worktree-registry.json)
# ---------------------------------------------------------------------------

def registry_path(repo: str | Path) -> Path:
    return swarm_dir(repo, create=False) / REGISTRY_FILENAME


def _registry_state(classified: Mapping[str, Any]) -> str:
    if classified.get("live_cwd"):
        return "active"
    if classified.get("decision") == "eligible":
        return "done"
    return "idle"


def build_registry(repo: str | Path, entries: Iterable[Mapping[str, Any]], *,
                   now: float | None = None,
                   idle_threshold_secs: int = IDLE_THRESHOLD_SECS) -> dict[str, Any]:
    """Write/refresh the registry projection; first-seen created_at wins."""
    repo_path = Path(repo).resolve()
    now_epoch = int(time.time()) if now is None else int(now)
    target_dir = swarm_dir(repo_path, create=True)
    target = target_dir / REGISTRY_FILENAME

    prior: dict[str, Any] = {}
    if target.exists():
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and existing.get("schema") == REGISTRY_SCHEMA:
                for row in existing.get("worktrees") or []:
                    if isinstance(row, dict) and row.get("path"):
                        prior[str(row["path"])] = row
        except (OSError, ValueError):
            prior = {}

    worktrees: list[dict[str, Any]] = []
    for entry in entries:
        classified = (dict(entry) if entry.get("decision") in ("eligible", "hold")
                      else classify(entry, now_epoch, idle_threshold_secs))
        path = str(classified.get("path") or "")
        created = prior.get(path, {}).get("created_at")
        worktrees.append({
            "path": path,
            "repo": str(classified.get("repo") or repo_path),
            "branch": str(classified.get("branch") or ""),
            "head": str(classified.get("head") or ""),
            "created_at": int(created) if isinstance(created, (int, float)) else now_epoch,
            "last_heartbeat": now_epoch,
            "state": _registry_state(classified),
            "correlation_id": None,
        })
    worktrees.sort(key=lambda r: r["path"])

    doc: dict[str, Any] = {
        "schema": REGISTRY_SCHEMA,
        "repo": str(repo_path),
        "generated_at": now_epoch,
        "dry_run": DRY_RUN_ONLY,
        "worktrees": worktrees,
    }
    write_text_atomic(target, json.dumps(doc, indent=2) + "\n")
    return doc
