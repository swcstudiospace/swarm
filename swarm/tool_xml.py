"""XML catalog of registered swarm tools, generated from the registry."""
from __future__ import annotations
import json
from collections.abc import Iterable
from typing import Any
from xml.sax.saxutils import escape, quoteattr

__all__ = ["render_tool_xml"]

LT = chr(60)
GT = chr(62)


def _as_tool(item: object) -> dict[str, Any] | None:
    if isinstance(item, dict):
        return item
    if isinstance(item, (tuple, list)) and len(item) == 2 and isinstance(item[1], dict):
        return item[1]
    return None


def _json_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _el(tag: str, text: str) -> str:
    indent = "    "
    if not text:
        return indent + LT + tag + "/>"
    return indent + LT + tag + GT + escape(text) + LT + "/" + tag + GT


def _plain(value: object) -> str:
    if isinstance(value, str):
        return value
    return "" if value is None else str(value)


def render_tool_xml(tools: Iterable[object]) -> str:
    items = [tool for tool in (_as_tool(item) for item in tools) if tool is not None]
    items.sort(key=lambda tool: str(tool.get("name") or ""))
    declaration = LT + '?xml version="1.0" encoding="UTF-8"?' + GT
    lines = [declaration, LT + 'TOOL_CATALOG count="' + str(len(items)) + '"' + GT]
    for tool in items:
        tier = tool.get("side_effect_tier")
        tier_text = tier if isinstance(tier, str) else "READ"
        timeout = tool.get("timeout_s")
        timeout_text = "" if timeout is None or isinstance(timeout, bool) else _json_text(timeout)
        attrs = (
            "name=" + quoteattr(_plain(tool.get("name")))
            + " owner=" + quoteattr(_plain(tool.get("owner")))
            + " side_effect_tier=" + quoteattr(tier_text)
            + " timeout_s=" + quoteattr(timeout_text)
            + " idempotency=" + quoteattr(_plain(tool.get("idempotency")))
        )
        lines.append("  " + LT + "TOOL " + attrs + GT)
        lines.append(_el("PURPOSE", _plain(tool.get("purpose"))))
        lines.append(_el("INPUT_SCHEMA", _json_text(tool.get("input_schema"))))
        lines.append(_el("OUTPUT_SCHEMA", _json_text(tool.get("output_schema"))))
        lines.append(_el("ERRORS", _json_text(tool.get("errors"))))
        lines.append(_el("ENTRYPOINT", _plain(tool.get("entrypoint"))))
        lines.append(_el("HANDLER", _plain(tool.get("handler"))))
        lines.append("  " + LT + "/TOOL" + GT)
    lines.append(LT + "/TOOL_CATALOG" + GT)
    return "\n".join(lines)


def _main() -> int:
    from swarm.tool_registry import iter_entries, load_document

    tools = [tool for _container, tool in iter_entries(load_document()) if isinstance(tool, dict)]
    print(render_tool_xml(tools))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
