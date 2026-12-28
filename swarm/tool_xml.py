"""XML catalog of registered swarm tools, generated from the registry."""
from __future__ import annotations
import json
from collections.abc import Iterable
from functools import partial
from itertools import chain, pairwise
from typing import TYPE_CHECKING, Any
from xml.sax.saxutils import escape, quoteattr
from .continuum import kernel

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

__all__ = [
    "CATALOG_TOOL_ATTRS",
    "CATALOG_TOOL_CHILDREN",
    "ENVELOPE_CHILDREN",
    "PROMPT_TOOL_CHILDREN",
    "conformance_report",
    "render_agent_tools_xml",
    "render_conformance_report",
    "render_tool_xml",
    "validate_agent_tools_xml",
    "validate_catalog_xml",
    "validate_prompt_inventories",
    "validate_result_envelope",
]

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


def _tier_text(tool: dict[str, Any]) -> str:
    tier = tool.get("side_effect_tier")
    return tier if isinstance(tier, str) else "READ"


def _catalog_entry(tool: dict[str, Any]) -> tuple[str, ...]:
    """The lines of one tool's <TOOL> element in the catalog."""
    timeout = tool.get("timeout_s")
    timeout_text = "" if timeout is None or isinstance(timeout, bool) else _json_text(timeout)
    attrs = (
        "name=" + quoteattr(_plain(tool.get("name")))
        + " owner=" + quoteattr(_plain(tool.get("owner")))
        + " side_effect_tier=" + quoteattr(_tier_text(tool))
        + " timeout_s=" + quoteattr(timeout_text)
        + " idempotency=" + quoteattr(_plain(tool.get("idempotency")))
    )
    return (
        "  " + LT + "TOOL " + attrs + GT,
        _el("PURPOSE", _plain(tool.get("purpose"))),
        _el("INPUT_SCHEMA", _json_text(tool.get("input_schema"))),
        _el("OUTPUT_SCHEMA", _json_text(tool.get("output_schema"))),
        _el("ERRORS", _json_text(tool.get("errors"))),
        _el("ENTRYPOINT", _plain(tool.get("entrypoint"))),
        _el("HANDLER", _plain(tool.get("handler"))),
        "  " + LT + "/TOOL" + GT,
    )


def render_tool_xml(tools: Iterable[object]) -> str:
    items = [tool for tool in (_as_tool(item) for item in tools) if tool is not None]
    items.sort(key=lambda tool: str(tool.get("name") or ""))
    declaration = LT + '?xml version="1.0" encoding="UTF-8"?' + GT
    lines = [declaration, LT + 'TOOL_CATALOG count="' + str(len(items)) + '"' + GT]
    lines.extend(chain.from_iterable(map(_catalog_entry, items)))
    lines.append(LT + "/TOOL_CATALOG" + GT)
    return "\n".join(lines)


def _main() -> int:
    from swarm.tool_registry import iter_entries, load_document

    tools = [tool for _container, tool in iter_entries(load_document()) if isinstance(tool, dict)]
    print(render_tool_xml(tools))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())


def render_agent_tools_xml(agent_id: str, tools: Iterable[object]) -> str:
    """One agent's registry tools as a compact, deterministic XML block for its system prompt.

    `<registry_tools>` lists each tool as one self-closing `<tool name tier/>` element (the prompt files have
    a hard size budget, so purposes and schemas stay in the registry, reachable through the catalog tool);
    `<tool_use_rule>` states the call contract the runtime's tool-usage gate enforces. Attribute values are escaped.
    """
    items = [tool for tool in (_as_tool(item) for item in tools) if tool is not None]
    items.sort(key=lambda tool: str(tool.get("name") or ""))
    lines = [LT + "registry_tools agent=" + quoteattr(agent_id) + ' count="' + str(len(items)) + '"' + GT]

    lines.extend(
        "<tool name=" + quoteattr(_plain(tool.get("name"))) + " tier=" + quoteattr(_tier_text(tool)) + "/>"
        for tool in items
    )
    lines.append(LT + "/registry_tools" + GT)
    lines.append(
        LT + "tool_use_rule" + GT
        + "Use the registry tools above instead of re-deriving what they compute. Before reporting IN_REVIEW, one "
        "successful call to a listed tool must be recorded for this task, or the result is sent back for rework. "
        "Never fabricate a tool result."
        + LT + "/tool_use_rule" + GT
    )
    return "\n".join(lines)


def validate_agent_tools_xml(text: str, agent_id: str, expected: Iterable[str]) -> list[str]:
    """Problems in the `<registry_tools>` block of a generated agent prompt; [] when valid.

    Checks (fail closed): the block exists exactly once and parses as well-formed XML with no DTD or entity
    declarations; its `agent` matches; every tool has a non-empty `name` and `tier`; tool names are unique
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
    tools = root.findall("tool")
    names = [tool.get("name") or "" for tool in tools]
    problems.extend(
        problem
        for name, tool in zip(names, tools)
        for problem, found in (
            (f"{agent_id}: a tool has no name", not name),
            (f"{agent_id}: {name or '?'} has no tier", not tool.get("tier")),
        )
        if found
    )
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


# ---------------------------------------------------------------------------
# Shared XML tag scheme validator (docs/xml-tag-scheme.md).
#
# The scheme is the three layers that already exist, specified once:
#   1. prompt layer  — <TOOL_INVENTORY> in agent prompts (plus the
#      <registry_tools> block checked by validate_agent_tools_xml above);
#   2. catalog layer — the <TOOL_CATALOG> render from render_tool_xml;
#   3. result layer  — the <TOOL_ENVELOPE> from swarm.tool_envelope.
# The validator is mechanical and report-only: it names non-conformance per
# tool and blocks nothing. Enforcement is a separate, later step.
# ---------------------------------------------------------------------------

PROMPT_TOOL_CHILDREN: tuple[str, ...] = (
    "PURPOSE",
    "WHEN_TO_USE",
    "WHEN_NOT_TO_USE",
    "INPUTS",
    "OUTPUTS",
    "SIDE_EFFECT_TIER",
    "IDEMPOTENT",
    "TIMEOUT_S",
    "FAILURE_HANDLING",
    "EXAMPLE",
)
CATALOG_TOOL_CHILDREN: tuple[str, ...] = (
    "PURPOSE",
    "INPUT_SCHEMA",
    "OUTPUT_SCHEMA",
    "ERRORS",
    "ENTRYPOINT",
    "HANDLER",
)
CATALOG_TOOL_ATTRS: tuple[str, ...] = ("name", "owner", "side_effect_tier", "timeout_s", "idempotency")
ENVELOPE_CHILDREN: tuple[str, ...] = ("STATUS", "TOOL", "CORRELATION", "RESULT", "ERROR", "EVIDENCE")
ENVELOPE_REQUIRED: tuple[str, ...] = ("STATUS", "TOOL")

INVENTORY_KEY = "<TOOL_INVENTORY>"
CATALOG_KEY = "<TOOL_CATALOG>"


def _grammar_problems(tool_name: str, layer: str, elem: Any, grammar: tuple[str, ...]) -> list[str]:
    """Missing, unknown, duplicate and mis-nested (out-of-order) tags of one <TOOL>, each named."""
    problems: list[str] = []
    seen: list[str] = []

    def check_child(child: Any) -> None:
        tag = child.tag
        if tag not in grammar:
            problems.append(f"{layer}: tool {tool_name!r} has unknown tag <{tag}>")
            return
        if tag in seen:
            problems.append(f"{layer}: tool {tool_name!r} has duplicate tag <{tag}>")
            return
        if len(child):
            nested = ", ".join(sorted({c.tag for c in child}))
            problems.append(f"{layer}: tool {tool_name!r} has mis-nested element(s) {nested} inside <{tag}>")
        seen.append(tag)

    kernel.each(check_child, elem)
    problems.extend(f"{layer}: tool {tool_name!r} is missing tag <{tag}>" for tag in grammar if tag not in seen)
    positions = [grammar.index(tag) for tag in seen]
    misplaced = next(((before, after) for before, after in pairwise(positions) if after < before), None)
    if misplaced is not None:
        before, after = misplaced
        problems.append(
            f"{layer}: tool {tool_name!r} has mis-nested tag <{grammar[after]}> "
            f"(appears after <{grammar[before]}>; scheme order is fixed)"
        )
    return problems


def _extract_block(text: str, root_tag: str) -> str | None:
    open_marker = LT + root_tag
    start = text.find(open_marker)
    if start < 0:
        return None
    close_marker = LT + "/" + root_tag + GT
    end = text.find(close_marker, start)
    if end < 0:
        return text[start:]
    return text[start:end + len(close_marker)]


def _missing_close_tag(text: str, root_tag: str) -> bool:
    """True when the block opens but its closing tag never appears (truncated)."""
    if (LT + root_tag) not in text:
        return False
    return (LT + "/" + root_tag + GT) not in text


def validate_prompt_inventories(texts: Iterable[str]) -> dict[str, list[str]]:
    """Prompt-layer problems per tool name over the given prompt texts.

    Inventory-level problems (no block, malformed XML, a wrong `count`, an
    unregistered tool, CDATA outside <EXAMPLE>) are keyed by INVENTORY_KEY.
    A registry tool absent from every inventory is NOT reported here; the
    caller (conformance_report) names that absence per tool.
    """
    import re
    import xml.etree.ElementTree as ET

    problems: dict[str, list[str]] = {}

    def add(key: str, problem: str) -> None:
        problems.setdefault(key, []).append(problem)

    def check_elem(elem: Element[str]) -> None:
        raw_name = elem.get("name")
        if not raw_name:
            add(INVENTORY_KEY, "prompt layer: a TOOL element has no name attribute")
        key = raw_name or INVENTORY_KEY
        display = raw_name or "?"
        if not elem.get("owner"):
            add(key, f"prompt layer: tool {display!r} is missing the owner attribute")
        kernel.each(partial(add, key), _grammar_problems(display, "prompt layer", elem, PROMPT_TOOL_CHILDREN))

    def check_text(text: str) -> None:
        if LT + "!DOCTYPE" in text or LT + "!ENTITY" in text:
            add(INVENTORY_KEY, "prompt layer: DTD/ENTITY declarations are forbidden")
            return
        block = _extract_block(text, "TOOL_INVENTORY")
        if block is None:
            add(INVENTORY_KEY, "prompt layer: no TOOL_INVENTORY block found")
            return
        if _missing_close_tag(text, "TOOL_INVENTORY"):
            add(INVENTORY_KEY, "prompt layer: TOOL_INVENTORY block is truncated (missing closing tag </TOOL_INVENTORY>)")
            return
        example_spans = [m.span() for m in re.finditer(LT + "EXAMPLE" + GT + ".*?" + LT + "/EXAMPLE" + GT, block, re.S)]
        kernel.each(
            partial(add, INVENTORY_KEY),
            (
                "prompt layer: CDATA section outside <EXAMPLE> (payloads belong in CDATA inside EXAMPLE only)"
                for match in re.finditer(re.escape(LT + "![CDATA["), block)
                if not any(start <= match.start() < end for start, end in example_spans)
            ),
        )
        try:
            root = ET.fromstring(block.encode("utf-8"))
        except ET.ParseError as exc:
            add(INVENTORY_KEY, f"prompt layer: TOOL_INVENTORY is not well-formed XML ({exc})")
            return
        if root.tag != "TOOL_INVENTORY":
            add(INVENTORY_KEY, f"prompt layer: root element is <{root.tag}>, expected <TOOL_INVENTORY>")
            return
        tool_elems = [child for child in root if child.tag == "TOOL"]
        kernel.each(
            partial(add, INVENTORY_KEY),
            (f"prompt layer: unknown tag <{child.tag}> inside <TOOL_INVENTORY>" for child in root if child.tag != "TOOL"),
        )
        if root.get("count") != str(len(tool_elems)):
            add(INVENTORY_KEY, f"prompt layer: TOOL_INVENTORY count={root.get('count')!r} but {len(tool_elems)} TOOL elements")
        kernel.each(check_elem, tool_elems)

    kernel.each(check_text, texts)
    return problems


def validate_catalog_xml(xml_text: str) -> dict[str, list[str]]:
    """Catalog-layer problems per tool name for a render_tool_xml document."""
    import xml.etree.ElementTree as ET

    problems: dict[str, list[str]] = {}

    def add(key: str, problem: str) -> None:
        problems.setdefault(key, []).append(problem)

    if LT + "!DOCTYPE" in xml_text or LT + "!ENTITY" in xml_text:
        add(CATALOG_KEY, "catalog layer: DTD/ENTITY declarations are forbidden")
        return problems
    try:
        root = ET.fromstring(xml_text.encode("utf-8"))
    except ET.ParseError as exc:
        add(CATALOG_KEY, f"catalog layer: TOOL_CATALOG is not well-formed XML ({exc})")
        return problems
    if root.tag != "TOOL_CATALOG":
        add(CATALOG_KEY, f"catalog layer: root element is <{root.tag}>, expected <TOOL_CATALOG>")
        return problems
    tool_elems = [child for child in root if child.tag == "TOOL"]
    kernel.each(
        partial(add, CATALOG_KEY),
        (f"catalog layer: unknown tag <{child.tag}> inside <TOOL_CATALOG>" for child in root if child.tag != "TOOL"),
    )
    if root.get("count") != str(len(tool_elems)):
        add(CATALOG_KEY, f"catalog layer: TOOL_CATALOG count={root.get('count')!r} but {len(tool_elems)} TOOL elements")

    def check_elem(elem: Element[str]) -> None:
        raw_name = elem.get("name")
        if not raw_name:
            add(CATALOG_KEY, "catalog layer: a TOOL element has no name attribute")
        key = raw_name or CATALOG_KEY
        display = raw_name or "?"
        kernel.each(
            partial(add, key),
            (
                f"catalog layer: tool {display!r} is missing attribute {attr!r}"
                for attr in CATALOG_TOOL_ATTRS
                if attr not in elem.attrib
            ),
        )
        kernel.each(partial(add, key), _grammar_problems(display, "catalog layer", elem, CATALOG_TOOL_CHILDREN))
        purpose = elem.find("PURPOSE")
        if purpose is not None and not (purpose.text or "").strip():
            add(key, f"catalog layer: tool {display!r} has an empty <PURPOSE>")

    kernel.each(check_elem, tool_elems)
    return problems


def validate_result_envelope(xml_text: str) -> list[str]:
    """Result-layer problems for one envelope document ([] when it conforms).

    Structural problems (missing, unknown, duplicate, mis-nested tags) are
    named individually; the strict parser in swarm.tool_envelope is then run
    as the authority and its rejection, if any, is appended.
    """
    import xml.etree.ElementTree as ET

    from swarm.tool_envelope import EnvelopeError, parse_envelope

    problems: list[str] = []
    lowered = xml_text.lower()
    if any(marker in lowered for marker in (LT + "!doctype", LT + "!entity", LT + "![")):
        problems.append("result layer: forbidden markup (DOCTYPE, ENTITY or CDATA) in envelope")
    try:
        root = ET.fromstring(xml_text.encode("utf-8"))
    except ET.ParseError as exc:
        problems.append(f"result layer: envelope is not well-formed XML ({exc})")
        return problems
    if root.tag != "TOOL_ENVELOPE":
        problems.append(f"result layer: root element is <{root.tag}>, expected <TOOL_ENVELOPE>")
        return problems
    if root.get("version") != "1":
        problems.append(f"result layer: TOOL_ENVELOPE version={root.get('version')!r}, expected '1'")
    seen: list[str] = []

    def check_child(child: Element[str]) -> None:
        tag = child.tag
        if tag not in ENVELOPE_CHILDREN:
            problems.append(f"result layer: unknown tag <{tag}> in envelope")
            return
        if tag in seen:
            problems.append(f"result layer: duplicate tag <{tag}> in envelope")
            return
        seen.append(tag)

    kernel.each(check_child, root)
    problems.extend(f"result layer: envelope is missing tag <{tag}>" for tag in ENVELOPE_REQUIRED if tag not in seen)
    positions = [ENVELOPE_CHILDREN.index(tag) for tag in seen]
    misplaced = next(((before, after) for before, after in pairwise(positions) if after < before), None)
    if misplaced is not None:
        before, after = misplaced
        problems.append(
            f"result layer: mis-nested tag <{ENVELOPE_CHILDREN[after]}> "
            f"(appears after <{ENVELOPE_CHILDREN[before]}>; scheme order is STATUS, TOOL, CORRELATION, RESULT, ERROR, EVIDENCE)"
        )
    status_elem = next((c for c in root if c.tag == "STATUS"), None)
    status_text = (status_elem.text or "").strip() if status_elem is not None else ""
    has_error = "ERROR" in seen
    if status_text:
        if status_text == "succeeded" and has_error:
            problems.append("result layer: ERROR is forbidden when STATUS is succeeded")
        elif status_text != "succeeded" and not has_error:
            problems.append("result layer: ERROR is required when STATUS is not succeeded")
    try:
        parse_envelope(xml_text)
    except EnvelopeError as exc:
        problems.append(f"result layer: strict envelope parser rejected the document ({exc})")
    return problems


def _inventory_names(text: str) -> list[str]:
    """Tool names a prompt's TOOL_INVENTORY lists; [] when the block is absent, truncated or malformed."""
    import xml.etree.ElementTree as ET

    if _missing_close_tag(text, "TOOL_INVENTORY"):
        return []
    block = _extract_block(text, "TOOL_INVENTORY")
    if block is None:
        return []
    try:
        root = ET.fromstring(block.encode("utf-8"))
    except ET.ParseError:
        return []
    if root.tag != "TOOL_INVENTORY":
        return []
    return [name for elem in root if elem.tag == "TOOL" and (name := elem.get("name"))]


def conformance_report(tools: Iterable[object], prompt_texts: dict[str, str] | None = None) -> dict[str, Any]:
    """Per-tool conformance of the full inventory against the XML tag scheme.

    `tools` are registry entries (dicts, as from swarm.tool_registry.iter_entries);
    `prompt_texts` maps agent id -> that agent's prompt text (its TOOL_INVENTORY
    and registry_tools block are both checked). Report-only: the report names
    non-conformance, it never raises on it and nothing here blocks a call.
    """
    from swarm.tool_envelope import EnvelopeError, render_call_result

    items = [tool for tool in (_as_tool(item) for item in tools) if tool is not None]
    by_name: dict[str, dict[str, Any]] = {
        name: tool for tool in items if isinstance(name := tool.get("name"), str) and name
    }
    problems: dict[str, list[str]] = {name: [] for name in by_name}

    def add(name: str, problem: str) -> None:
        problems.setdefault(name, []).append(problem)

    layer_bad: dict[str, set[str]] = {"prompt": set(), "catalog": set(), "result": set()}

    def blame(layer: str, problem: str, name: str) -> None:
        add(name, problem)
        layer_bad[layer].add(name)

    def attribute(layer: str, layer_key: str, found_by_key: dict[str, list[str]]) -> None:
        """File each problem under its key; a layer-wide problem also counts against every tool."""

        def record(key: str, problem: str) -> None:
            add(key, problem)
            if key == layer_key:
                kernel.each(partial(blame, layer, problem), by_name)
            elif key in by_name:
                layer_bad[layer].add(key)

        kernel.each_star(record, ((key, problem) for key, found in found_by_key.items() for problem in found))

    # Catalog layer: one render of the whole inventory, checked per tool.
    attribute("catalog", CATALOG_KEY, validate_catalog_xml(render_tool_xml(items)))

    # Prompt layer: TOOL_INVENTORY grammar per tool, plus each agent's
    # registry_tools block via the prompt-layer validator from #153.
    prompt_texts = prompt_texts or {}
    inventory_problems = validate_prompt_inventories(prompt_texts.values())
    in_inventory = set(chain.from_iterable(map(_inventory_names, prompt_texts.values())))
    attribute("prompt", INVENTORY_KEY, inventory_problems)
    block_problems: dict[str, list[str]] = {}

    def check_block(prompt_key: str, text: str) -> None:
        if LT + "registry_tools " not in text:
            return
        _stem = prompt_key[: -len(".md")] if prompt_key.endswith(".md") else prompt_key
        agent_id = _stem.split("-", 1)[0] if "-" in _stem else _stem
        expected = sorted(
            name for name, tool in by_name.items() if agent_id in (tool.get("permitted_callers") or [])
        )
        found = validate_agent_tools_xml(text, agent_id, expected)
        if not found:
            return
        block_problems[prompt_key] = found

        def report_block(problem: str) -> None:
            wrapped = f"prompt layer: registry_tools block: {problem}"
            add(INVENTORY_KEY, wrapped)
            kernel.each(partial(blame, "prompt", wrapped), expected)

        kernel.each(report_block, found)

    kernel.each_star(check_block, sorted(prompt_texts.items()))
    kernel.each(
        partial(blame, "prompt", "prompt layer: no <TOOL> entry in any agent prompt TOOL_INVENTORY"),
        (name for name in by_name if name not in in_inventory),
    )

    # Result layer: a success envelope and (when the tool declares it) an
    # INVALID_INPUT failure envelope, rendered and checked per tool.
    def envelope_problems(name: str, caller: str, probe: dict[str, object]) -> list[str]:
        try:
            rendered = render_call_result(name, caller, probe)
        except (EnvelopeError, ValueError) as exc:
            return [f"result layer: envelope render failed for state {probe['state']} ({exc})"]
        return validate_result_envelope(rendered)

    def probe_tool(name: str, tool: dict[str, Any]) -> None:
        owner = tool.get("owner")
        caller = owner if isinstance(owner, str) and owner else "shared"
        probes: list[dict[str, object]] = [{"state": "SUCCESS"}]
        if "INVALID_INPUT" in (tool.get("errors") or []):
            probes.append({"state": "INVALID_INPUT", "message": "xml scheme validator probe"})
        found = [problem for probe in probes for problem in envelope_problems(name, caller, probe)]
        if found:
            problems[name].extend(found)
            layer_bad["result"].add(name)

    kernel.each_star(probe_tool, sorted(by_name.items()))

    conforming = sorted(name for name in by_name if not problems[name])
    nonconforming = {name: problems[name] for name in sorted(by_name) if problems[name]}
    total = len(by_name)
    return {
        "scheme": "xml-tag-scheme/1 (docs/xml-tag-scheme.md)",
        "tool_count": total,
        "conforming_count": len(conforming),
        "nonconforming_count": total - len(conforming),
        "layers": {
            layer: {"conforming": total - len(bad), "nonconforming": len(bad)}
            for layer, bad in sorted(layer_bad.items())
        },
        "prompt_block_problems": block_problems,
        "inventory_problems": [
            problem
            for key in sorted(problems)
            if key not in by_name
            for problem in problems[key]
        ],
        "conforming": conforming,
        "nonconforming": nonconforming,
    }


def render_conformance_report(report: dict[str, Any]) -> str:
    """The conformance report as plain text: headline counts, then every problem named per tool."""
    lines = [
        f"XML tag scheme conformance report ({report['scheme']})",
        f"tools checked: {report['tool_count']}",
        f"conforming: {report['conforming_count']}",
        f"nonconforming: {report['nonconforming_count']}",
    ]
    lines.extend(
        f"  {layer} layer: {counts['conforming']} conforming, {counts['nonconforming']} nonconforming"
        for layer, counts in report["layers"].items()
    )
    if report.get("inventory_problems"):
        lines.append("")
        lines.append("inventory-level problems:")
        lines.extend(f"  - {problem}" for problem in report["inventory_problems"])
    if report["nonconforming"]:
        lines.append("")
        lines.append("nonconforming tools:")
        lines.extend(
            line
            for name, found in report["nonconforming"].items()
            for line in (f"  {name}:", *(f"    - {problem}" for problem in found))
        )
    lines.append("")
    lines.append("report-only: this validator blocks nothing; enforcement is a separate step.")
    return "\n".join(lines)
