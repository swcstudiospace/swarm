#!/usr/bin/env python3
"""F-1: bridge local-episode check. Prints {"ok": bool}; fail closed.
Usage: continuum_local_check.py <node_id> <event_type> [ref]
Canonical store is pinned by continuum_adapter._trusted_land_db()
(SWARM_CONTINUUM_TRUSTED_STORE, else swarm_dir ignoring SWARM_DIR)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from swarm.continuum_adapter import local_episode_ok  # noqa: E402

def main() -> int:
    node = sys.argv[1] if len(sys.argv) > 1 else ""
    ev = sys.argv[2] if len(sys.argv) > 2 else ""
    ref = sys.argv[3] if len(sys.argv) > 3 else ""
    try:
        ok = bool(node and ev and local_episode_ok(node, ev, ref))
    except Exception:
        ok = False
    print(json.dumps({"ok": ok}))
    return 0 if ok else 3

if __name__ == "__main__":
    sys.exit(main())
