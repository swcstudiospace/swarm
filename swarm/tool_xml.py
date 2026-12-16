"""XML catalog of registered swarm tools, generated from the registry."""
from __future__ import annotations
import json
from collections.abc import Iterable
from typing import Any
from xml.sax.saxutils import escape, quoteattr

__all__ = ["render_agent_tools_xml", "render_tool_xml", "validate_agent_tools_xml"]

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


def _required_inputs(tool: dict[str, Any]) -> list[str]:
    schema = tool.get("input_schema")
    if not isinstance(schema, dict):
        return []
    raw_props = schema.get("properties")
    props: dict[str, Any] = raw_props if isinstance(raw_props, dict) else {}
    raw_required = schema.get("required")
    required: list[Any] = raw_required if isinstance(raw_required, list) else []
    out: list[str] = []
    for name in required:
        spec = props.get(name)
        kind = spec.get("type") if isinstance(spec, dict) else None
        out.append(f"{name}:{kind}" if isinstance(kind, str) else str(name))
    return out


def render_agent_tools_xml(agent_id: str, tools: Iterable[object]) -> str:
    """One agent's registry tools as a compact, deterministic XML block for its system prompt.

    `<registry_tools>` lists each tool with tier, timeout and its required inputs; `<tool_use_rule>` states the call
    contract (the runtime's tool-usage gate enforces it). Every text and attribute value is escaped.
    """
    items = [tool for tool in (_as_tool(item) for item in tools) if tool is not None]
    items.sort(key=lambda tool: str(tool.get("name") or ""))
    lines = [LT + "registry_tools agent=" + quoteattr(agent_id) + ' count="' + str(len(items)) + '"' + GT]
    for tool in items:
        tier = tool.get("side_effect_tier")
        timeout = tool.get("timeout_s")
        attrs = (
            "name=" + quoteattr(_plain(tool.get("name")))
            + " tier=" + quoteattr(tier if isinstance(tier, str) else "READ")
            + " timeout_s=" + quoteattr("" if timeout is None or isinstance(timeout, bool) else _json_text(timeout))
        )
        lines.append("  " + LT + "tool " + attrs + GT)
        lines.append(_el("purpose", _plain(tool.get("purpose"))))
        for item in _required_inputs(tool):
            lines.append(_el("required_input", item))
        lines.append("  " + LT + "/tool" + GT)
    lines.append(LT + "/registry_tools" + GT)
    lines.append(
        LT + "tool_use_rule" + GT
        + "Call your registry tools with swarm_tool_call (discover with swarm_catalog) instead of re-deriving what they "
        "compute. Before reporting IN_REVIEW, at least one successful call to a tool listed above must be recorded for "
        "this task; a result without one is sent back for rework. Never fabricate a tool result."
        + LT + "/tool_use_rule" + GT
    )
    return "\n".join(lines)


def validate_agent_tools_xml(text: str, agent_id: str, expected: Iterable[str]) -> list[str]:
    """Problems in the `<registry_tools>` block of a generated agent prompt; [] when valid.

    Checks (fail closed): the block exists exactly once and parses as well-formed XML with no DTD or entity
    declarations; its `agent` matches; every tool has a non-empty `name`, `tier` and `purpose`; tool names are unique
    and equal `expected`; `count` matches; and the `<tool_use_rule>` element follows the block.
    """
    import xml.etree.ElementTree as ET

    open_tag, close_tag = LT + "registry_tools ", LT + "/registry_tools" + GT
    if text.count(open_tag) != 1 or text.count(close_tag) != 1:
        return [f"{agent_id}: expected exactly one registry_tools block"]
    if LT + "!DOCTYPE" in text or LT + "!ENTITY" in text:
        return [f"{agent_id}: DTD/ENTITY declarations are forbidden"]
    start = text.index(open_tag)
    end = text.index(close_tag) + len(close_tag)
    try:
        root = ET.fromstring(text[start:end])
    except ET.ParseError as exc:
        return [f"{agent_id}: registry_tools is not well-formed XML ({exc})"]
    problems: list[str] = []
    if root.get("agent") != agent_id:
        problems.append(f"{agent_id}: registry_tools agent={root.get('agent')!r}")
    names: list[str] = []
    for tool in root.findall("tool"):
        name = tool.get("name") or ""
        names.append(name)
        if not name:
            problems.append(f"{agent_id}: a tool has no name")
        if not tool.get("tier"):
            problems.append(f"{agent_id}: {name or '?'} has no tier")
        purpose = tool.find("purpose")
        if purpose is None or not (purpose.text or "").strip():
            problems.append(f"{agent_id}: {name or '?'} has no purpose")
    if len(names) != len(set(names)):
        problems.append(f"{agent_id}: duplicate tool names")
    wanted = sorted(expected)
    if sorted(names) != wanted:
        problems.append(f"{agent_id}: tool set differs from the registry (block {len(names)}, registry {len(wanted)})")
    if root.get("count") != str(len(names)):
        problems.append(f"{agent_id}: count={root.get('count')!r} but {len(names)} tools")
    if LT + "tool_use_rule" + GT not in text[end:]:
        problems.append(f"{agent_id}: tool_use_rule missing after registry_tools")
    return problems
