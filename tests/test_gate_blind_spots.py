"""The security and review gates see every file and every dependency finding (SwarmAuditHooks-1, 2, 3, 6; SwarmAuditTools-1).

Real git over temporary repositories; audit tools are PATH shims; no network."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from swarm.errors import SwarmError

ROOT = Path(__file__).resolve().parent.parent
VALUE = "S3cretPassw0rd-Value-9x8y"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_blind_spots", ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sec, rev = _load("sec_gate"), _load("rev_gate")


def write(root: Path, rel: str, data: str | bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)


def secret_locations(root: Path) -> list[str]:
    findings, _ = sec.scan_files(root, ROOT / "scripts" / "sec_gate.py")
    return sorted(f["location"] for f in findings if f["kind"] == "secrets")


@pytest.mark.parametrize("ancestor", ["build", ".swarm/worktrees"])
def test_a_skip_directory_above_the_root_hides_nothing(tmp_path, ancestor):
    root = tmp_path / ancestor / "T1"
    write(root, "src/app.py", f'password = "{VALUE}"\n')
    write(root, "build/out.py", f'password = "{VALUE}"\n')
    assert secret_locations(root) == ["src/app.py:1"]


def test_undecodable_and_quoted_key_files_are_scanned(tmp_path):
    write(tmp_path, "latin.py", b'# caf\xe9\npassword = "' + VALUE.encode() + b'"\n')
    write(tmp_path, "late.md", b"x" * 9000 + b'\xe9\npassword = "' + VALUE.encode() + b'"\n')
    write(tmp_path, "appsettings.json", json.dumps({"password": VALUE}))
    write(tmp_path, "blob.bin", b"\xff" * 64)
    assert secret_locations(tmp_path) == ["appsettings.json:1", "late.md:2", "latin.py:2"]


def test_an_unreadable_file_is_scan_incomplete(tmp_path, monkeypatch):
    write(tmp_path, "locked.py", "x = 1\n")
    real = Path.read_text

    def refuse(self, *args, **kwargs):
        if self.name == "locked.py":
            raise PermissionError(13, "denied")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", refuse)
    findings, _ = sec.scan_files(tmp_path, ROOT / "scripts" / "sec_gate.py")
    assert [(f["location"], f["severity"], f["summary"].split(":")[0]) for f in findings] == [("locked.py", "major", "scan-incomplete")]


def shim(tmp_path: Path, monkeypatch, name: str, body: str) -> None:
    path = tmp_path / "bin" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"#!{sys.executable}\nimport sys\n{body}\n")
    path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{path.parent}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize("frame,severity", [({"module": "m", "function": "F"}, "major"), ({"module": "m"}, "minor")],
                         ids=["called", "uncalled"])
def test_indented_govulncheck_findings_are_counted(tmp_path, monkeypatch, frame, severity):
    messages = [{"config": {}}, {"finding": {"osv": "GO-1", "trace": [frame]}}, {"finding": {"osv": "GO-1", "trace": [frame]}}]
    out = "".join(json.dumps(m, indent=2) + "\n" for m in messages)
    shim(tmp_path, monkeypatch, "govulncheck", f"sys.stdout.write({out!r})")
    write(tmp_path / "repo", "go.mod", "module x\n")
    findings, runs = sec.dep_audit(tmp_path / "repo", 60)
    assert runs == {"govulncheck": "fail"}
    assert [(f["severity"], f["summary"].split()[1]) for f in findings] == [(severity, "1")]


@pytest.mark.parametrize("manifest,text,target", [
    ("requirements.txt", "requests==2.0\n", "requirements.txt"),
    ("pyproject.toml", '[project]\nname = "x"\ndependencies = ["requests==2.0"]\n', "."),
])
def test_pip_audit_audits_the_repository_manifests(tmp_path, monkeypatch, manifest, text, target):
    vulnerable = json.dumps({"dependencies": [{"name": "requests", "vulns": [{"id": "PYSEC-1"}]}]})
    shim(tmp_path, monkeypatch, "pip-audit",
         f"hit = sys.argv[-1] == {target!r}\nprint({vulnerable!r} if hit else '{{\"dependencies\": []}}')\nsys.exit(int(hit))")
    write(tmp_path / "repo", manifest, text)
    findings, runs = sec.dep_audit(tmp_path / "repo", 60)
    assert runs == {"pip-audit": "fail"} and [f["severity"] for f in findings] == ["major"]


def test_a_tool_only_pyproject_is_not_a_dependency_manifest(tmp_path, monkeypatch):
    shim(tmp_path, monkeypatch, "pip-audit", "sys.exit(1)")
    write(tmp_path / "repo", "pyproject.toml", "[tool.ruff]\nline-length = 100\n")
    assert sec.dep_audit(tmp_path / "repo", 60) == ([], {"pip-audit": "skipped:no-dependencies"})


def test_a_literal_replacement_char_and_nul_in_valid_utf8_is_scanned(repo):
    # A literal U+FFFD in valid UTF-8 must not mark a non-source file binary (strict-decode test, not a U+FFFD test).
    write(repo, "notes.txt", '\ufffd \x00 {"password": "%s"}\n' % VALUE)
    assert review_secrets(repo) == ["notes.txt:1"]


@pytest.mark.parametrize("osv", [123, None], ids=["int-osv", "null-osv"])
def test_a_govulncheck_finding_with_a_non_string_osv_fails_closed(tmp_path, monkeypatch, osv):
    shim(tmp_path, monkeypatch, "govulncheck", f"print({json.dumps({'finding': {'osv': osv, 'trace': []}})!r})")
    write(tmp_path / "repo", "go.mod", "module x\n")
    findings, runs = sec.dep_audit(tmp_path / "repo", 60)
    assert runs == {"govulncheck": "fail"} and [f["severity"] for f in findings] == ["major"]


def test_a_govulncheck_finding_without_an_osv_id_fails_closed(tmp_path, monkeypatch):
    shim(tmp_path, monkeypatch, "govulncheck", f"print({json.dumps({'finding': {'trace': []}})!r})")
    write(tmp_path / "repo", "go.mod", "module x\n")
    findings, runs = sec.dep_audit(tmp_path / "repo", 60)
    assert runs == {"govulncheck": "fail"} and [f["severity"] for f in findings] == ["major"]


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path / "repo"
    write(root, "app/main.py", "x = 1\n")
    write(root, "img.bin", b"\0\1")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "one")
    return root


def review_secrets(root: Path, scopes: list[str] | None = None) -> list[str]:
    findings = rev.mechanical_checks(rev.collect_changes(root, "HEAD", scopes), 800, ROOT / "scripts" / "rev_gate.py", root)
    return [f["location"] for f in findings if f["kind"] == "secret"]


@pytest.mark.parametrize("hostile", ["attributes", "external", "mnemonic", "noprefix"])
def test_git_config_and_attributes_cannot_hide_a_change(repo, monkeypatch, hostile):
    write(repo, "app/main.py", f'x = 1\npassword = "{VALUE}"\n')
    if hostile == "attributes":
        write(repo, ".gitattributes", "* -diff\n")
    else:
        key = {"external": "external = true", "mnemonic": "mnemonicPrefix = true", "noprefix": "noprefix = true"}[hostile]
        write(repo.parent, "gitconfig", f"[diff]\n\t{key}\n")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(repo.parent / "gitconfig"))
    assert review_secrets(repo, ["app"]) == ["app/main.py:2"]


@pytest.mark.parametrize("line", [b'y = 1\rpassword = "%s"\n', b'# caf\xe9\x00\npassword = "%s"\n', b'{"password": "%s"}\n'],
                         ids=["carriage-return", "nul-and-latin-1", "quoted-key"])
def test_no_byte_or_quoting_in_a_source_line_hides_it(repo, line):
    write(repo, "app/main.py", line % VALUE.encode())
    assert [loc.split(":")[0] for loc in review_secrets(repo)] == ["app/main.py"]


def test_a_changed_binary_stays_binary(repo):
    write(repo, "img.bin", b"\0\1\2\xff")
    assert rev.collect_changes(repo, "HEAD")["img.bin"] == {"added": 0, "deleted": 0, "lines": [], "binary": True}


def test_a_root_below_the_top_level_reports_paths_under_the_root(repo):
    write(repo, "app/main.py", f'password = "{VALUE}"\n')
    assert review_secrets(repo / "app") == ["main.py:1"]


def test_a_failed_diff_is_an_error_not_an_empty_change_set(repo):
    with pytest.raises(SwarmError, match="git failed"):
        rev.collect_changes(repo, "no-such-ref")


@pytest.mark.parametrize("tracked", [True, False], ids=["diff", "untracked"])
def test_one_undecodable_line_does_not_hide_a_text_file(repo, tracked):
    write(repo, "settings.json", "{}\n")
    if tracked:
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "two")
    write(repo, "settings.json", b'// caf\xe9\n{"password": "' + VALUE.encode() + b'"}\n')
    assert review_secrets(repo) == ["settings.json:2"]
