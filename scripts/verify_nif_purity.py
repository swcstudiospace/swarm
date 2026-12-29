#!/usr/bin/env python3
"""NIF leaf purity and scheduler-classification audit (Waves 5/6, HITL-01/02 option a).

Checks:
1. `gsd-nif-core` is a workspace member with no pyo3 / tokio / python dependencies.
2. No Cargo profile in the workspace sets `panic = "abort"` (NIF-reachable crates must unwind).
3. `cargo tree -e features -p gsd-nif-core` shows no pyo3 and no tokio net/io features.
4. Every `#[rustler::nif]` in `crates/gsd-nif/src/lib.rs` is classified: the pure allowlist
   (`version`) stays on the normal scheduler; everything else carries `schedule = "DirtyCpu"`
   or `schedule = "DirtyIo"`.
5. The built `gsd_nif` cdylib links no libpython (`ldd` and `nm -D` show no Python symbols).
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from itertools import starmap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PURE_NIF_ALLOWLIST = frozenset({"version"})
FORBIDDEN_LEAF_DEPS = frozenset({"pyo3", "tokio", "inventory", "gsd-python", "rustler"})
NIF_DECL = re.compile(r"#\[rustler::nif([^\]]*)\]\s*pub fn ([a-z_][a-z0-9_]*)")


def check_manifest(root: Path) -> list[str]:
    problems: list[str] = []
    root_cargo = tomllib.loads((root / "Cargo.toml").read_text(encoding="utf-8"))
    members = root_cargo.get("workspace", {}).get("members", [])
    if "crates/gsd-nif-core" not in members:
        problems.append("crates/gsd-nif-core is not a workspace member")
    profiles = root_cargo.get("profile", {})
    problems.extend(
        f"profile {name!r} sets panic = \"abort\" (NIF-reachable crates must unwind)"
        for name, body in profiles.items()
        if isinstance(body, dict) and body.get("panic") == "abort"
    )
    leaf_cargo = tomllib.loads((root / "crates/gsd-nif-core/Cargo.toml").read_text(encoding="utf-8"))
    deps = set((leaf_cargo.get("dependencies") or {}).keys())
    bad = sorted(deps & FORBIDDEN_LEAF_DEPS)
    if bad:
        problems.append(f"gsd-nif-core has forbidden dependencies: {bad}")
    nif_cargo = tomllib.loads((root / "crates/gsd-nif/Cargo.toml").read_text(encoding="utf-8"))
    if "gsd-nif-core" not in (nif_cargo.get("dependencies") or {}):
        problems.append("gsd-nif does not depend on gsd-nif-core")
    return problems


def check_classification(root: Path) -> list[str]:
    text = (root / "crates/gsd-nif/src/lib.rs").read_text(encoding="utf-8")
    decls = NIF_DECL.findall(text)
    if not decls:
        return ["no #[rustler::nif] functions found in gsd-nif"]

    def scheduling_problem(attrs: str, name: str) -> str | None:
        scheduled = re.search(r'schedule\s*=\s*"(DirtyCpu|DirtyIo)"', attrs)
        if name in PURE_NIF_ALLOWLIST:
            return f"pure NIF {name} must stay on the normal scheduler" if scheduled else None
        return None if scheduled else f"NIF {name} must declare schedule = \"DirtyCpu\" or \"DirtyIo\""

    return list(filter(None, starmap(scheduling_problem, decls)))


def check_cargo_tree(root: Path) -> tuple[list[str], str]:
    proc = subprocess.run(
        ["cargo", "tree", "-e", "features", "-p", "gsd-nif-core", "--prefix", "none"],
        cwd=root, capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        return [f"cargo tree failed: {proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else proc.returncode}"], ""
    tree = proc.stdout
    problems: list[str] = []
    if "pyo3" in tree:
        problems.append("gsd-nif-core dependency tree contains pyo3")
    if "gsd-python" in tree:
        problems.append("gsd-nif-core dependency tree contains gsd-python")
    if re.search(r"\btokio feature \"(net|io-driver|io-util)\"", tree):
        problems.append("gsd-nif-core dependency tree pulls tokio net/io features")
    return problems, tree


def find_cdylib(root: Path) -> Path | None:
    candidates = (root / rel for rel in ("target/debug/libgsd_nif.so", "target/release/libgsd_nif.so"))
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def check_artifact(root: Path, *, build: bool) -> tuple[list[str], dict[str, object]]:
    lib = find_cdylib(root)
    if lib is None and build:
        subprocess.run(["cargo", "build", "-p", "gsd_nif"], cwd=root, check=False, capture_output=True, text=True)
        lib = find_cdylib(root)
    if lib is None:
        return ["built gsd_nif cdylib not found (run cargo build -p gsd_nif)"], {"artifact": None}
    problems: list[str] = []
    ldd = subprocess.run(["ldd", str(lib)], capture_output=True, text=True, check=False).stdout
    if "python" in ldd.lower():
        problems.append(f"ldd shows a python dependency for {lib.name}")
    nm = subprocess.run(["nm", "-D", str(lib)], capture_output=True, text=True, check=False).stdout
    py_symbols = [line.strip() for line in nm.splitlines() if re.search(r"\bPy(Initialize|Finalize|Run|_)|libpython", line)]
    if py_symbols:
        problems.append(f"nm -D shows Python symbols: {py_symbols[:3]}")
    return problems, {"artifact": str(lib.relative_to(root)), "ldd_has_python": "python" in ldd.lower(), "python_symbol_count": len(py_symbols)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-build", action="store_true", help="do not build the cdylib if missing")
    parser.add_argument("--skip-artifact", action="store_true", help="skip ldd/nm checks")
    args = parser.parse_args(argv)
    if args.dry_run:
        if args.json:
            print(json.dumps({"status": "ok", "dry_run": True, "agent": "A01", "script": "verify_nif_purity",
                              "summary": "dry-run: verify_nif_purity would audit the NIF leaf, profiles, tree and artifact"},
                             sort_keys=True))
        else:
            print("dry-run: verify_nif_purity would audit the NIF leaf, profiles, tree and artifact")
        return 0
    problems = check_manifest(ROOT) + check_classification(ROOT)
    tree_problems, _tree = check_cargo_tree(ROOT)
    problems += tree_problems
    artifact: dict[str, object] = {"skipped": True}
    if not args.skip_artifact:
        art_problems, artifact = check_artifact(ROOT, build=not args.no_build)
        problems += art_problems
    report = {"ok": not problems, "problems": problems, "artifact": artifact,
              "pure_nif_allowlist": sorted(PURE_NIF_ALLOWLIST)}
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        print("nif-purity: ok" if report["ok"] else "nif-purity: FAILED")
        sys.stderr.writelines(f"  - {p}\n" for p in problems)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
