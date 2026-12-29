#!/usr/bin/env python3
"""A09 — mechanical review of a diff and emission of a signed review gate verdict.

Computes the change set against --diff-base (default: HEAD~1, else origin/main, else
the whole tree when the root is not a git checkout
untracked files always count as
added), produces per-file diff stats, runs rules-only checks (oversized files,
TODO/FIXME/XXX, debug prints, commented-out code, missing tests, secret-looking
strings, invisible/bidi control characters), merges optional LLM findings from
--findings-file (every target) and --per-target-findings (each gate target only its
own), and writes a signed `gate.verdict` (gate=review) envelope to
.swarm/verdicts/<task_id>.review.json (recorded in the Task Store when the task exists).
Optional repeatable --path (relative to --root) limits the diff to those paths.
With no --path the change set is unchanged. A --path outside --root or that does
not exist is E-INPUT and records no verdict.
"""
from __future__ import annotations
import json
import math
import os
import re
import subprocess
import sys
from functools import partial, reduce
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.script_base import AgentScript, sh, which, iter_files  # noqa: E402
from swarm.gates import make_finding  # noqa: E402
from swarm.verdicts import agent_finding, check_per_target_keys, issue_gate, load_per_target  # noqa: E402
from swarm.errors import ErrorCode, SwarmError  # noqa: E402
from swarm.continuum import kernel  # noqa: E402

CODE_EXTS = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs", ".c", ".cc", ".cpp", ".h"}
TEST_RE = re.compile(r"(^|/)(tests?|__tests__|spec)/|(_test|\.test|\.spec|_spec)\.[a-z]+$|(^|/)test_[^/]+\.py$")
TODO_RE = re.compile(r"\b(TODO|FIXME|XXX)\b")
DEBUG_RE = re.compile(r"console\.(log|debug|trace)\(|\bdebugger\b;?$|breakpoint\(\)|pdb\.set_trace\(|\bipdb\b|var_dump\(|\bdd\(")
PRINT_RE = re.compile(r"^\s*print\(")
CODE_LIKE_RE = re.compile(r"^\s*(#|//)\s*(if|for|while|return|import|from|def|class|const|let|var|function|else)\b.*|^\s*(#|//).*[;{}()]\s*$")
SECRET_RES = [re.compile(p) for p in (
    r"AKIA[0-9A-Z]{16}", r"\bgh[pousr]_[A-Za-z0-9]{36,}", r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"\bxox[baprs]-[0-9A-Za-z-]{10,}", r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
    r"(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token|password|passwd)\b['\"]?\s*[:=]\s*['\"]([^'\"\s]{16,})['\"]")]
PLACEHOLDER_RE = re.compile(r"(?i)example|placeholder|xxx|changeme|dummy|redacted|<[^>]*>|\$\{|\{\{|your[_-]|\.\.\.|…|\*{3}")
CONTROL_RE = re.compile("[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff\x00-\x08\x0b\x0c\x0e-\x1f]")


def _entropy(s: str) -> float:
    return -sum((c / len(s)) * math.log2(c / len(s)) for c in {ch: s.count(ch) for ch in s}.values())


# Repository config and .gitattributes must not choose what the gate reads: no external or textconv driver, every file as
# text, fixed prefixes, unmerged hunks and paths relative to --root.
GIT_DIFF = ["git", "-c", "core.quotePath=false", "diff", "-U0", "--inter-hunk-context=0", "--no-color", "--no-ext-diff",
            "--no-textconv", "--text", "--submodule=short", "--relative", "--src-prefix=a/", "--dst-prefix=b/"]


def _git_output(root: Path, cmd: list[str]) -> bytes:
    """The stdout bytes of a git command. A failed command is an error, never an empty change set."""
    proc = subprocess.run(cmd, cwd=root, capture_output=True, timeout=600)
    if proc.returncode:
        # One line: git echoes ref and file names, which must not forge log lines.
        stderr = " ".join(proc.stderr.decode("utf-8", "replace").split())[-300:]
        raise SwarmError(ErrorCode.E_DEP, f"git failed (exit {proc.returncode}): {stderr}")
    return proc.stdout


def resolve_base(root: Path, requested: str | None) -> str | None:
    if not which("git") or sh(["git", "rev-parse", "--is-inside-work-tree"], cwd=root).returncode != 0:
        return None
    candidates = [requested] if requested else ["HEAD~1", "origin/main"]
    return next((cand for cand in candidates
                 if sh(["git", "rev-parse", "--verify", "-q", f"{cand}^{{commit}}"], cwd=root).returncode == 0), None)


def resolve_subject_paths(root: Path, raw_paths: list[str] | None) -> list[Path] | None:
    """None means the whole tree. Otherwise existing paths under root.

    A path that leaves root or does not exist raises E-INPUT before any verdict is recorded.
    """
    if not raw_paths:
        return None
    root_resolved = root.resolve()

    def subject(raw: str) -> Path:
        if not isinstance(raw, str) or not raw.strip():
            raise SwarmError(ErrorCode.E_INPUT, "--path requires a non-empty path relative to --root")
        candidate = Path(raw)
        try:
            target = (candidate if candidate.is_absolute() else root_resolved / candidate).resolve()
        except OSError as exc:
            raise SwarmError(ErrorCode.E_INPUT, f"--path {raw!r} could not be resolved") from exc
        try:
            inside = target == root_resolved or target.is_relative_to(root_resolved)
        except (OSError, ValueError):
            inside = False
        if not inside:
            raise SwarmError(ErrorCode.E_INPUT, f"--path {raw!r} leaves the repository root")
        if not target.exists():
            raise SwarmError(ErrorCode.E_INPUT, f"--path {raw!r} does not exist under {root_resolved}")
        return target

    return list(dict.fromkeys(map(subject, raw_paths)))


def _rel_in_scopes(rel: str, scopes: list[str]) -> bool:
    rel_path = Path(rel)
    return any(scope in ("", ".") or (scope_path := Path(scope)) == rel_path or scope_path in rel_path.parents
               for scope in scopes)


def _subject_rels(root: Path, scopes: list[Path]) -> list[str]:
    root_resolved = root.resolve()
    return [scope.relative_to(root_resolved).as_posix() or "." for scope in scopes]


def collect_changes(root: Path, base: str | None, scopes: list[str] | None = None) -> dict[str, dict]:
    """rel_path -> {added, deleted, lines: [(lineno, text)] for added lines}.

    scopes is None for the whole tree (the historical change set). Otherwise only those
    repo-relative paths, including untracked files under them.
    """
    changes: dict[str, dict] = {}

    def whole(p: Path, rel: str):
        try:
            data = p.read_bytes()
        except OSError:
            data = None
        # Text is analysed whatever its encoding. Only a file that is not source, not UTF-8 and holds a NUL is binary.
        # Invalid UTF-8 is tested by a strict decode, never by U+FFFD in the replacement text: a literal U+FFFD in a
        # valid UTF-8 file is text, and a valid UTF-8 file (NUL included) is analysed.
        if data is None:
            changes[rel] = {"added": 0, "deleted": 0, "lines": [], "binary": True}
            return
        try:
            data.decode("utf-8")
            undecodable = False
        except UnicodeDecodeError:
            undecodable = True
        text = data.decode("utf-8", "replace")
        if p.suffix not in CODE_EXTS and b"\0" in data and undecodable:
            changes[rel] = {"added": 0, "deleted": 0, "lines": [], "binary": True}
            return
        lines = text.splitlines()
        changes[rel] = {"added": len(lines), "deleted": 0, "lines": list(enumerate(lines, 1)), "binary": False}

    if base is None:
        def take_tree_file(p: Path) -> None:
            rel = p.relative_to(root).as_posix()
            if scopes is None or _rel_in_scopes(rel, scopes):
                whole(p, rel)

        kernel.each(take_tree_file, iter_files(root))
        # An explicit file inside a directory the whole-tree walk skips is still in scope.
        if scopes is not None:
            def take_scoped_file(rel: str) -> None:
                if rel not in ("", ".") and rel not in changes and (target := root / rel).is_file():
                    whole(target, rel)

            kernel.each(take_scoped_file, scopes)
        return changes
    end = ["--", "."] if scopes is None else ["--", *(f":(literal){rel}" for rel in scopes)]
    diff = _git_output(root, [*GIT_DIFF, base, *end])
    cur, new_no, is_code = None, 0, False
    # Split on "\n" only: a line holding "\r" or a form feed stays one diff line, so none of it is dropped.
    def take_diff_line(line: bytes) -> None:
        nonlocal cur, is_code, new_no
        if line.startswith(b"+++ "):
            rel = os.fsdecode(line[4:]).removeprefix("b/").strip()
            is_code = Path(rel).suffix in CODE_EXTS
            cur = changes.setdefault(rel, {"added": 0, "deleted": 0, "lines": [], "binary": False}) if rel != "/dev/null" else None
        elif cur is None:
            return
        elif line.startswith(b"@@"):
            m = re.search(rb"\+(\d+)", line)
            new_no = int(m.group(1)) if m else 0
        elif line.startswith(b"+") and not line.startswith(b"+++"):
            cur["binary"] |= not is_code and b"\0" in line
            cur["added"] += 1
            cur["lines"] += [(new_no, part) for part in line[1:].decode("utf-8", "replace").splitlines() or [""]]
            new_no += 1
        elif line.startswith(b"-") and not line.startswith(b"---"):
            cur["binary"] |= not is_code and b"\0" in line
            cur["deleted"] += 1

    kernel.each(take_diff_line, diff.split(b"\n"))

    def blank_binary(change: dict) -> None:
        if change["binary"]:
            change.update(added=0, deleted=0, lines=[])

    kernel.each(blank_binary, changes.values())
    skip = {".swarm", "__pycache__", "node_modules", ".venv", "venv", "dist", "build"}
    # `-z`: names come back as raw bytes, not quoted octal; decoded with the filesystem encoding so the real path is read.
    listed = _git_output(root, ["git", "ls-files", "-z", "--others", "--exclude-standard", *end])

    def take_untracked(rel: str) -> None:
        if rel and not skip & set(Path(rel).parts) and (scopes is None or _rel_in_scopes(rel, scopes)):
            whole(root / rel, rel)

    kernel.each(take_untracked, map(os.fsdecode, listed.split(b"\0")))
    if scopes is not None:
        changes = {rel: ch for rel, ch in changes.items() if _rel_in_scopes(rel, scopes)}
    return changes


def mechanical_checks(changes: dict[str, dict], max_lines: int, self_path: Path, root: Path) -> list[dict]:
    findings, n = [], [0]

    def add(sev, kind, summary, loc, evidence=""):
        n[0] += 1
        findings.append(make_finding(f"RF-{n[0]:03d}", sev, kind, summary, evidence=evidence, location=loc,
                                     owner_suggestion="A05"))

    def report_secret(loc: str, match: re.Match[str]) -> None:
        val = match.group(match.lastindex or 0)
        if PLACEHOLDER_RE.search(val) or (match.lastindex and _entropy(val) < 3.2):
            return
        add("major", "secret", "secret-looking string added (value redacted)", loc, f"value not recorded ({len(val)} chars)")

    def check_file(rel: str, ch: dict) -> None:
        ext = Path(rel).suffix
        is_code = ext in CODE_EXTS
        if ch.get("binary"):
            add("info", "structure", "binary/undecodable file — structural checks only", rel)
            return
        if ch["added"] + ch["deleted"] > max_lines:
            add("major", "size", f"{ch['added'] + ch['deleted']} changed lines exceeds {max_lines}; request a split", rel)
        self_file = (root / rel).resolve() == self_path
        cli = ext != ".py" or any("__main__" in t or "argparse" in t for _, t in ch["lines"])

        def check_line(run: int, line: tuple[int, str]) -> int:
            """Check one added line; the answer is the length of the commented-out code run that ends here."""
            no, text = line
            loc = f"{rel}:{no}"
            if CONTROL_RE.search(text):
                add("major", "encoding", "invisible/bidi control character (possible Trojan-source)", loc)
            if is_code and not self_file and TODO_RE.search(text):
                add("minor", "todo", "TODO/FIXME/XXX marker added", loc, text.strip()[:120])
            if is_code and not self_file and (DEBUG_RE.search(text) or (not cli and PRINT_RE.match(text))):
                add("minor", "debug", "debug statement left in code", loc, text.strip()[:120])
            run = run + 1 if (is_code and CODE_LIKE_RE.match(text)) else 0
            if run == 3:
                add("minor", "dead-code", "commented-out code block (>=3 lines)", loc)
            if not self_file:
                kernel.each(partial(report_secret, loc), filter(None, (rx.search(text) for rx in SECRET_RES)))
            return run

        reduce(check_line, ch["lines"], 0)

    kernel.each_star(check_file, sorted(changes.items()))
    src_changed = any(Path(rel).suffix in CODE_EXTS and not TEST_RE.search(rel) for rel in changes)
    tests_changed = any(TEST_RE.search(rel) for rel in changes)
    if src_changed and not tests_changed:
        add("minor", "coverage", "source files changed but no test files changed", "tests/")
    return findings


def load_extra(path: str | None, offset: int) -> list[dict]:
    if not path:
        return []
    try:
        raw = json.loads(Path(path).read_text())
    except json.JSONDecodeError as exc:
        raise SwarmError(ErrorCode.E_INPUT, f"findings file {path} is not valid JSON (line {exc.lineno})") from exc
    raw = raw.get("findings", raw) if isinstance(raw, dict) else raw
    return [agent_finding(f, i, path) for i, f in enumerate(raw, offset + 1)]


def run(args, ctx) -> dict:
    scopes = resolve_subject_paths(ctx.root, args.path)
    scope_rels = _subject_rels(ctx.root, scopes) if scopes else None
    if ctx.dry_run:
        stats = {"files": 1, "added": 12, "deleted": 3, "per_file": [{"file": "src/example.py", "added": 12, "deleted": 3}]}
        env, recorded = issue_gate(ctx, gate="review", agent_id="A09@dry", findings=[], expires_s=172800,
                                   runs={"rules": "pass", "semantic": "skipped:dry-run"}, simulate=True,
                                   extra={"mode": "rules-only", "diff_base": "HEAD~1", "stats": stats})
        return {"status": "ok", "verdict": "pass", "findings": [], "stats": stats, "dry_run": True, "envelope": env,
                "recorded": sorted(recorded),
                "summary": "dry-run: canned pass verdict"}
    base = resolve_base(ctx.root, args.diff_base)
    changes = collect_changes(ctx.root, base, scope_rels)
    per_file = [{"file": f, "added": c["added"], "deleted": c["deleted"]} for f, c in sorted(changes.items())]
    stats = {"files": len(changes), "added": sum(c["added"] for c in changes.values()),
             "deleted": sum(c["deleted"] for c in changes.values()), "per_file": per_file}
    mechanical = mechanical_checks(changes, args.max_lines, Path(__file__).resolve(), ctx.root)
    extra = load_extra(args.findings_file, len(mechanical))
    own = load_per_target(args.per_target_findings, len(mechanical) + len(extra))
    check_per_target_keys(own, ctx.task_id, ctx.root)
    semantic = extra + [f for items in own.values() for f in items]
    findings = mechanical + semantic
    llm = bool(args.findings_file or args.per_target_findings)
    blocking = ("major", "critical", "blocker")
    runs = {"rules": "fail" if any(f["severity"] in blocking for f in mechanical) else "pass",
            "semantic": ("fail" if any(f["severity"] in blocking for f in semantic) else "pass")
            if llm else "skipped:no-llm-findings"}
    # WR-14: a gate task's target gets the shared findings plus only the findings attributed to it
    per_target = {t: mechanical + extra + items for t, items in own.items()} if args.per_target_findings else None
    env, recorded = issue_gate(ctx, gate="review", agent_id="A09@local", findings=findings, runs=runs, expires_s=172800,
                               per_target=per_target,
                               extra={"mode": "rules+semantic" if llm else "rules-only",
                                      "diff_base": base or "whole-tree", "stats": {k: v for k, v in stats.items() if k != "per_file"}})
    verdict = env["payload"]["verdict"]
    return {"recorded": sorted(recorded), "status": "ok" if verdict == "pass" else "fail", "verdict": verdict, "findings": findings, "stats": stats,
            "runs": runs, "diff_base": base or "whole-tree", "envelope": env,
            "summary": f"review gate {verdict.upper()} — {stats['files']} files, +{stats['added']}/-{stats['deleted']}, "
                       f"{len(findings)} findings (base: {base or 'whole-tree'})"}


def add_args(p):
    p.add_argument("--path", action="append", default=None,
                   help="limit the diff to this path under --root (repeatable; omitted: whole tree or --diff-base)")
    p.add_argument("--diff-base", help="git ref to diff against (default: HEAD~1, then origin/main, else whole tree)")
    p.add_argument("--findings-file", help="JSON list of additional (LLM semantic) findings to merge into every target's verdict")
    p.add_argument("--per-target-findings",
                   help="JSON object {target task id: [findings]}: each gate target's verdict gets only its own findings "
                        "(targets it omits get every finding)")
    p.add_argument("--max-lines", type=int, default=800, help="changed-lines threshold per file for a major 'size' finding")


# Engine selector (swarm/engine_select.py). The default row stays Python. `GSD_ENGINE=rust` serves the grammar `gates::rev_gate`
# accepts (`--json`, not `--dry-run`) and leaves every other argv to this body. `ENGINE_ROUTES` is the seam a route registers in.
# The route writes (the binary records the review gate's verdict in issue_gate's transaction), so it is a write route: Python
# answers only a binary reply that says nothing was written. A route that commits a verdict reports a committed outcome
# as final, so Python is not re-run.
def _binary_env(route: str) -> dict[str, str]:
    from swarm.engine_select import BINARY_ENV_NAMES
    names = set(BINARY_ENV_NAMES) | {"XDG_CONFIG_HOME", "SWARM_SIGNING_KEY", "SWARM_ED25519_KEY", "SWARM_ED25519_KEY_FILE",
                                     "SWARM_REQUIRE_KEY", "SWARM_ALLOW_INSECURE_DEV_KEY", "SWARM_AGENT_SESSION"}
    if route != "rev-gate":
        raise KeyError(route)
    return {key: value for key, value in os.environ.items() if key in names}


def _claims_rev(argv: list[str]) -> bool:
    return "--json" in argv and "--dry-run" not in argv and "--help" not in argv and "-h" not in argv


def _rev_commit(call, before, effects_path, reply, stdout):
    # The binary has committed the verdict and its reply is final; the gate routes write no effects manifest to replay.
    return reply, stdout


ENGINE_ROUTES: tuple = ()


if __name__ == "__main__":
    script = AgentScript("A09", "rev_gate", run, description=__doc__, add_args=add_args)
    answer = None
    if os.environ.get("GSD_ENGINE", "python") not in ("python", "") or ENGINE_ROUTES:
        from swarm import engine_select
        answer = engine_select.run_gate_engine(
            script, ENGINE_ROUTES, sys.argv[1:], claims=_claims_rev, route_name="rev-gate", binary_env=_binary_env,
            env_keys=("SWARM_DIR", "SWARM_TASK_ID", "SWARM_CORRELATION_ID", "SWARM_AGENT_SESSION"), commit=_rev_commit)
    sys.exit(answer if answer is not None else script.main())
