#!/usr/bin/env python3
"""Audit which workspace crates are reachable through a shipped door.

A door is an entry point that actually ships: the native PyO3 extension
``swarm._native`` (stubbed in ``swarm/_native.pyi``) and the ``gsd_engine``
binary of ``gsd-adapter``. Each workspace member crate (from
``cargo metadata --no-deps``) is classified as:

- ``native``: the crate name appears in ``swarm/_native.pyi``;
- ``nif``: the crate is loaded by the Elixir/Phoenix control plane
  (``crate: :<name>`` in ``elixir/swarm_control/lib/swarm_control/native.ex``);
- ``engine``: the crate is ``gsd-adapter`` (owner of the ``gsd_engine``
  binary) or a direct dependency of it per cargo metadata;
- ``library``: a dependency of a door crate (transitively, through other
  library crates);
- ``excluded``: named in the workspace ``exclude`` list of the root
  ``Cargo.toml`` (such crates are not workspace members, so they are
  reported separately, under ``excluded``);
- ``none``: none of the above. Every non-excluded crate with this door is
  listed under ``unwired``; no wiring is invented for it.

Dev-dependencies do not wire a crate into a door and are ignored.

The result is written to ``docs/crate-reachability.json`` as
``{"crates": [{"crate", "door", "via"}, ...], "excluded": [...],
"unwired": [...]}``, each list sorted by crate name. ``via`` names what
the crate is reached through: the stub path for ``native``, ``gsd_engine``
for ``engine``, the depending door/library crate for ``library``, the
exclude list for ``excluded``, and empty for ``none``.

Run without flags to regenerate the file; ``--check`` fails (exit 1) when
the checked-in file differs from a fresh run. Exit 2 means a source
(cargo metadata, ``Cargo.toml``, the stub) is unreadable or malformed.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tomllib
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = Path("docs") / "crate-reachability.json"
NATIVE_STUB = Path("swarm") / "_native.pyi"
NIF_LOADER = Path("elixir") / "swarm_control" / "lib" / "swarm_control" / "native.ex"
ENGINE_CRATE = "gsd-adapter"
ENGINE_BINARY = "gsd_engine"


class ReachabilityError(Exception):
    """A reachability source is missing or malformed."""


def _exclude_names(root: Path) -> list[str]:
    """Crate names in the root Cargo.toml workspace ``exclude`` list.

    The name is the final path component: an excluded crate's own manifest
    need not be valid (the root Cargo.toml notes gsd-cli's is not), so it
    is never parsed.
    """
    try:
        cargo = tomllib.loads((root / "Cargo.toml").read_text(encoding="utf-8"))
        exclude = cargo["workspace"]["exclude"]
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, KeyError, TypeError) as exc:
        raise ReachabilityError(f"root Cargo.toml unreadable or malformed ({type(exc).__name__})") from exc
    if not isinstance(exclude, list) or not all(isinstance(item, str) for item in exclude):
        raise ReachabilityError("root Cargo.toml workspace.exclude is not a list of paths")
    return sorted({Path(item).name for item in exclude if Path(item).name})


def _metadata(root: Path) -> dict:
    try:
        proc = subprocess.run(
            ["cargo", "metadata", "--no-deps", "--format-version", "1"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise ReachabilityError(f"cargo metadata could not run ({exc.strerror})") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip().splitlines()
        raise ReachabilityError(f"cargo metadata failed: {detail[-1] if detail else 'unknown error'}")
    try:
        meta = json.loads(proc.stdout)
        packages = meta["packages"]
        members = meta["workspace_members"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ReachabilityError(f"cargo metadata output malformed ({type(exc).__name__})") from exc
    if not isinstance(packages, list) or not isinstance(members, list):
        raise ReachabilityError("cargo metadata output malformed (packages/workspace_members)")
    return meta


def _shipped_door(name: str, stub_text: str, nif_text: str) -> tuple[str, str] | None:
    """(door, via) when the native stub or the NIF loader names the crate."""
    if name in stub_text:
        return "native", str(NATIVE_STUB)
    if nif_text and f"crate: :{name.replace('-', '_')}" in nif_text:
        return "nif", str(NIF_LOADER)
    return None


def reachability(root: Path) -> dict:
    """The reachability document for the workspace rooted at ``root``."""
    meta = _metadata(root)
    by_id = {pkg["id"]: pkg for pkg in meta["packages"] if isinstance(pkg, dict) and "id" in pkg}
    try:
        packages = [by_id[member] for member in meta["workspace_members"]]
        names = {pkg["name"] for pkg in packages}
    except (KeyError, TypeError) as exc:
        raise ReachabilityError("cargo metadata workspace members malformed") from exc

    try:
        stub_text = (root / NATIVE_STUB).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ReachabilityError(f"{NATIVE_STUB} unreadable ({type(exc).__name__})") from exc

    try:
        nif_text = (root / NIF_LOADER).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        nif_text = ""

    # Workspace-internal, non-dev dependencies: crate -> its dependencies,
    # and the reverse map crate -> the crates that depend on it (sorted).
    deps: dict[str, list[str]] = {
        pkg["name"]: sorted(
            {
                dep["name"]
                for dep in pkg.get("dependencies", [])
                if isinstance(dep, dict) and dep.get("name") in names and dep.get("kind") != "dev"
            }
        )
        for pkg in packages
    }
    dependents = {name: sorted(parent for parent, used in deps.items() if name in used) for name in names}

    engine = next((pkg for pkg in packages if pkg["name"] == ENGINE_CRATE), None)
    if engine is None or not any(
        target.get("name") == ENGINE_BINARY and "bin" in target.get("kind", [])
        for target in engine.get("targets", [])
        if isinstance(target, dict)
    ):
        raise ReachabilityError(f"{ENGINE_CRATE} with binary {ENGINE_BINARY} not in workspace members")

    # crate -> (door, via)
    doors: dict[str, tuple[str, str]] = {
        name: door for name in names if (door := _shipped_door(name, stub_text, nif_text))
    }
    engine_door = ("engine", ENGINE_BINARY)
    doors[ENGINE_CRATE] = engine_door
    doors.update((dep, engine_door) for dep in deps[ENGINE_CRATE] if dep not in doors)

    # Library: a still-unclassified dependency of an already-classified
    # crate, repeated until no new crate is reached.
    def reach_libraries() -> bool:
        before = len(doors)
        # update() stores each entry before pulling the next, so a crate
        # classified in this sweep is already a parent for later names.
        doors.update(
            (name, ("library", parent))
            for name in sorted(names)
            if name not in doors
            and (parent := next((p for p in dependents[name] if p in doors), None)) is not None
        )
        return len(doors) > before

    deque(iter(reach_libraries, False), maxlen=0)

    crates = [
        {"crate": name, "door": door, "via": via}
        for name in sorted(names)
        for door, via in (doors.get(name, ("none", "")),)
    ]
    excluded = [
        {"crate": name, "door": "excluded", "via": "Cargo.toml workspace.exclude"}
        for name in _exclude_names(root)
    ]
    return {
        "crates": crates,
        "excluded": excluded,
        "unwired": [entry["crate"] for entry in crates if entry["door"] == "none"],
    }


def _render(root: Path) -> str:
    return json.dumps(reachability(root), indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if docs/crate-reachability.json differs from a fresh run")
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root (default: this checkout)")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        rendered = _render(root)
    except ReachabilityError as exc:
        print(f"reachability: {exc}", file=sys.stderr)
        return 2
    output = root / OUTPUT
    if args.check:
        try:
            current = output.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"reachability: cannot read {OUTPUT} ({type(exc).__name__})", file=sys.stderr)
            return 1
        if current != rendered:
            print(f"reachability: {OUTPUT} is stale; rerun scripts/_reachability.py and commit it", file=sys.stderr)
            return 1
        print(f"reachability: {OUTPUT} up-to-date")
        return 0
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered, encoding="utf-8")
    except OSError as exc:
        print(f"reachability: cannot write {OUTPUT} ({exc.strerror})", file=sys.stderr)
        return 2
    doc = json.loads(rendered)
    print(f"reachability: wrote {OUTPUT} ({len(doc['crates'])} crates, unwired: {', '.join(doc['unwired']) or 'none'})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
