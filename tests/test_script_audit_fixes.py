"""code_checks --changed-only sees every change, and autonomous_run picks a pipeline by words."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
                   cwd=repo, check=True, capture_output=True)


@pytest.fixture()
def repo(tmp_path):
    r = tmp_path / "repo"
    (r / "svc").mkdir(parents=True)
    (r / "svc" / "app.py").write_text("X = 1\n")
    (r / "svc" / "extra.py").write_text("Y = 1\n")
    (r / "svc" / "test_app.py").write_text("def test_ok():\n    assert True\n")
    _git(r, "init", "-q")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "seed")
    return r


def _checks(tmp_path, root: Path, *args: str):
    env = {**os.environ, "SWARM_DIR": str(tmp_path / ".swarm"), "PYTHONDONTWRITEBYTECODE": "1"}
    p = subprocess.run([sys.executable, str(ROOT / "scripts" / "code_checks.py"), "--root", str(root),
                        "--changed-only", "--json", *args], capture_output=True, text=True, env=env)
    return p.returncode, json.loads(p.stdout)


def test_changed_only_runs_pytest_for_an_untracked_failing_test(tmp_path, repo):
    (repo / "svc" / "test_new.py").write_text("def test_new():\n    assert False\n")
    rc, out = _checks(tmp_path, repo)
    assert (rc, out["results"]["pytest"]) == (1, "fail")


def test_changed_only_from_a_subdirectory_root_sees_the_change(tmp_path, repo):
    (repo / "svc" / "test_app.py").write_text("def test_ok():\n    assert False\n")
    rc, out = _checks(tmp_path, repo / "svc")
    assert (rc, out["results"]["pytest"]) == (1, "fail")
    assert out["changed_files"] == ["test_app.py"]


def test_changed_only_runs_the_project_tests_for_a_deletion(tmp_path, repo):
    (repo / "svc" / "extra.py").unlink()
    rc, out = _checks(tmp_path, repo)
    assert rc == 0, out
    assert out["results"]["pytest"] == "pass"


def test_changed_only_with_a_missing_base_ref_is_an_input_error(tmp_path, repo):
    rc, out = _checks(tmp_path, repo, "--diff-base", "origin/main")
    assert (rc, out["error"]["code"]) == (2, "E-INPUT")


def test_changed_only_with_no_change_runs_nothing(tmp_path, repo):
    rc, out = _checks(tmp_path, repo)
    assert (rc, out["results"]) == (0, {})


def _autonomous_run():
    spec = importlib.util.spec_from_file_location("autonomous_run_patterns", ROOT / "hooks" / "autonomous_run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("brief, pattern", [
    ("add dependency injection to the service layer", "feature"),
    ("build an incident management dashboard", "feature"),
    ("add a bumper animation and update the dependency injection container", "feature"),
    ("build a CVE search page", "feature"),
    ("fix CVE-2026-1234 in the parser", "hotfix"),
    ("patch the CVE in our TLS setup", "hotfix"),
    ("hotfix the login crash", "hotfix"),
    ("fix the production incident in checkout", "hotfix"),
    ("bump dependencies", "dependency"),
    ("upgrade all npm dependencies", "dependency"),
    ("open a dependency update for the api", "dependency"),
    ("bump lodash to 4.17.21", "dependency"),
    ("CVE fix needed", "hotfix"),
    ("fixing the CVE in the parser", "hotfix"),
    ("production-incident: checkout is down", "hotfix"),
    ("patch dependencies", "dependency"),
    ("we need the updated dependencies", "dependency"),
    ("dependency-bump for the api", "dependency"),
    ("upgrading lodash to 4.17.21", "dependency"),
])
def test_pattern_for_matches_words_not_substrings(brief, pattern):
    assert _autonomous_run().pattern_for(brief) == pattern
