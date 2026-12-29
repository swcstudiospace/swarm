"""CF-SWARM-19: a speculative merge queue over real git objects.

Candidates are stacked on the base with `git merge-tree`, one gate run covers the whole stack, a failing stack is
bisected to the candidate that breaks it, and the base ref moves only from the sha the stack was built on. Only the
branch of an approved task is queued or merged; a base that fails the gate by itself ejects nothing.
"""
from __future__ import annotations

import fcntl
import functools
import hashlib
import itertools
import os
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..errors import ErrorCode, SwarmError
from ..merge_lease import MergeLeaseStore
from . import hedge
from .core import Actor, Plane, Record, each, ident

FEATURE = "CF-SWARM-19"
_QUEUE_LEASE = 1
_REBUILDS = 3
_IDENTITY = ("-c", "user.name=agent-swarm", "-c", "user.email=swarm@localhost")
Gate = Callable[[str], bool]


@dataclass(frozen=True)
class SwarmMergeCandidate:
    branch: str
    head: str
    state: str


@dataclass(frozen=True)
class SwarmMergeBatch:
    batch_id: str
    base: str
    merged: tuple[str, ...]
    ejected: tuple[str, ...]


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=600, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SwarmError(ErrorCode.E_DEP, f"git {args[0]} did not run: {exc}") from exc
    if check and proc.returncode != 0:
        raise SwarmError(ErrorCode.E_DEP, f"git {args[0]} failed: {proc.stderr.strip()[-400:]}")
    return proc


def _sha(repo: Path, ref: str) -> str:
    return _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").stdout.strip()


def _ref(value: str, name: str) -> str:
    """A branch/base ref name: never an option, never a `..` traversal segment."""
    ident(value, name)
    if (value.startswith("-") or ".." in value.split("/") or value.endswith(("/", ".lock", "."))
            or any(ch in value for ch in " \t:~^?*[\\") or "@{" in value or value in (".", "@")
            or any(seg.startswith(".") or seg.endswith(".lock") for seg in value.split("/"))):
        raise SwarmError(ErrorCode.E_INPUT, f"{name} must be a plain branch name, not {value!r}")
    return value


@contextmanager
def _checkout(repo: Path, sha: str) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="swarm-merge-") as tmp:
        path = Path(tmp) / "tree"
        _git(repo, "worktree", "add", "--detach", str(path), sha)
        try:
            yield path
        finally:
            _git(repo, "worktree", "remove", "--force", str(path), check=False)


_GATE_ENV = frozenset({"PATH", "HOME", "LANG", "LANGUAGE", "TZ", "TMPDIR", "TEMP", "TMP", "TERM", "SHELL",
                       "USER", "LOGNAME", "HOSTNAME", "PWD",
                       "CI", "CARGO_HOME", "RUSTUP_HOME", "GOPATH", "SSL_CERT_FILE"})  # toolchain locations, no secrets


def command_gate(repo: Path, argv: Sequence[str], *, timeout_s: float = 3600) -> Gate:
    """A gate that runs `argv` in a throwaway checkout of the combined commit. The code it runs was written by agents,
    so it gets no key and no token."""
    def run(sha: str) -> bool:
        # Allowlist, not denylist: agent-written gate code gets only the variables a
        # command needs to run, so a credential under any unenumerated name cannot leak.
        env = {k: v for k, v in os.environ.items()
               if k in _GATE_ENV and k not in ("HOME", "SHELL", "USER", "LOGNAME", "PWD") or k.startswith("LC_")}
        env["PATH"] = "/usr/local/bin:/usr/bin:/bin"
        with _checkout(repo, sha) as tree:
            env["HOME"] = str(tree)
            env["TMPDIR"] = str(tree)
            try:
                return subprocess.run(list(argv), cwd=tree, env=env, timeout=timeout_s, check=False).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                return False
    return run


def _merge(repo: Path, tip: str, head: str) -> str | None:
    """The merge commit of `head` onto `tip`, or None on conflict."""
    proc = _git(repo, "merge-tree", "--write-tree", tip, head, check=False)
    if proc.returncode == 1:
        return None
    if proc.returncode != 0:
        raise SwarmError(ErrorCode.E_DEP, f"git merge-tree failed: {proc.stderr.strip()[-400:]}")
    tree = proc.stdout.split("\n", 1)[0]
    return _git(repo, *_IDENTITY, "commit-tree", tree, "-p", tip, "-p", head, "-m", f"merge {head[:12]}").stdout.strip()


def _merge_in_checkout(repo: Path, tip: str, head: str) -> str | None:
    """One-candidate fallback when speculation is unavailable: None only on a real conflict, which leaves unmerged
    paths. Any other failure (a merge hook, a full disk) raises, so the candidate stays queued."""
    with _checkout(repo, tip) as tree:
        proc = _git(tree, *_IDENTITY, "merge", "--no-ff", "--no-edit", head, check=False)
        if proc.returncode == 0:
            return _sha(tree, "HEAD")
        if _git(tree, "ls-files", "--unmerged").stdout:
            return None
        raise SwarmError(ErrorCode.E_DEP, f"git merge failed: {(proc.stderr or proc.stdout).strip()[-400:]}")


def _view(record: Record) -> SwarmMergeCandidate:
    return SwarmMergeCandidate(record.key, record.data["head"], record.state)


def _unreviewed(plane: Plane, branch: str, task_id: str | None) -> str | None:
    """Why `branch` may not be merged for `task_id`, or None."""
    if task_id is None:
        return "no task names this branch"
    task = plane.store.get(task_id)
    if task["state"] not in ("APPROVED", "DONE"):
        return f"{task_id} is {task['state']}, not approved"
    if task["notes_json"].get("branch") != branch:
        return f"{branch} is not the branch of {task_id}"
    return None


def enqueue(plane: Plane, repo: Path, branch: str, *, actor: Actor, task_id: str,
            attempt_id: str = hedge.PRIMARY) -> SwarmMergeCandidate:
    _ref(branch, "branch")
    ident(task_id, "task_id")
    head = _sha(repo, f"refs/heads/{branch}")
    with plane.tx():
        why = _unreviewed(plane, branch, task_id)
        if why is not None:
            raise SwarmError(ErrorCode.E_POLICY, why)
        if not hedge.may_merge(plane, task_id, attempt_id):
            raise SwarmError(ErrorCode.E_POLICY, f"{task_id}: only the winning attempt may request a merge")
        record = plane.get(FEATURE, branch)
        if record is not None and record.state == "merged" and record.data["head"] != head:
            plane.store.conn.execute("DELETE FROM dp_records WHERE feature=? AND key=?", (FEATURE, branch))
            record = None
        if record is None:
            record = plane.create(FEATURE, branch, {"head": head, "by": actor.principal, "task_id": task_id})
        elif record.data.get("task_id") != task_id:
            record.data["task_id"] = task_id
            plane.save(record)
        if record.data["head"] != head:
            if record.state not in ("queued", "ejected"):
                raise SwarmError(ErrorCode.E_CONTRACT, f"{branch} is {record.state}; push after it leaves the batch")
            record.data["head"] = head
            if record.state == "ejected":
                plane.move(record, "queued", actor=actor.principal)
            else:
                plane.save(record)
    return _view(record)


def _stack(repo: Path, base: str, candidates: list[Record]) -> list[tuple[Record, str]]:
    """(candidate, combined commit up to it); conflicting candidates are left out."""
    def stack(built: list[tuple[Record, str]], record: Record) -> list[tuple[Record, str]]:
        commit = _merge(repo, built[-1][1] if built else base, record.data["head"])
        if commit is not None:
            built.append((record, commit))
        return built

    return functools.reduce(stack, candidates, [])


def _build(repo: Path, base: str, candidates: list[Record]) -> tuple[list[tuple[Record, str]], bool, Record | None]:
    """Speculative stack, or the first candidate alone when speculation fails.

    The third element names the first candidate when even the fallback merge conflicts:
    that conflict is proven against the base, so the caller can eject that candidate
    instead of leaving it gating forever."""
    try:
        return _stack(repo, base, candidates), False, None
    except SwarmError:
        head_record = candidates[0]
        commit = _merge_in_checkout(repo, base, head_record.data["head"])
        return ([(head_record, commit)] if commit else []), True, (None if commit else head_record)


def _first_failing(built: list[tuple[Record, str]], gate: Gate) -> int:
    """Index of the candidate that turns the stack red; the full stack is already known to fail."""
    def search(low: int, high: int) -> int:
        if low >= high:
            return low
        middle = (low + high) // 2
        return search(middle + 1, high) if gate(built[middle][1]) else search(low, middle)

    return search(0, len(built) - 1)


def _advance(repo: Path, base_ref: str, old: str, new: str) -> bool:
    """Move the base only if it still is `old`; a checked-out base is fast-forwarded with its tree."""
    ref = f"refs/heads/{base_ref}"
    lines = _git(repo, "worktree", "list", "--porcelain", "-z").stdout.replace("\0", "\n").splitlines()
    path, found = "", None
    for line in lines:
        if line.startswith("worktree "):
            raw = line.removeprefix("worktree ")
            path = raw[1:-1].encode().decode("unicode_escape") if raw.startswith('"') and raw.endswith('"') else raw
        elif line == f"branch {ref}":
            found = path
    path = found
    if path is not None:
        if _sha(repo, ref) != old:
            return False
        return _git(Path(path), "merge", "--ff-only", new, check=False).returncode == 0
    return _git(repo, "update-ref", ref, new, old, check=False).returncode == 0


def run_batch(plane: Plane, repo: Path, base_ref: str, gate: Gate, *, actor: Actor) -> SwarmMergeBatch:
    """Gate and merge everything queued. Only the queue's merge lease holder moves the base, one process at a time."""
    _ref(base_ref, "base_ref")
    with open(plane.store.path.parent / "merge-queue.lock", "a", encoding="ascii") as lock:
        deadline = time.monotonic() + 30  # queue briefly instead of failing a racing close() outright
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SwarmError(ErrorCode.E_CONTRACT, "another merge batch is running") from None
                time.sleep(0.1)
        leases = MergeLeaseStore(plane.store.path.parent / "merge-queue-lease.json")
        lease = leases.acquire(_QUEUE_LEASE, ident(actor.principal, "principal"), ttl_s=7200)
        try:
            return _run(plane, repo, base_ref, gate, actor, lambda: leases.validate(_QUEUE_LEASE, lease.fencing_token))
        finally:
            if leases.validate(_QUEUE_LEASE, lease.fencing_token):
                leases.release(_QUEUE_LEASE, lease.fencing_token)


def _run(plane: Plane, repo: Path, base_ref: str, gate: Gate, actor: Actor, held: Callable[[], bool]) -> SwarmMergeBatch:
    # speculating/gating records are a batch a crashed holder left behind
    def approved(record: Record) -> bool:
        why = _unreviewed(plane, record.key, record.data.get("task_id"))
        if why is None:
            try:
                if _sha(repo, f"refs/heads/{record.key}") != record.data["head"]:
                    why = f"{record.key} moved since it was queued"
            except SwarmError:
                why = f"{record.key} is gone"
        if why is not None:
            plane.emit("swarm.merge.refused", {"task_id": record.data.get("task_id"), "branch": record.key,
                                               "reason": why})
        return why is None

    candidates = [r for r in plane.records(FEATURE) if r.state in ("queued", "speculating", "gating") and approved(r)]
    base = _sha(repo, f"refs/heads/{base_ref}")
    pool = list(candidates)
    built, fallback, conflicted = _build(repo, base, candidates)
    batch_id = hashlib.sha256(" ".join([base, *(r.data["head"] for r, _ in built)]).encode()).hexdigest()[:16]
    with plane.tx():
        def gating(item: tuple[Record, str]) -> None:
            record = item[0]
            record.data["batch_id"] = batch_id
            if record.state == "queued":
                plane.move(record, "speculating", actor=actor.principal)
            if record.state == "speculating":
                plane.move(record, "gating", actor=actor.principal)

        each(gating, built)
        if built:
            plane.emit("swarm.merge.batched", {"batch_id": batch_id, "base": base,
                                               "branches": [r.key for r, _ in built], "fallback": fallback})
    ejected: list[str] = []
    rebuilds = 0

    def eject(record: Record, **why: str) -> None:
        plane.move(record, "ejected", actor=actor.principal)
        plane.emit("swarm.merge.ejected", {"batch_id": batch_id, "branch": record.key, "head": record.data["head"], **why})
        ejected.append(record.key)

    def to_gating(record: Record) -> None:
        if record.state == "queued":
            plane.move(record, "speculating", actor=actor.principal)
        if record.state == "speculating":
            plane.move(record, "gating", actor=actor.principal)

    def settle_round() -> SwarmMergeBatch | None:
        nonlocal base, built, fallback, rebuilds, conflicted
        if built and not held():
            raise SwarmError(ErrorCode.E_CONTRACT, "the merge lease was lost; the base was not updated")
        if not built:
            if fallback and conflicted is not None:
                # The fallback merge proved this candidate conflicts with the base: eject
                # it (through the chart) and rebuild from the rest instead of returning
                # an empty batch with the candidate stuck in gating/queued forever.
                bad = conflicted
                conflicted = None
                pool[:] = [r for r in pool if r.key != bad.key]
                with plane.tx():
                    to_gating(bad)
                    eject(bad, reason="conflict")
                if not pool:
                    return SwarmMergeBatch(batch_id, base, (), tuple(ejected))
                base = _sha(repo, f"refs/heads/{base_ref}")
                built, fallback, conflicted = _build(repo, base, pool)
                with plane.tx():
                    each(lambda item: to_gating(item[0]), built)
                return None
            return SwarmMergeBatch(batch_id, base, (), tuple(ejected))
        if not gate(built[-1][1]):
            if not gate(base):
                raise SwarmError(ErrorCode.E_DEP, f"{base_ref} fails the gate at {base[:12]}; nothing was ejected")
            bad = built[_first_failing(built, gate)][0]
            with plane.tx():
                eject(bad)
            rest = [r for r, _ in built if r.key != bad.key]
            pool[:] = rest
        else:
            if not held():
                raise SwarmError(ErrorCode.E_CONTRACT, "the merge lease was lost; the base was not updated")
            tip = built[-1][1]
            if _advance(repo, base_ref, base, tip):
                with plane.tx():
                    each(lambda item: plane.move(item[0], "merged", actor=actor.principal), built)
                return SwarmMergeBatch(batch_id, tip, tuple(r.key for r, _ in built), tuple(ejected))
            rebuilds += 1
            if rebuilds > _REBUILDS:
                raise SwarmError(ErrorCode.E_DEP, f"{base_ref} keeps moving; the batch stays in gating")
            rest = [r for r, _ in built]
            pool[:] = rest
        base = _sha(repo, f"refs/heads/{base_ref}")
        built, fallback, conflicted = _build(repo, base, rest)
        # without speculation only one is rebuilt at a time, so only a speculative restack can prove a conflict
        if not fallback:
            stacked = {r.key for r, _ in built}
            with plane.tx():
                each(lambda record: eject(record, reason="conflict"), [r for r in rest if r.key not in stacked])
        pool[:] = [r for r, _ in built]
        return None

    return next(filter(None, (settle_round() for _ in itertools.count())))
