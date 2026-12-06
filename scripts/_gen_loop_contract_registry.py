#!/usr/bin/env python3
"""Regenerate swarm/loop_contract_registry.json from the live FSM tables.

The registry's table sections and guard catalogue are generated from
code (swarm.loop_contract.extract_tables / GUARD_CATALOGUE); the
cross-FSM mapping section is authored data and is carried over from
the registry on disk. Run with --check to fail (exit 1) when the
document on disk has drifted from the code — CI runs the check via
tests/test_loop_contract.py.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from swarm import loop_contract  # noqa: E402


def _canon(doc: dict) -> str:
    return json.dumps(doc, indent=1, sort_keys=True) + "\n"


def main(argv: list[str]) -> int:
    check = "--check" in argv
    doc = loop_contract.build_registry()
    loop_contract.validate_registry(doc)
    rendered = _canon(doc)
    path = loop_contract.REGISTRY_PATH
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    if check:
        if current != rendered:
            print(f"DRIFT: {path} is not what the code generates; run scripts/_gen_loop_contract_registry.py", file=sys.stderr)
            return 1
        print(f"OK: {path} matches the live tables (digest {doc['digest'][:12]}…)")
        return 0
    if current == rendered:
        print(f"unchanged: {path} (digest {doc['digest'][:12]}…)")
        return 0
    path.write_text(rendered, encoding="utf-8")
    print(f"wrote {path} (digest {doc['digest'][:12]}…)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
