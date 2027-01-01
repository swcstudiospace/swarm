#!/usr/bin/env python3
"""Write each agent's `<registry_tools>` XML block into its prompts/A??-*.md source (just before the closing `</agent>`).

The block is generated from the registry (`agents.json` permitted_callers) by `swarm.tool_xml.render_agent_tools_xml`.
Run after any registry tool change (a test fails when a prompt is stale), then `python3 scripts/build_agents.py`. `--check` exits 1 when a prompt is stale.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from swarm.tool_registry import iter_entries, load_document  # noqa: E402
from swarm.tool_xml import render_agent_tools_xml  # noqa: E402

_BLOCK = re.compile(r"<registry_tools .*?</tool_use_rule>\n*", re.S)
_CLOSE = "</agent>"


def updated(text: str, block: str) -> str:
    text = _BLOCK.sub("", text.rstrip() + "\n")
    head, sep, tail = text.rpartition(_CLOSE)
    if not sep:
        raise ValueError("prompt has no closing </agent>")
    return head.rstrip() + "\n\n" + block + "\n\n" + sep + tail


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="exit 1 when a prompt is stale; write nothing")
    args = parser.parse_args(argv)
    doc = load_document()

    def refresh(agent) -> bool:
        """True when the agent's prompt was stale; rewrites it unless --check."""
        tools = [t for _c, t in iter_entries(doc) if isinstance(t, dict) and agent["id"] in (t.get("permitted_callers") or [])]
        path = ROOT / agent["prompt"]
        old = path.read_text(encoding="utf-8")
        new = updated(old, render_agent_tools_xml(agent["id"], tools))
        if new == old:
            return False
        if not args.check:
            path.write_text(new, encoding="utf-8")
        return True

    agents = json.loads((ROOT / "agents.json").read_text(encoding="utf-8"))["agents"]
    stale = [agent["prompt"] for agent in agents if refresh(agent)]
    if stale:
        print(("stale: " if args.check else "wrote: ") + ", ".join(stale))
    return 1 if (stale and args.check) else 0


if __name__ == "__main__":
    sys.exit(main())
