"""Scanner scope: where a root lives never decides what it scans, and a text file the scanner cannot read is never silent."""
import json
import subprocess
import sys
from pathlib import Path

from swarm.script_base import iter_files

ROOT = Path(__file__).resolve().parent.parent
SEC_GATE = ROOT / "scripts" / "sec_gate.py"
PREFIX_BYTES = 8192


def test_files_under_a_build_directory_are_still_scanned(tmp_path):
    root = tmp_path / "build" / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("print('hi')\n")
    assert [p.name for p in iter_files(root)] == ["app.py"]


def test_skip_directories_still_apply_inside_the_root(tmp_path):
    root = tmp_path / "repo"
    (root / "build").mkdir(parents=True)
    (root / "build" / "generated.py").write_text("x = 1\n")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("y = 2\n")
    assert sorted(p.name for p in iter_files(root)) == ["app.py"]


def _sec_gate(root: Path):
    proc = subprocess.run(
        [sys.executable, str(SEC_GATE), "--root", str(root), "--json"],
        capture_output=True, text=True, cwd=ROOT, timeout=120,
    )
    return proc, json.loads(proc.stdout)["findings"]


def test_text_that_turns_undecodable_after_the_prefix_is_a_major_finding(tmp_path):
    # The whole prefix is valid UTF-8, so the file is text; the bad byte sits after the prefix, where the read fails.
    root = tmp_path / "repo"
    root.mkdir()
    (root / "notes.txt").write_bytes(b"a" * PREFIX_BYTES + b"\xff tail")
    proc, findings = _sec_gate(root)
    flagged = [f for f in findings if "notes.txt" in f.get("location", "")]
    assert flagged and all(f["severity"] == "major" for f in flagged), findings
    assert proc.returncode == 1


def test_an_oversized_text_file_is_a_major_finding(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "big.txt").write_text("a" * 2_000_001)
    proc, findings = _sec_gate(root)
    flagged = [f for f in findings if "big.txt" in f.get("location", "")]
    assert flagged and all(f["severity"] == "major" for f in flagged), findings
    assert proc.returncode == 1


def test_a_real_binary_passes_with_no_finding(tmp_path):
    # A PNG header and invalid UTF-8 from the first byte: the prefix is not text, so the file is out of scope.
    root = tmp_path / "repo"
    root.mkdir()
    (root / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00\xff\x81" * 4000)
    proc, findings = _sec_gate(root)
    assert not [f for f in findings if "image.png" in f.get("location", "")], findings
    assert proc.returncode == 0
