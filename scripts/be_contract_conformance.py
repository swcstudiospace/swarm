#!/usr/bin/env python3
"""A05 — check backend route implementations against an A03 `api.contract`.

Given --contract (OpenAPI 3.x JSON or YAML) and --root, greps route definitions
in source (FastAPI/Flask decorators, Express `app.get(...)`/`router.post(...)`,
Go net/http `HandleFunc`, chi/gorilla/gin `r.Get(...)`) and reports:
  * contract paths+methods with no implementation  (major ⇒ E-CONTRACT)
  * implemented routes not present in the contract  (minor ⇒ contract.change.request)
Path parameters are normalised ({id}, :id, <int:id>, {id:[0-9]+}) before comparison.
"""
from __future__ import annotations
import json
import re
import sys
from itertools import dropwhile, takewhile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.script_base import AgentScript, iter_files  # noqa: E402
from swarm.gates import make_finding  # noqa: E402
from swarm.continuum import kernel  # noqa: E402

METHODS = ("get", "post", "put", "patch", "delete", "head", "options")
SRC_EXTS = (".py", ".js", ".ts", ".mjs", ".cjs", ".go")
ROUTE_PATTERNS = [
    # FastAPI / Flask: @app.get("/x"), @router.route("/x", methods=["GET"])
    re.compile(r"@\w+(?:\.\w+)*\.(get|post|put|patch|delete|head|options)\(\s*['\"]([^'\"]+)['\"]"),
    re.compile(r"@\w+(?:\.\w+)*\.route\(\s*['\"]([^'\"]+)['\"](?:.*?methods\s*=\s*\[([^\]]*)\])?"),
    # Express / Koa / Hono: app.get('/x', ...), router.post("/x", ...)
    re.compile(r"\b(?:app|router|server|api|r)\s*\.\s*(get|post|put|patch|delete|head|options)\(\s*['\"`]([^'\"`]+)['\"`]"),
    # Go chi/gorilla/gin: r.Get("/x", ...), router.POST("/x", ...)
    re.compile(r"\b\w+\.(Get|Post|Put|Patch|Delete|Head|Options|GET|POST|PUT|PATCH|DELETE)\(\s*\"([^\"]+)\""),
    # Go net/http: http.HandleFunc("/x", ...) / mux.Handle("/x", ...)  (method unknown ⇒ any)
    re.compile(r"\.(?:HandleFunc|Handle)\(\s*\"([^\"]+)\""),
]


def norm_path(p: str) -> str:
    p = p.split("?")[0].rstrip("/") or "/"
    p = re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", p)          # Flask <int:id>
    p = re.sub(r"\{(\w+):[^}]*\}", r"{\1}", p)             # chi {id:[0-9]+}, {id:int}, {path:path}
    p = re.sub(r":(\w+)", r"{\1}", p)                      # Express :id (after chi, so '{id:int}' is already '{id}')
    return re.sub(r"\{[^}]+\}", "{}", p)                   # anonymise param names


def load_contract(path: Path) -> dict:
    text = path.read_text()
    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore
            return yaml.safe_load(text) or {}
        except ImportError:
            return _yaml_paths_fallback(text)
    return json.loads(text)


def _yaml_paths_fallback(text: str) -> dict:
    """Minimal YAML reader: extracts `paths:` → path → method keys by indentation only."""
    header = r"^paths:\s*$"
    from_paths = dropwhile(lambda line: not re.match(header, line), text.splitlines())
    block = list(takewhile(lambda line: re.match(header, line) or not re.match(r"^\S", line), from_paths))
    starts = [(i, m.group(1)) for i, line in enumerate(block) if (m := re.match(r"^  (/\S*):\s*$", line))]
    ends = [i for i, _ in starts[1:]] + [len(block)]
    return {"paths": {
        path: {m.group(1).lower(): {} for line in block[start + 1:end]
               if (m := re.match(r"^    (\w+):\s*$", line)) and m.group(1).lower() in METHODS}
        for (start, path), end in zip(starts, ends)
    }}


def contract_routes(doc: dict) -> set[tuple[str, str]]:
    return {(m.upper(), norm_path(p))
            for p, ops in (doc.get("paths") or {}).items() if isinstance(ops, dict)
            for m in ops if m.lower() in METHODS}


def _match_route(pat: re.Pattern[str], line: str) -> tuple[list[str], str] | None:
    """(methods, path) that `pat` finds declared on `line`."""
    m = pat.search(line)
    if not m:
        return None
    g = m.groups()
    if len(g) == 1:
        return ["ANY"], g[0]
    if pat is ROUTE_PATTERNS[1]:
        return [x.strip(" '\"").upper() for x in (g[1] or "GET").split(",") if x.strip()], g[0]
    return [g[0].upper()], g[1]


def _source_lines(root: Path, f: Path) -> list[str]:
    """The lines of a source file that may declare routes: none for test trees and unreadable files."""
    if any(part in ("tests", "test", "__tests__", "spec") for part in f.relative_to(root).parts):
        return []
    try:
        return f.read_text(errors="ignore").splitlines()
    except OSError:
        return []


def implemented_routes(root: Path, prefix: str) -> dict[tuple[str, str], str]:
    found: dict[tuple[str, str], str] = {}
    declared = (
        ((meth, norm_path(prefix + path)), f"{f.relative_to(root)}:{i}")
        for f in iter_files(root, exts=SRC_EXTS)
        for i, line in enumerate(_source_lines(root, f), 1)
        if not line.lstrip().startswith(("#", "//", "*"))
        for methods, path in filter(None, (_match_route(pat, line) for pat in ROUTE_PATTERNS))
        if path.startswith("/")
        for meth in methods
    )
    kernel.each_star(found.setdefault, declared)  # the first declaration of a route wins
    return found


def run(args, ctx) -> dict:
    if ctx.dry_run:
        return {"status": "ok", "contract_routes": 3, "implemented_routes": 3, "missing": [], "extra": [],
                "findings": [], "dry_run": True, "summary": "dry-run: 3/3 contract routes implemented, 0 extra"}
    impl = implemented_routes(ctx.root, args.prefix.rstrip("/"))
    if not args.contract:
        return {"status": "ok", "contract_routes": 0, "implemented_routes": len(impl), "missing": [],
                "extra": sorted(f"{m} {p} ({loc})" for (m, p), loc in impl.items()), "findings": [],
                "summary": f"no --contract given; inventoried {len(impl)} implemented routes"}
    cpath = Path(args.contract)
    if not cpath.is_absolute():
        cpath = ctx.root / cpath
    if not cpath.exists():
        return {"status": "fail", "findings": [make_finding("BC-000", "major", "input", f"contract not found: {cpath}",
                                                            owner_suggestion="A03")],
                "summary": f"E-INPUT: contract file {cpath} missing"}
    want = contract_routes(load_contract(cpath))
    have_any = {p for (m, p) in impl if m == "ANY"}
    unimplemented = [(meth, path) for meth, path in sorted(want) if (meth, path) not in impl and path not in have_any]
    want_paths = {p for _, p in want}
    undocumented = [(meth, path, loc) for (meth, path), loc in sorted(impl.items())
                    if (meth, path) not in want and not (meth == "ANY" and path in want_paths)]
    missing = [f"{meth} {path}" for meth, path in unimplemented]
    extra = [f"{meth} {path} ({loc})" for meth, path, loc in undocumented]
    findings = [make_finding(f"BC-{n:03d}", "major", "contract", f"contract route {meth} {path} has no implementation",
                             evidence=str(cpath.name), owner_suggestion="A05")
                for n, (meth, path) in enumerate(unimplemented, 1)]
    findings += [make_finding(f"BC-{n:03d}", "minor", "contract",
                              f"implemented route {meth} {path} not in contract (needs contract.change.request)",
                              location=loc, owner_suggestion="A03")
                 for n, (meth, path, loc) in enumerate(undocumented, len(findings) + 1)]
    status = "fail" if missing else "ok"
    return {"status": status, "contract": str(cpath), "contract_routes": len(want), "implemented_routes": len(impl),
            "missing": missing, "extra": extra, "findings": findings,
            "summary": f"contract conformance {status.upper()} — {len(want)-len(missing)}/{len(want)} routes implemented, "
                       f"{len(extra)} undocumented"}


def add_args(p):
    p.add_argument("--contract", help="OpenAPI 3.x contract (json/yaml); omit to only inventory routes")
    p.add_argument("--prefix", default="", help="mount prefix applied to implemented routes, e.g. /api/v1")


if __name__ == "__main__":
    sys.exit(AgentScript("A05", "be_contract_conformance", run, description=__doc__, add_args=add_args).main())
