#!/usr/bin/env python3
"""A14 — dependency freshness, pin hygiene, tech-debt register and CVE-driven patch tasks.

Parses requirements*.txt / pyproject.toml / package.json / go.mod / Cargo.toml for
declared dependencies, flags unpinned or wildcard versions (a pin is one exact version; a compound spec such as
`==1.2.3,<2` is a range), runs `pip list --outdated`
and `npm outdated` when those tools exist (else `skipped:tool-missing`), scans source
for TODO/FIXME/HACK/XXX/deprecated markers into .swarm/debt_register.json (with git
age per file), and cross-matches an optional --cve-file against declared deps to open
signed `patch.task` payloads (24 h deadline for critical/KEV) under .swarm/patch_tasks/.
"""
from __future__ import annotations
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.script_base import AgentScript, sh, which, iter_files  # noqa: E402
from swarm.gates import make_finding  # noqa: E402
from swarm.envelope import build_envelope, sign_envelope  # noqa: E402
from swarm.paths import swarm_dir  # noqa: E402
from swarm.continuum import kernel  # noqa: E402

SRC_EXTS = (".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt", ".rb", ".sh", ".yaml", ".yml")
DEBT_RE = re.compile(r"\b(TODO|FIXME|HACK|XXX)\b|\bdeprecated\b", re.I)
# One exact version, bare or v-prefixed, two to four numeric components; a compound spec (`1.2.3,<2`, `1.2.3 || ^2`) has
# a comma or space after the version, so it never matches and is a range.
EXACT_SEMVER = re.compile(r"v?\d+(?:\.\d+){1,3}[\w.+-]*")
# After `==` / `===` (PEP 440 allows whitespace after the operator): `==1` and `==1!2.0` are exact too.
PIN_BODY = re.compile(r"v?\d+(?:\.\d+)*[\w.+!-]*")
OPERATOR = re.compile(r"(={1,3})\s*(.*)", re.S)
# a wildcard component (x, X, *) in the dotted numeric core, e.g. 1.2.x or == 1.2.*: a floating range, never an exact pin.
# Build/prerelease tails (1.2.3-rc.1, 1.2.3+build.x) come after the core and do not match.
X_RANGE = re.compile(r"(?:===?|=)?\s*v?(?:\d+\.)+[xX*](?![A-Za-z0-9])")
WILDCARDS = {"", "*", "latest", "x", ">=0", "any"}


def _pin_state(spec: str) -> str:
    """pinned = one exact version (`1.2.3`, `v1.2.3`, `=1.2.3`, `== 1.2.3`, `===1.2.3`, `==1`); wildcard = no real
    constraint (`*`, `latest`, `x`, `any`, `>=0`, empty, also behind `==`: `==*`, bare `==`); range = everything else,
    including a wildcard component (`1.x`, `== 1.2.*`) and every compound spec (`==1.2.3,<2`, `==1.2.3 || ^2`)."""
    s = spec.strip().strip('"').strip("'").strip()
    op = OPERATOR.fullmatch(s)
    body = op.group(2).strip() if op else s
    if s.lower() in WILDCARDS or body.lower() in WILDCARDS or s.startswith("*") or "latest" in s.lower():
        return "wildcard"
    if X_RANGE.match(s):
        return "range"
    if op is None:
        return "pinned" if EXACT_SEMVER.fullmatch(s) else "range"
    if op.group(1) == "=":  # npm `=1.2.3`; a single `=1` is the range 1.x there
        return "pinned" if EXACT_SEMVER.fullmatch(body) else "range"
    return "pinned" if PIN_BODY.fullmatch(body) else "range"  # ^, ~, >=, <, ~=, etc. are ranges too


def _dep(eco, name, spec, path) -> dict:
    return {"ecosystem": eco, "name": name, "spec": spec, "pin": _pin_state(spec), "file": path}


def parse_deps(root: Path) -> list[dict]:
    deps = [
        _dep("pypi", m.group(1).split("[")[0], m.group(2).split(";")[0].strip(), str(req.relative_to(root)))
        for req in sorted(root.glob("requirements*.txt")) + sorted(root.glob("requirements/*.txt"))
        for raw in req.read_text(errors="ignore").splitlines()
        for line in (raw.split("#", 1)[0].strip(),)
        if line and not line.startswith(("-", "git+", "http"))
        if (m := re.match(r"^([A-Za-z0-9_.\-\[\]]+)\s*(.*)$", line))
    ]
    pyproj = root / "pyproject.toml"
    if pyproj.exists():
        text, data = pyproj.read_text(errors="ignore"), {}
        try:
            import tomllib  # py3.11+; regex fallback below
            data = tomllib.loads(text)
        except Exception:  # noqa: BLE001
            pass
        items = list((data.get("project") or {}).get("dependencies", []))
        items.extend(
            f"{k}{v if isinstance(v, str) else (v or {}).get('version', '*')}"
            for k, v in ((data.get("tool") or {}).get("poetry", {}).get("dependencies", {}) or {}).items()
        )
        items = items or re.findall(r'"([A-Za-z0-9_.\-]+[^"]*)"', text.split("dependencies", 1)[-1][:4000])
        deps.extend(
            _dep("pypi", m.group(1), m.group(2).split(";")[0].strip(), "pyproject.toml")
            for item in items
            if (m := re.match(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?\s*(.*)$", item)) and m.group(1).lower() != "python"
        )
    pkg = root / "package.json"
    if pkg.exists():
        try:
            pj = json.loads(pkg.read_text(errors="ignore"))
        except json.JSONDecodeError:
            pj = {}
        deps.extend(
            _dep("npm", k, str(v), "package.json")
            for section in ("dependencies", "devDependencies")
            for k, v in (pj.get(section) or {}).items()
        )
    gomod = root / "go.mod"
    if gomod.exists():
        deps.extend(
            _dep("go", m.group(1), m.group(2), "go.mod")
            for m in re.finditer(r"^\s*([\w./\-]+\.[\w/\-]+)\s+(v?[\w.+\-]+)", gomod.read_text(errors="ignore"), re.M)
        )
    cargo = root / "Cargo.toml"
    if cargo.exists():
        deps.extend(
            _dep("cargo", m.group(1), m.group(2) or m.group(3) or "*", "Cargo.toml")
            for sect in re.split(r"^(?=\[)", cargo.read_text(errors="ignore"), flags=re.M)
            if sect.startswith("[") and "dependencies" in sect.split("]", 1)[0]
            for m in re.finditer(r'^\s*([\w\-]+)\s*=\s*(?:"([^"]*)"|\{[^}]*version\s*=\s*"([^"]*)")', sect, re.M)
        )
    return deps


def outdated(root: Path, deps: list[dict]) -> dict:
    out = {}
    if any(d["ecosystem"] == "pypi" for d in deps):
        proc = sh([sys.executable, "-m", "pip", "list", "--outdated", "--format=json", "--disable-pip-version-check"], cwd=root, timeout=120)
        try:
            names = {d["name"].lower().replace("_", "-") for d in deps}
            out["pip"] = [p for p in json.loads(proc.stdout or "[]") if p.get("name", "").lower().replace("_", "-") in names]
        except ValueError:
            out["pip"] = "skipped:tool-missing"
    if any(d["ecosystem"] == "npm" for d in deps):
        proc = sh(["npm", "outdated", "--json"], cwd=root, timeout=120) if which("npm") else None
        try:
            out["npm"] = json.loads(proc.stdout or "{}") if proc else "skipped:tool-missing"
        except ValueError:
            out["npm"] = "skipped:tool-missing"
    return out


def _debt_entry(root: Path, path: Path, git: bool) -> tuple[str, dict] | None:
    """(relative path, marker counts and age) for one source file, or None when it holds no marker."""
    if path.stat().st_size > 1_000_000:
        return None
    counts = Counter((m.group(1) or "DEPRECATED").upper() for m in DEBT_RE.finditer(path.read_text(errors="ignore")))
    if not counts:
        return None
    rel = str(path.relative_to(root))
    entry = {"counts": dict(counts), "total": counts.total(), "age_days": None}
    if git:
        proc = sh(["git", "log", "-1", "--format=%ct", "--", rel], cwd=root, timeout=30)
        if proc.stdout.strip().isdigit():
            entry["age_days"] = round((time.time() - int(proc.stdout.strip())) / 86400, 1)
    return rel, entry


def debt_register(root: Path, max_age_days: int) -> dict:
    git = which("git") and sh(["git", "rev-parse", "--is-inside-work-tree"], cwd=root, timeout=30).returncode == 0
    by_file = dict(filter(None, (_debt_entry(root, path, git) for path in iter_files(root, exts=SRC_EXTS))))
    total = sum(entry["total"] for entry in by_file.values())
    items = [{"item_id": f"TD-{i+1:03d}", "kind": "code", "source": "marker-scan", "location": f,
              "impact": f"{e['total']} debt marker(s)", "est_effort_h": e["total"],
              "priority_score": min(100, e["total"] * 10 + (20 if (e["age_days"] or 0) > max_age_days else 0))}
             for i, (f, e) in enumerate(sorted(by_file.items(), key=lambda kv: -kv[1]["total"]))]
    return {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "total_markers": total,
            "files": by_file, "items": items, "git": "ok" if git else "skipped:tool-missing"}


def _patch_task(cve: dict, dep: dict, task_id: str, corr, root: Path) -> dict:
    """The signed patch.task envelope for one CVE that applies to one dependency."""
    spec = dep["spec"]
    sev = str(cve.get("severity", "medium")).lower()
    urgent = sev in ("critical", "kev") or bool(cve.get("kev"))
    payload = {"task_id": f"{task_id}-{cve.get('cve', 'CVE')}", "kind": "security-patch",
               "driver": f"{cve.get('cve')} ({sev}{', KEV' if cve.get('kev') else ''})",
               "targets": [f"{dep['ecosystem']}:{dep['name']}@{spec or '*'}"],
               "deadline_s": 86400 if urgent else 7 * 86400, "gate_path": "standard",
               "risk_class": "high" if urgent else "medium", "owner_class": "A05+A14",
               "confidence": "high" if dep["pin"] == "pinned" else "needs-triage"}
    return sign_envelope(build_envelope(source="A14@local", target="A01", msg_type="patch.task", payload=payload,
                                        correlation_id=corr, priority="P0" if urgent else "P1", risk_class=payload["risk_class"]),
                         root=root)


def _pinned_elsewhere(cve: dict, dep: dict) -> bool:
    """True when the dependency is pinned to a version other than the vulnerable one."""
    version = str(cve.get("version", ""))
    return bool(dep["pin"] == "pinned" and version and version not in dep["spec"])


def cve_match(cves: list[dict], deps: list[dict], task_id: str, corr, root: Path) -> list[dict]:
    norm = lambda n: n.lower().replace("_", "-")  # noqa: E731
    return [
        _patch_task(cve, dep, task_id, corr, root)
        for cve in cves
        for dep in deps
        if norm(dep["name"]) == norm(cve.get("package", "")) and not _pinned_elsewhere(cve, dep)
    ]


def run(args, ctx) -> dict:
    if ctx.dry_run:
        return {"status": "ok", "dry_run": True, "deps": [{"ecosystem": "pypi", "name": "requests", "spec": "==2.32.0", "pin": "pinned"}],
                "unpinned": [], "outdated": {"pip": "skipped:tool-missing"}, "debt": {"total_markers": 0, "items": []},
                "patch_tasks": [], "findings": [], "summary": "dry-run: canned dependency report (0 unpinned, 0 CVE matches)"}
    deps = parse_deps(ctx.root)
    findings = []
    unpinned = [d for d in deps if d["pin"] != "pinned"]
    findings.extend(
        make_finding(f"MF-{i+1:03d}", "major" if d["pin"] == "wildcard" else "minor", "deps",
                     f"{d['name']} is {d['pin']} ({d['spec'] or 'no version'})", location=d["file"], owner_suggestion="A14")
        for i, d in enumerate(unpinned)
    )
    out = outdated(ctx.root, deps)
    debt = debt_register(ctx.root, args.max_age_days)
    swarm_dir(ctx.root, create=True)
    (swarm_dir(ctx.root) / "debt_register.json").write_text(json.dumps(debt, indent=2))
    tasks = []
    if args.cve_file:
        cves = json.loads(Path(args.cve_file).read_text())
        tasks = cve_match(cves if isinstance(cves, list) else cves.get("cves", []), deps, args.task_id or "T-unassigned",
                          ctx.correlation_id, ctx.root)
        tdir = swarm_dir(ctx.root) / "patch_tasks"
        tdir.mkdir(exist_ok=True)

        def open_patch_task(t: dict) -> None:
            (tdir / f"{t['payload']['task_id']}.json").write_text(json.dumps(t, indent=2))
            findings.append(make_finding(f"MF-{len(findings)+1:03d}", "critical" if t["payload"]["deadline_s"] == 86400 else "major",
                                         "cve", t["payload"]["driver"], evidence=t["payload"]["targets"][0], owner_suggestion="A05"))

        kernel.each(open_patch_task, tasks)
    status = "fail" if any(f["severity"] in ("major", "critical", "blocker") for f in findings) else "ok"
    return {"status": status, "deps": deps, "unpinned": unpinned, "outdated": out, "debt": debt,
            "patch_tasks": [t["payload"] for t in tasks], "findings": findings,
            "summary": f"{len(deps)} deps ({len(unpinned)} unpinned), {debt['total_markers']} debt markers, "
                       f"{len(tasks)} patch task(s) opened"}


def add_args(p):
    p.add_argument("--cve-file", help="JSON list of {package, version, cve, severity, kev?} to cross-match")
    p.add_argument("--max-age-days", type=int, default=90, help="debt markers older than this get a priority boost")


if __name__ == "__main__":
    sys.exit(AgentScript("A14", "maint_deps", run, description=__doc__, add_args=add_args).main())
