"""Blast-radius lanes: disjoint slices of one plan that run at the same time.

A parallel plan is one correlation with N short lanes, not N control planes. Each lane is one
implementer task on its own branch and worktree, so the same agent can hold several lanes at once.
No lane reviews itself. A join merges the branches, and the review gate then runs once, on the
merged tree, with Greptile as the review source.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, NoReturn

from .errors import ErrorCode, SwarmError
from .manifest import by_capability, get_agent
from .taskstore import GATES_BY_RISK

_FENCE = re.compile(r"```blast-radii[^\n]*\n(.*?)```", re.DOTALL)
_SLICE_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
_RESERVED = frozenset({"join", "rev", "qa", "sec", "rel"})
_LANE_AGENTS = frozenset({"A02", "A03", "A04", "A05", "A06", "A07", "A11", "A13", "A14", "A15",
                          "A16", "A17", "A18", "A19", "A20", "A21", "A22", "A23", "A24", "A25",
                          "A26", "A27", "A28", "A29", "A30"})
# One default capability per lane agent, kept in step with _LANE_AGENTS; each is in that agent's capabilities.
_DEFAULT_CAPABILITY = {
    "A02": "req.spec",
    "A03": "design.blueprint",
    "A04": "ux.spec",
    "A05": "code.backend",
    "A06": "code.frontend",
    "A07": "data.migration",
    "A11": "ci.pipeline",
    "A13": "obs.slo",
    "A14": "maint.patch",
    "A15": "docs.bundle",
    "A16": "cloud.architecture",
    "A17": "platform.golden_path",
    "A18": "supply.image",
    "A19": "event.topology",
    "A20": "finops.model",
    "A21": "cluster.capacity",
    "A22": "gitops.manifest",
    "A23": "mesh.traffic",
    "A24": "kpol.admission",
    "A25": "resilience.backup",
    "A26": "web3.contract",
    "A27": "audit.static",
    "A28": "chain.node",
    "A29": "dapp.wallet",
    "A30": "custody.policy",
}
_GATE_ROWS = {
    "review": ("rev", "gate.review", "A09", "Greptile review of the merged branch",
               {"role": "review", "review_source": "greptile", "review_scope": "merged-branch"}),
    "quality": ("qa", "gate.quality", "A08", "Quality gate on the merged branch", {"role": "gate"}),
    "security": ("sec", "gate.security", "A10", "Security gate on the merged branch", {"role": "gate"}),
    "release": ("rel", "release.plan", "A12", "Release gate for the merged branch", {"role": "gate"}),
}
_MAX_SLICES = 32


def _fail(message: str) -> NoReturn:
    raise SwarmError(ErrorCode.E_INPUT, message)


def _path(value: object, slice_id: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(f"slice {slice_id}: each blast-radius path must be a non-empty string")
    raw = value.strip().replace("\\", "/")
    if raw.startswith("/") or raw.startswith("~"):
        _fail(f"slice {slice_id}: path must be repo-relative, got {value!r}")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        _fail(f"slice {slice_id}: path must stay inside the repo, got {value!r}")
    return "/".join(parts)


def _overlaps(left: str, right: str) -> bool:
    if left == right:
        return True
    short, long = (left, right) if len(left) <= len(right) else (right, left)
    return long.startswith(short + "/")


def normalize_slices(raw: object) -> list[dict[str, Any]]:
    """Validate a blast-radius array. Paths are disjoint, ids are task-id safe, agents are implementers."""
    if not isinstance(raw, list):
        _fail("blast radii must be a JSON array")
    if len(raw) < 2:
        _fail("a parallel plan needs at least two disjoint blast radii")
    if len(raw) > _MAX_SLICES:
        _fail(f"a parallel plan accepts at most {_MAX_SLICES} blast radii")
    slices: list[dict[str, Any]] = []
    seen: list[tuple[str, str]] = []
    ids: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            _fail("each blast radius must be an object")
        slice_id = item.get("id")
        if not isinstance(slice_id, str) or not _SLICE_ID.fullmatch(slice_id):
            _fail(f"blast-radius id must match {_SLICE_ID.pattern}, got {slice_id!r}")
        if slice_id in _RESERVED or slice_id in ids:
            _fail(f"blast-radius id {slice_id!r} is reserved or repeated")
        ids.add(slice_id)
        paths = item.get("paths")
        if not isinstance(paths, list) or not paths:
            _fail(f"slice {slice_id}: paths must be a non-empty array")
        cleaned, local = [], set()
        for path in paths:
            norm = _path(path, slice_id)
            if norm in local:
                _fail(f"slice {slice_id}: repeated path {norm}")
            local.add(norm)
            for owner, other in seen:
                if _overlaps(norm, other):
                    _fail(f"blast radii overlap: {slice_id}:{norm} and {owner}:{other}")
            seen.append((slice_id, norm))
            cleaned.append(norm)
        agent_ref = item.get("agent")
        capability = item.get("capability")
        if agent_ref:
            try:
                agent = get_agent(str(agent_ref))
            except KeyError as exc:
                _fail(f"slice {slice_id}: {exc}")
        elif isinstance(capability, str) and capability:
            owners = by_capability(capability)
            if not owners:
                _fail(f"slice {slice_id}: no agent offers capability {capability}")
            agent = owners[0]
        else:
            _fail(f"slice {slice_id}: set agent or capability")
        if agent["id"] not in _LANE_AGENTS:
            _fail(f"slice {slice_id}: {agent['id']} is a control or gate agent; a lane needs an implementer")
        if not isinstance(capability, str) or not capability:
            capability = _DEFAULT_CAPABILITY[agent["id"]]
        if capability not in agent["capabilities"]:
            _fail(f"slice {slice_id}: {agent['id']} does not offer {capability}")
        title = item.get("title") or f"Blast radius {slice_id}: {', '.join(cleaned)}"
        if not isinstance(title, str) or not title.strip():
            _fail(f"slice {slice_id}: title must be a non-empty string")
        acceptance = item.get("acceptance") or [f"edits stay inside {', '.join(cleaned)}"]
        if not isinstance(acceptance, list) or not all(isinstance(line, str) and line for line in acceptance):
            _fail(f"slice {slice_id}: acceptance must be an array of strings")
        slices.append({"id": slice_id, "paths": cleaned, "agent": agent["id"], "capability": capability,
                       "title": title.strip(), "acceptance": acceptance})
    return slices


def slices_from_brief(brief: str) -> object | None:
    """The single ```blast-radii``` JSON array in a brief, or None when the brief has no block."""
    found = _FENCE.findall(brief or "")
    if not found:
        return None
    if len(found) > 1:
        _fail("brief has more than one ```blast-radii``` block")
    try:
        parsed: object = json.loads(found[0])
        return parsed
    except json.JSONDecodeError as exc:
        _fail(f"blast-radii block is not JSON: {exc.msg}")
    return None


def load_slices(*, brief: str, slices_json: str | None, slices_path: str | None) -> list[dict[str, Any]] | None:
    """The one slice source. A brief block, --slices, and --slices-json together are an input error."""
    found: list[tuple[str, object]] = []
    fenced = slices_from_brief(brief)
    if fenced is not None:
        found.append(("the brief", fenced))
    if slices_json:
        try:
            found.append(("--slices-json", json.loads(slices_json)))
        except json.JSONDecodeError as exc:
            _fail(f"--slices-json is not JSON: {exc.msg}")
    if slices_path:
        try:
            found.append(("--slices", json.loads(Path(slices_path).read_text(encoding="utf-8"))))
        except (OSError, json.JSONDecodeError) as exc:
            _fail(f"--slices {slices_path}: {exc}")
    if not found:
        return None
    if len(found) > 1:
        names = " and ".join(name for name, _ in found)
        _fail(f"pass blast radii only once; got {names}")
    return normalize_slices(found[0][1])


def parallel_rows(slices: list[dict[str, Any]], risk: str) -> list[tuple[Any, ...]]:
    """Lanes with no per-lane review, a join, then the risk class's gates once on the merged branch.

    Slice rows leave `gates` as None so the slice keeps the risk-class gate set. The review that
    satisfies it is the single post-merge gate, not a review inside the lane. The join opts out
    (`[]`) because nothing records a verdict on the join itself.
    """
    if risk not in GATES_BY_RISK:
        _fail(f"unknown risk class {risk!r}")
    ids = [item["id"] for item in slices]
    rows: list[tuple[Any, ...]] = []
    for item in slices:
        rows.append((item["id"], item["capability"], item["agent"], item["title"], [], None, None,
                     list(item["acceptance"]), {"role": "slice", "blast_radius": list(item["paths"])}))
    rows.append(("join", "ci.pipeline", "A11", "Merge blast-radius branches onto the integration branch",
                 list(ids), [], None, ["every slice branch is merged into the integration branch"],
                 {"role": "join", "slices": list(ids)}))
    needed = GATES_BY_RISK[risk]
    predecessors: list[str] = []
    for name in needed:
        if name == "release":
            continue
        suffix, capability, agent, title, lane = _GATE_ROWS[name]
        rows.append((suffix, capability, agent, title, ["join"], {"gate": name, "for": list(ids)}, None, [], lane))
        predecessors.append(suffix)
    if "release" in needed:
        suffix, capability, agent, title, lane = _GATE_ROWS["release"]
        rows.append((suffix, capability, agent, title, predecessors or ["join"],
                     {"gate": "release", "for": list(ids)}, None, [], lane))
    return rows


def lane_notes(lane: dict[str, Any], prefix: str, suffix: str) -> dict[str, Any]:
    """Task-store notes for one parallel-plan row. Branch names are fixed at plan time."""
    role = lane.get("role")
    if role == "slice":
        return {"role": "slice", "blast_radius": list(lane["blast_radius"]),
                "branch": f"swarm/{prefix}/{suffix}", "isolate": "worktree"}
    if role == "join":
        return {"role": "join", "merge_branches": [f"swarm/{prefix}/{slice_id}" for slice_id in lane["slices"]]}
    return {key: value for key, value in lane.items() if key != "slices"}


def lane_section(notes: dict[str, Any]) -> str:
    """Assignment text for a lane, the join, or the single Greptile review. Empty for every other task."""
    role = notes.get("role")
    if role == "slice":
        paths = ", ".join(notes.get("blast_radius") or [])
        return (
            "\n## Blast radius\n"
            f"Edit only these paths: {paths}\n"
            f"Branch: {notes.get('branch')}\n"
            "You are one replica of your agent. Other replicas are running other blast radii at the same time, "
            "each in its own worktree. Stay inside this radius and this branch. Do not review this branch and "
            "do not merge it. The join merges every lane, then one Greptile review covers the merged branch.\n"
        )
    if role == "join":
        branches = "\n".join(f"- {branch}" for branch in notes.get("merge_branches") or [])
        return (
            "\n## Join\n"
            "The lane branches below merge into the integration branch. Do not review them.\n"
            f"{branches}\n"
        )
    if notes.get("review_source") == "greptile":
        return (
            "\n## Greptile review\n"
            "This is the only code review for the plan. The slice branches are already merged. Review that "
            "merged branch once with scripts/rev_greptile_ingest.py and your review gate. Do not send the "
            "lanes back for separate reviews. If the merged branch has no open pull request to ingest, "
            "finish BLOCKED and name the missing pull request; do not invent findings.\n"
        )
    return ""


def take_agent_slot(counts: dict[str, int], agent_id: str, ceiling: int) -> bool:
    """True when this round can start another replica of `agent_id`. Does not consume a slot on False.

    The ceiling is the agent's own max_parallel. Several replicas are the normal case; only the
    ceiling, and the round's global cap, hold a further replica back.
    """
    if counts.get(agent_id, 0) >= ceiling:
        return False
    counts[agent_id] = counts.get(agent_id, 0) + 1
    return True


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


SLICE_ROOT_ENV = "SWARM_SLICE_ROOT"
RUNTIME_ROOT = Path(__file__).resolve().parents[1]
# State directories the session guard refuses to write (omp/src/guard.ts PROTECTED_DIRS). A lane never edits under one.
_PROTECTED_STATE_DIRS = frozenset({".swarm", ".omp"})
# Git entry modes that are not plain content: a symlink can point a later write into a state dir, a gitlink names another repo.
_NON_REGULAR_MODES = frozenset({"120000", "160000"})


def _same_dir(left: Path, right: Path) -> bool:
    """True when both paths name one directory. Judged by file identity, so a case-variant or linked spelling still matches."""
    if left == right:
        return True
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


def _within(path: Path, parent: Path) -> bool:
    """True when `path` is `parent` or lies below it, comparing every existing ancestor by identity."""
    return any(_same_dir(candidate, parent) for candidate in (path, *path.parents))


def _runtime_free(path: str) -> bool:
    """Paths a lane may land in the runtime checkout: markdown under docs/ and the top-level README and CHANGELOG.
    Nothing the runner executes (code, tests, conftest) and no file agents read as instructions (AGENTS.md, CLAUDE.md)."""
    return (path.startswith("docs/") and path.endswith(".md")) or path in ("README.md", "CHANGELOG.md")


def slice_worktree_path(repo: Path, task_id: str) -> Path:
    """Where the slice worktree of `task_id` goes: `<root>/<repo-name>-slices/<task-id>`.

    `<root>` is `$SWARM_SLICE_ROOT` (an absolute path) when set, else `~/src/worktrees`. The path must sit outside the
    checkout, outside the runtime checkout, and outside every state directory (`.swarm`, `.omp`, in any case): the
    session guard refuses writes there. Two checkouts with the same name share `<repo-name>-slices`;
    prepare_slice_worktree refuses the second one's lane rather than reuse the first one's worktree.
    """
    if not task_id or task_id in (".", "..") or "/" in task_id or "\\" in task_id:
        raise SwarmError(ErrorCode.E_CONTRACT, f"refusing slice worktree for task id {task_id!r}")
    configured = os.environ.get(SLICE_ROOT_ENV, "")
    root = Path(configured) if configured else Path.home() / "src" / "worktrees"
    if not root.is_absolute():
        raise SwarmError(ErrorCode.E_CONTRACT, f"{SLICE_ROOT_ENV} must be an absolute path, got {configured!r}")
    checkout = repo.resolve()
    dest = (root / f"{checkout.name}-slices" / task_id).resolve()
    if _within(dest, checkout) or _within(dest, RUNTIME_ROOT):
        raise SwarmError(ErrorCode.E_CONTRACT, f"slice worktree {dest} would sit inside a checkout")
    if _PROTECTED_STATE_DIRS.intersection(part.lower() for part in dest.parts):
        raise SwarmError(ErrorCode.E_CONTRACT, f"slice worktree {dest} would sit inside a protected state directory")
    return dest


def _common_dir(path: Path) -> Path | None:
    """The git common directory of the checkout or worktree at `path`, or None when git cannot report one."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    proc = subprocess.run(["git", "-C", str(path), "rev-parse", "--git-common-dir"],
                          capture_output=True, text=True, env=env)
    out = proc.stdout.strip()
    if proc.returncode != 0 or not out:
        return None
    return (path / out).resolve()


def prepare_slice_worktree(repo: Path, dest: Path, branch: str) -> Path:
    """A worktree at `dest` on `branch`, created from HEAD when the branch is new.

    Parallel lanes call this together. Git locks the main checkout, so a lock failure is retried. A worktree already at
    `dest` is reused only when git reports the same common directory as `repo`: a same-named checkout must not share a
    slice path, and a worktree git cannot identify is refused.
    """
    if not branch or branch.startswith("-") or ".." in branch.split("/"):
        raise SwarmError(ErrorCode.E_CONTRACT, f"refusing blast-radius branch {branch!r}")
    git_dir = repo / ".git"
    if not git_dir.exists():
        raise SwarmError(ErrorCode.E_DEP, f"{repo} is not a git checkout; blast-radius lanes need worktrees")
    dest = dest.resolve()
    if _same_dir(dest, repo.resolve()):
        raise SwarmError(ErrorCode.E_CONTRACT, f"worktree path {dest} is the checkout itself")
    if (dest / ".git").exists():
        mine, theirs = _common_dir(dest), _common_dir(repo)
        if mine is None:
            raise SwarmError(ErrorCode.E_CONTRACT, f"worktree path {dest} is not a readable git worktree")
        if theirs is None or not _same_dir(mine, theirs):
            raise SwarmError(ErrorCode.E_CONTRACT, f"worktree path {dest} belongs to another repository")
        return dest
    if dest.exists():
        raise SwarmError(ErrorCode.E_CONTRACT, f"worktree path {dest} exists and is not a worktree")
    dest.parent.mkdir(parents=True, exist_ok=True)
    exists = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    cmd = ["worktree", "add", str(dest), branch] if exists.returncode == 0 else [
        "worktree", "add", "-b", branch, str(dest), "HEAD"]
    last = ""
    for attempt in range(5):
        proc = _git(repo, *cmd)
        if proc.returncode == 0:
            return dest
        last = (proc.stderr or proc.stdout or "worktree add failed").strip()
        if "lock" not in last.lower() or attempt == 4:
            break
        time.sleep(0.05 * (attempt + 1))
    raise SwarmError(ErrorCode.E_DEP, f"worktree for {branch} failed: {last[-400:]}")


def _branch_sha(repo: Path, branch: str) -> str:
    """The commit a local branch points to now. The check and the merge both use this one commit."""
    proc = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}")
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        raise SwarmError(ErrorCode.E_CONTRACT, f"{branch} is not a local branch with commits")
    return sha


def _lane_changes(repo: Path, branch: str, sha: str) -> list[str]:
    """Every path the lane commit `sha` changes since its merge base with HEAD. Renames are listed as a delete and an add.
    A symlink or gitlink on either side of a change is refused (E_CONTRACT). Git cannot record a path beneath a
    symlink, so no change can sit under one."""
    base = _git(repo, "merge-base", "HEAD", sha)
    if base.returncode != 0 or not base.stdout.strip():
        raise SwarmError(ErrorCode.E_CONTRACT, f"cannot find the base of {branch}: {(base.stderr or '').strip()[-200:]}")
    diff = _git(repo, "diff", "--raw", "-z", "--no-renames", base.stdout.strip(), sha)
    if diff.returncode != 0:
        raise SwarmError(ErrorCode.E_CONTRACT, f"cannot list the changes of {branch}: {(diff.stderr or '').strip()[-200:]}")
    fields = diff.stdout.split("\0")
    paths: list[str] = []
    for meta, path in zip(fields[0::2], fields[1::2]):
        if not meta:
            break
        head = meta.split()
        if len(head) != 5 or not head[0].startswith(":"):
            raise SwarmError(ErrorCode.E_CONTRACT, f"cannot read the change record of {branch}")
        if {head[0][1:], head[1]} & _NON_REGULAR_MODES:
            raise SwarmError(ErrorCode.E_CONTRACT,
                             f"{branch} changes {path} as a symlink or submodule; lanes change regular files only")
        paths.append(path)
    return paths


def check_lane_scope(repo: Path, branch: str, radius: list[str]) -> str:
    """Refuse a lane branch whose changes leave its blast radius, reach a state dir, or use a link. Merged into the runtime
    checkout itself, a lane may change only what `_runtime_free` allows (E_POLICY otherwise). Returns the commit it
    checked, which is the commit the join merges. The session guard does not confine a lane to its worktree, so this
    merge-time check is the enforcement point. Each check fails closed."""
    sha = _branch_sha(repo, branch)
    runtime_target = _same_dir(repo.resolve(), RUNTIME_ROOT)
    for path in _lane_changes(repo, branch, sha):
        if _PROTECTED_STATE_DIRS.intersection(part.lower() for part in path.split("/")):
            raise SwarmError(ErrorCode.E_CONTRACT, f"{branch} changes {path}, inside a protected state directory")
        if not any(path == entry or path.startswith(entry + "/") for entry in radius):
            raise SwarmError(ErrorCode.E_CONTRACT, f"{branch} changes {path}, outside its blast radius {radius}")
        if runtime_target and not _runtime_free(path):
            raise SwarmError(ErrorCode.E_POLICY,
                             f"human-approval: {branch} changes runtime path {path}; lanes merge into the runtime "
                             "checkout only as docs/*.md, README.md or CHANGELOG.md")
    return sha


def merge_branches(repo: Path, branches: list[str], radius: dict[str, list[str]]) -> None:
    """Merge each slice branch's checked commit into `repo`. Every branch is checked before any merge starts; a conflict
    aborts that merge and leaves the checkout clean."""
    if not branches:
        raise SwarmError(ErrorCode.E_CONTRACT, "join has no slice branches")
    for branch in branches:
        if not branch or branch.startswith("-") or ".." in branch.split("/"):
            raise SwarmError(ErrorCode.E_CONTRACT, f"refusing to merge {branch!r}")
        if branch not in radius:
            raise SwarmError(ErrorCode.E_CONTRACT, f"{branch} has no blast radius; refusing to merge it unchecked")
    checked = [(branch, check_lane_scope(repo, branch, radius[branch])) for branch in branches]
    for branch, sha in checked:
        proc = _git(repo, "-c", "user.name=agent-swarm", "-c", "user.email=swarm@localhost",
                    "merge", "--no-edit", "-m", f"Merge {branch}", sha)
        if proc.returncode != 0:
            _git(repo, "merge", "--abort")
            detail = (proc.stderr or proc.stdout or "merge failed").strip()
            raise SwarmError(ErrorCode.E_CONTRACT, f"cannot merge {branch}: {detail[-400:]}")


def lane_radius(store: Any, task: dict[str, Any]) -> dict[str, list[str]]:
    """The blast radius of each lane branch a join merges, read from the slice tasks the join depends on."""
    radius: dict[str, list[str]] = {}
    for dep in task.get("depends_on") or []:
        notes = store.get(dep)["notes_json"]
        if notes.get("role") == "slice" and notes.get("branch"):
            branch = str(notes["branch"])
            if branch in radius:
                raise SwarmError(ErrorCode.E_CONTRACT, f"two slices name branch {branch}")
            radius[branch] = [str(path) for path in notes.get("blast_radius") or []]
    return radius


def join_result_text(repo: Path, task: dict[str, Any], radius: dict[str, list[str]]) -> str:
    """Merge the lane branches, then the same IN_REVIEW payload a finished implementer returns."""
    branches = list(task["notes_json"].get("merge_branches") or [])
    merge_branches(repo, branches, radius)
    payload = {"task_id": task["task_id"], "state": "IN_REVIEW",
               "outputs": [{"kind": task["capability"], "uri": f"git://{task['task_id']}", "version": "1", "digest": ""}],
               "metrics": {}, "summary_md": "merged " + ", ".join(branches)}
    return f"join\n```json\n{json.dumps(payload)}\n```"
