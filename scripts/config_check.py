#!/usr/bin/env python3
"""Boot-time configuration preflight: validates declared env keys and lists offending keys."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.dry_run:
        if args.json:
            print(json.dumps({"status": "ok", "dry_run": True, "agent": "A01", "script": "config_check",
                              "summary": "dry-run: config_check would validate declared env keys"}, sort_keys=True))
        else:
            print("dry-run: config_check would validate declared env keys")
        return 0
    from swarm.config_registry import validate_env  # noqa: PLC0415

    result = validate_env()
    if args.json:
        print(
            json.dumps(
                {
                    "ok": result.ok,
                    "values": result.values,
                    "problems": result.problems,
                    "offending_keys": result.offending_keys,
                },
                sort_keys=True,
            )
        )
    elif result.ok:
        print("config: ok")
    else:
        for problem in result.problems:
            print(f"config: {problem}", file=sys.stderr)
    return 0 if result.ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
