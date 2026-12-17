"""Reachability audit: reachable modules vs flagged orphans, deterministic JSON."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_module():
    spec = importlib.util.spec_from_file_location("reachability_audit_under_test", ROOT / "scripts" / "reachability_audit.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_audit_traces_transitive_imports_and_flags_orphans(tmp_path: Path) -> None:
    (tmp_path / "swarm").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "swarm" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "swarm" / "entry_a.py").write_text(
        "from swarm import helper_b\n\ndef run():\n    return helper_b.VALUE\n", encoding="utf-8"
    )
    (tmp_path / "swarm" / "helper_b.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "swarm" / "orphan_c.py").write_text("import swarm.entry_a\n", encoding="utf-8")
    (tmp_path / "swarm" / "unused_d.py").write_text("X = 2\n", encoding="utf-8")
    (tmp_path / "scripts" / "run.py").write_text(
        "from swarm.entry_a import run\n\nprint(run())\n", encoding="utf-8"
    )
    module = _load_module()
    report = module.audit_reachability(tmp_path)
    assert report["schema"] == "swarm.reachability-audit.v1"
    assert report["entrypoints"] == ["scripts/run.py"]
    assert report["reachable"] == ["swarm.entry_a", "swarm.helper_b"]
    assert report["orphans"] == [
        {"module": "swarm.orphan_c", "path": "swarm/orphan_c.py"},
        {"module": "swarm.unused_d", "path": "swarm/unused_d.py"},
    ]
    assert report["orphan_count"] == 2
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    assert text == json.dumps(module.audit_reachability(tmp_path), indent=2, sort_keys=True) + "\n"
    assert module.main(["--root", str(tmp_path)]) == 0


def test_registry_handlers_count_as_entrypoints(tmp_path: Path) -> None:
    (tmp_path / "swarm" / "tools").mkdir(parents=True)
    (tmp_path / "registry").mkdir()
    (tmp_path / "swarm" / "helper.py").write_text("Y = 1\n", encoding="utf-8")
    (tmp_path / "swarm" / "tools" / "handler_a.py").write_text(
        "import swarm.helper\n", encoding="utf-8"
    )
    (tmp_path / "swarm" / "orphan.py").write_text("Z = 3\n", encoding="utf-8")
    (tmp_path / "registry" / "a.tools.json").write_text(
        json.dumps({"tools": [{"name": "tool_a", "handler": "swarm.tools.handler_a:call"}]}),
        encoding="utf-8",
    )
    module = _load_module()
    report = module.audit_reachability(tmp_path)
    assert "registry:swarm.tools.handler_a" in report["entrypoints"]
    assert report["reachable"] == ["swarm.helper", "swarm.tools.handler_a"]
    assert [item["module"] for item in report["orphans"]] == ["swarm.orphan"]
