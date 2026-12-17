"""XML tag scheme validator (swarm.tool_xml): the three layers checked mechanically, report-only.

Negative cases pin that missing, mis-nested and unknown tags are each caught
and named per tool, in every layer the validator checks.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

from swarm.tool_envelope import render_envelope
from swarm.tool_registry import iter_entries, load_document
from swarm.tool_xml import (
    conformance_report,
    render_conformance_report,
    render_tool_xml,
    validate_catalog_xml,
    validate_prompt_inventories,
    validate_result_envelope,
)

ROOT = Path(__file__).resolve().parent.parent

CHILDREN = [
    "PURPOSE", "WHEN_TO_USE", "WHEN_NOT_TO_USE", "INPUTS", "OUTPUTS",
    "SIDE_EFFECT_TIER", "IDEMPOTENT", "TIMEOUT_S", "FAILURE_HANDLING", "EXAMPLE",
]


def _tool(**over):
    tool = {
        "name": "be_route_norm",
        "owner": "A05",
        "purpose": "Normalize an HTTP path template.",
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "errors": ["INVALID_INPUT"],
        "timeout_s": 5,
        "idempotency": "idempotent",
        "permitted_callers": ["A05"],
        "entrypoint": "swarm/tools/x.py",
        "handler": "swarm.tools.x:call",
        "side_effect_tier": "READ",
    }
    tool.update(over)
    return tool


def _inventory(children=None, name="be_route_norm", extra=""):
    kids = children if children is not None else CHILDREN
    body = "".join(f"<{tag}>x</{tag}>" for tag in kids)
    if "EXAMPLE" in kids:
        body = body.replace("<EXAMPLE>x</EXAMPLE>", "<EXAMPLE><![CDATA[{}]]></EXAMPLE>")
    return (
        f'<TOOL_INVENTORY count="1">\n<TOOL name="{name}" owner="A05">\n{body}\n</TOOL>\n{extra}</TOOL_INVENTORY>'
    )


def _prompt_text(children=None, **kw):
    inventory = _inventory(children, **kw)
    block = (
        '<registry_tools agent="A05" count="1">\n<tool name="be_route_norm" tier="READ"/>\n</registry_tools>\n'
        "<tool_use_rule>use them</tool_use_rule>"
    )
    return f"# prompt\n\n{inventory}\n\n{block}\n"


# --- prompt layer -----------------------------------------------------------


def test_prompt_layer_conforming_inventory_has_no_problems():
    assert validate_prompt_inventories([_prompt_text()]) == {}


def test_prompt_layer_missing_tag_is_named():
    kids = [c for c in CHILDREN if c != "WHEN_NOT_TO_USE"]
    problems = validate_prompt_inventories([_inventory(kids)])
    assert any("missing tag <WHEN_NOT_TO_USE>" in p and "be_route_norm" in p for p in problems["be_route_norm"])


def test_prompt_layer_unknown_tag_is_named():
    problems = validate_prompt_inventories([_inventory(CHILDREN + ["BOGUS"])])
    assert any("unknown tag <BOGUS>" in p for p in problems["be_route_norm"])


def test_prompt_layer_misnested_tag_is_named():
    kids = list(CHILDREN)
    kids[0], kids[1] = kids[1], kids[0]
    problems = validate_prompt_inventories([_inventory(kids)])
    assert any("mis-nested tag <PURPOSE>" in p for p in problems["be_route_norm"])


def test_prompt_layer_nested_element_is_named():
    text = _inventory().replace("<INPUTS>x</INPUTS>", "<INPUTS><FIELD>x</FIELD></INPUTS>")
    problems = validate_prompt_inventories([text])
    assert any("mis-nested element" in p and "FIELD" in p for p in problems["be_route_norm"])


def test_prompt_layer_cdata_outside_example_is_named():
    text = _inventory().replace("<PURPOSE>x</PURPOSE>", "<PURPOSE><![CDATA[x]]></PURPOSE>")
    problems = validate_prompt_inventories([text])
    assert any("CDATA section outside <EXAMPLE>" in p for p in problems["<TOOL_INVENTORY>"])


def test_prompt_layer_count_mismatch_is_named():
    text = _inventory().replace('count="1"', 'count="2"')
    problems = validate_prompt_inventories([text])
    assert any("count=" in p for p in problems["<TOOL_INVENTORY>"])


def test_prompt_layer_missing_block_is_named():
    problems = validate_prompt_inventories(["no inventory here"])
    assert any("no TOOL_INVENTORY block" in p for p in problems["<TOOL_INVENTORY>"])


# --- catalog layer ----------------------------------------------------------


def test_catalog_layer_conforming_render_has_no_problems():
    assert validate_catalog_xml(render_tool_xml([_tool()])) == {}


def test_catalog_layer_missing_tag_is_named():
    text = render_tool_xml([_tool()]).replace("    <HANDLER>swarm.tools.x:call</HANDLER>\n", "")
    problems = validate_catalog_xml(text)
    assert any("missing tag <HANDLER>" in p for p in problems["be_route_norm"])


def test_catalog_layer_unknown_tag_is_named():
    text = render_tool_xml([_tool()]).replace("</TOOL>", "    <BOGUS/>\n  </TOOL>")
    problems = validate_catalog_xml(text)
    assert any("unknown tag <BOGUS>" in p for p in problems["be_route_norm"])


def test_catalog_layer_misnested_tag_is_named():
    text = render_tool_xml([_tool()])
    text = text.replace("    <ENTRYPOINT>swarm/tools/x.py</ENTRYPOINT>\n    <HANDLER>swarm.tools.x:call</HANDLER>",
                        "    <HANDLER>swarm.tools.x:call</HANDLER>\n    <ENTRYPOINT>swarm/tools/x.py</ENTRYPOINT>")
    problems = validate_catalog_xml(text)
    assert any("mis-nested tag <ENTRYPOINT>" in p for p in problems["be_route_norm"])


def test_catalog_layer_empty_purpose_is_named():
    problems = validate_catalog_xml(render_tool_xml([_tool(purpose="")]))
    assert any("empty <PURPOSE>" in p for p in problems["be_route_norm"])


# --- result layer -----------------------------------------------------------


def _envelope(**kw):
    base = {"tool_name": "be_route_norm", "owner": "A05", "status": "succeeded", "result": "{}"}
    base.update(kw)
    return render_envelope(**base)


def test_result_layer_conforming_envelope_has_no_problems():
    assert validate_result_envelope(_envelope()) == []


def test_result_layer_missing_tag_is_named():
    text = _envelope().replace("  <STATUS>succeeded</STATUS>\n", "")
    problems = validate_result_envelope(text)
    assert any("missing tag <STATUS>" in p for p in problems)


def test_result_layer_unknown_tag_is_named():
    text = _envelope().replace("</TOOL_ENVELOPE>", "  <BOGUS/>\n</TOOL_ENVELOPE>")
    problems = validate_result_envelope(text)
    assert any("unknown tag <BOGUS>" in p for p in problems)


def test_result_layer_misnested_tag_is_named():
    text = _envelope().replace(
        "  <STATUS>succeeded</STATUS>\n  <TOOL name=\"be_route_norm\" owner=\"A05\"/>",
        "  <TOOL name=\"be_route_norm\" owner=\"A05\"/>\n  <STATUS>succeeded</STATUS>",
    )
    problems = validate_result_envelope(text)
    assert any("mis-nested tag <STATUS>" in p for p in problems)


def test_result_layer_cdata_is_named():
    text = _envelope().replace("<RESULT>{}</RESULT>", "<RESULT><![CDATA[{}]]></RESULT>")
    problems = validate_result_envelope(text)
    assert any("forbidden markup" in p for p in problems)


# --- whole-inventory report ---------------------------------------------------


def test_report_names_tool_absent_from_prompt_layer():
    report = conformance_report([_tool()], {})
    assert report["tool_count"] == 1
    assert report["conforming_count"] == 0
    assert any("no <TOOL> entry" in p for p in report["nonconforming"]["be_route_norm"])


def test_report_conforming_tool_is_listed():
    report = conformance_report([_tool()], {"A05": _prompt_text()})
    assert report["conforming"] == ["be_route_norm"]
    assert report["nonconforming"] == {}
    assert report["layers"] == {
        "catalog": {"conforming": 1, "nonconforming": 0},
        "prompt": {"conforming": 1, "nonconforming": 0},
        "result": {"conforming": 1, "nonconforming": 0},
    }
    assert "conforming: 1" in render_conformance_report(report)


def test_report_is_report_only_for_bad_input():
    report = conformance_report([_tool(name="be_broken", purpose="")], {"A05": "not xml at all"})
    assert report["nonconforming_count"] == 1  # named in the report, never raised


def test_live_inventory_report_covers_every_tool():
    tools = [tool for _c, tool in iter_entries(load_document()) if isinstance(tool, dict)]
    prompt_texts = {
        path.stem.split("-", 1)[0]: path.read_text(encoding="utf-8")
        for path in sorted((ROOT / "prompts").glob("*.md"))
    }
    report = conformance_report(tools, prompt_texts)
    assert report["tool_count"] == len(tools)
    assert report["conforming_count"] + report["nonconforming_count"] == len(tools)
    assert report["layers"]["catalog"]["nonconforming"] == 0
    assert report["layers"]["result"]["nonconforming"] == 0


def test_catalog_nested_element_is_named():
    text = render_tool_xml([_tool()]).replace("<PURPOSE>Normalize an HTTP path template.</PURPOSE>", "<PURPOSE><FIELD>x</FIELD></PURPOSE>")
    problems = validate_catalog_xml(text)
    assert any("mis-nested element" in p and "FIELD" in p for p in problems["be_route_norm"])


def test_catalog_inventory_level_problem_surfaced_in_report():
    conformance_report([_tool()], {"A05": _prompt_text()})
    # Simulate a catalog document-level failure by checking the raw validator path:
    problems = validate_catalog_xml('<TOOL_CATALOG count="9"><TOOL name="be_route_norm" owner="A05" side_effect_tier="READ" timeout_s="5" idempotency="idempotent"><PURPOSE>x</PURPOSE><INPUT_SCHEMA>{}</INPUT_SCHEMA><OUTPUT_SCHEMA>{}</OUTPUT_SCHEMA><ERRORS>[]</ERRORS><ENTRYPOINT>a</ENTRYPOINT><HANDLER>b</HANDLER></TOOL></TOOL_CATALOG>')
    assert problems["<TOOL_CATALOG>"]


def test_prompt_inventory_presence_parses_xml_not_regex():
    text = _prompt_text().replace('<TOOL name="be_route_norm" owner="A05">', '<TOOL owner="A05" name=\'be_route_norm\'>')
    report = conformance_report([_tool()], {"A05": text})
    assert not any("no <TOOL> entry" in p for p in report["nonconforming"].get("be_route_norm", []))


def test_unnamed_tool_problems_surfaced_under_inventory_key():
    kids = [c for c in CHILDREN if c != "OUTPUTS"]
    body = "".join(f"<{tag}>x</{tag}>" for tag in kids)
    text = f'<TOOL_INVENTORY count="1">\n<TOOL owner="A05">\n{body}\n</TOOL>\n</TOOL_INVENTORY>'
    problems = validate_prompt_inventories([text])
    assert any("no name attribute" in p for p in problems["<TOOL_INVENTORY>"])
    assert any("missing tag <OUTPUTS>" in p for p in problems["<TOOL_INVENTORY>"])


def test_duplicate_agent_prefix_files_both_validated():
    good = _prompt_text()
    bad = _inventory([c for c in CHILDREN if c != "OUTPUTS"])  # missing OUTPUTS
    report = conformance_report([_tool()], {"A05-src": good, "A05-gen": bad})
    assert any("missing tag <OUTPUTS>" in p for p in report["inventory_problems"] + report["nonconforming"].get("be_route_norm", []))


def test_prompt_layer_truncated_block_names_missing_closing_tag():
    text = _inventory().rsplit("</TOOL_INVENTORY>", 1)[0]
    assert "TOOL_INVENTORY" in text and "</TOOL_INVENTORY>" not in text
    problems = validate_prompt_inventories([text])
    assert any("missing closing tag" in p for p in problems["<TOOL_INVENTORY>"])


def test_result_layer_failed_without_error_is_named():
    text = _envelope().replace("<STATUS>succeeded</STATUS>", "<STATUS>failed</STATUS>")
    # remove ERROR if present, keep STATUS not succeeded
    problems = validate_result_envelope(text)
    assert any("ERROR is required" in p for p in problems)


def test_result_layer_succeeded_with_error_is_named():
    text = _envelope().replace("</TOOL_ENVELOPE>", "  <ERROR code=\"x\" category=\"retryable\" retryable=\"true\" side_effects=\"none\">oops</ERROR>\n</TOOL_ENVELOPE>")
    problems = validate_result_envelope(text)
    assert any("ERROR is forbidden" in p for p in problems)


def test_duplicate_prefix_filename_keys_both_validated():
    good = _prompt_text()
    bad = _inventory([c for c in CHILDREN if c != "OUTPUTS"])
    report = conformance_report([_tool()], {"A05-src.md": good, "A05-gen.md": bad})
    assert any("missing tag <OUTPUTS>" in p for p in report["inventory_problems"] + report["nonconforming"].get("be_route_norm", []))
    # single-stem keys "A05.md" still derive agent A05
    report2 = conformance_report([_tool()], {"A05.md": _prompt_text()})
    assert report2["conforming"] == ["be_route_norm"]


def test_report_unknown_inventory_tool_problem_surfaced():
    bad = _inventory([c for c in CHILDREN if c != "OUTPUTS"], name="zz_unknown")
    report = conformance_report([_tool()], {"A05": bad})
    assert any("zz_unknown" in p and "missing tag <OUTPUTS>" in p for p in report["inventory_problems"])


def test_report_inventory_count_mismatch_marks_prompt_layer():
    text = _inventory().replace('count="1"', 'count="2"')
    report = conformance_report([_tool()], {"A05": text})
    assert report["layers"]["prompt"]["nonconforming"] == 1
    assert "be_route_norm" in report["nonconforming"]
    assert any("count=" in p for p in report["nonconforming"]["be_route_norm"])


def test_report_malformed_catalog_marks_catalog_layer(monkeypatch):
    import swarm.tool_xml as tool_xml

    monkeypatch.setattr(tool_xml, "render_tool_xml", lambda items: "<TOOL_CATALOG count=1><TOOL>")
    report = conformance_report([_tool()], {"A05": _prompt_text()})
    assert report["layers"]["catalog"]["nonconforming"] == 1
    assert "be_route_norm" in report["nonconforming"]
    assert any("catalog layer" in p for p in report["inventory_problems"])


def test_report_malformed_prompt_names_each_tool_absent():
    report = conformance_report([_tool()], {"A05": "not xml at all"})
    assert any("no <TOOL> entry" in p for p in report["nonconforming"]["be_route_norm"])
    assert report["layers"]["prompt"]["nonconforming"] == 1


def test_validate_scheme_cli_is_report_only():
    env = dict(os.environ)
    env["SWARM_PURE_PYTHON"] = "1"
    proc = subprocess.run(
        [sys.executable, "-m", "swarm.tool_registry", "validate-scheme", "--format", "json"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr  # non-conformance is reported, never a failure exit
    report = json.loads(proc.stdout)
    tools = [tool for _c, tool in iter_entries(load_document()) if isinstance(tool, dict)]
    assert report["tool_count"] == len(tools)
