"""The CI shard plugin (scripts/_ci_pytest_shard.py), run through a real pytest on a small tree."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(tree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    argv = [sys.executable, "-m", "pytest", "-p", "scripts._ci_pytest_shard", "-p", "no:cacheprovider", "-q", str(tree), *args]
    return subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, timeout=120)


def _collected(tree: Path, *args: str) -> list[str]:
    done = _run(tree, "--collect-only", "--rootdir", str(tree), *args)
    assert done.returncode in (0, 5), done.stdout + done.stderr
    return [line for line in done.stdout.splitlines() if "::" in line]


def test_the_shards_cover_every_test_once_and_keep_files_whole(tmp_path: Path) -> None:
    for number in range(12):
        (tmp_path / f"test_part_{number}.py").write_text("def test_a():\n    pass\n\ndef test_b():\n    pass\n", encoding="utf-8")
    everything = _collected(tmp_path)
    assert len(everything) == 24
    shards = [_collected(tmp_path, "--shard", f"{index}/3") for index in (1, 2, 3)]
    assert sorted(node for shard in shards for node in shard) == sorted(everything)
    files = [{node.partition("::")[0] for node in shard} for shard in shards]
    assert sum(len(names) for names in files) == 12


def test_a_malformed_shard_is_refused(tmp_path: Path) -> None:
    (tmp_path / "test_one.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    for spec in ("0/4", "5/4", "1", "a/b", "\u00b2/4"):
        done = _run(tmp_path, "--shard", spec)
        assert done.returncode == 4, f"{spec}: {done.stdout}{done.stderr}"
