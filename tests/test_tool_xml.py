"""XML tool catalog (swarm.tool_xml): well-formed, complete, sorted, deterministic."""
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from swarm.tool_registry import iter_entries, load_document
from swarm.tool_xml import render_tool_xml

ROOT = Path(__file__).resolve().parent.parent


def _tools():
    return [tool for _container, tool in iter_entries(load_document()) if isinstance(tool, dict)]


def _parse(text):
    # Bytes input: ElementTree refuses str input carrying an encoding declaration.
    return ET.fromstring(text.encode("utf-8"))


def test_catalog_parses_and_count_matches_registry():
    tools = _tools()
    rendered = render_tool_xml(tools)
    assert rendered.startswith("\x3c?xml version=\"1.0\" encoding=\"UTF-8\"?>")
    root = _parse(rendered)
    assert root.tag == "TOOL_CATALOG"
    tool_elements = root.findall("TOOL")
    assert root.get("count") == str(len(tools))
    assert len(tool_elements) == len(tools)


def test_every_tool_has_a_purpose():
    root = _parse(render_tool_xml(_tools()))
    for tool_element in root.findall("TOOL"):
        purpose = tool_element.find("PURPOSE")
        assert purpose is not None
        assert purpose.text and purpose.text.strip()


def test_names_are_unique_and_sorted():
    root = _parse(render_tool_xml(_tools()))
    names = [tool_element.get("name") for tool_element in root.findall("TOOL")]
    assert len(names) == len(set(names))
    assert names == sorted(names)


def test_xml_subcommand_prints_parseable_catalog():
    env = dict(os.environ)
    env["SWARM_PURE_PYTHON"] = "1"
    proc = subprocess.run(
        [sys.executable, "-m", "swarm.tool_registry", "xml"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    root = _parse(proc.stdout)
    assert root.tag == "TOOL_CATALOG"
    assert int(root.get("count")) == len(_tools())
