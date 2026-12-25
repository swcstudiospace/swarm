"""bazel/gen_crate_builds.py: the generated BUILD files follow the cargo manifests."""

import os
import pwd
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GENERATOR = ROOT / "bazel" / "gen_crate_builds.py"


def _run(workspace: Path, *command: str) -> None:
    # The suite points HOME at a scratch directory; cargo needs the real one for its toolchain.
    env = {**os.environ, "HOME": pwd.getpwuid(os.getuid()).pw_dir}
    subprocess.run(command, cwd=workspace, env=env, check=True, capture_output=True)


def _generate(workspace: Path) -> None:
    _run(workspace, sys.executable, str(GENERATOR))


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_features_and_proc_macros_follow_cargo_resolution(tmp_path: Path) -> None:
    _write(tmp_path / "Cargo.toml", """
[workspace]
resolver = "2"
members = ["crates/app", "crates/util", "crates/derive"]

[workspace.package]
edition = "2021"

[workspace.dependencies]
util = { path = "crates/util" }
derive = { path = "crates/derive" }
""")
    for name, extra in (
        ("app", '[dependencies]\nutil = { workspace = true, features = ["extra"] }\n'
                "derive = { workspace = true }\n"
                '[dev-dependencies]\nutil = { workspace = true, features = ["devonly"] }\n'),
        ("util", '[features]\ndefault = ["base"]\nbase = []\nextra = ["implied"]\nimplied = []\ndevonly = []\n'),
        ("derive", "[lib]\nproc-macro = true\n"),
    ):
        crate = tmp_path / "crates" / name
        _write(crate / "Cargo.toml",
               f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition.workspace = true\n{extra}')
        _write(crate / "src" / "lib.rs", "")
    # A stray manifest is not validated by cargo, so none of it may reach a BUILD file.
    _write(tmp_path / "crates/stray/Cargo.toml", '[package]\nname = \'x")\'\n')
    _write(tmp_path / "crates/stray/src/lib.rs", "")
    # An excluded non-member still gets its comment-only BUILD file, whatever its manifest says.
    _write(tmp_path / "crates/gsd-cli/Cargo.toml", "[features]\n")
    for path in ("src/main.rs", "src/tool.rs", "src/bin/dirbin/main.rs", "tests/suite/main.rs"):
        _write(tmp_path / "crates/app" / path, "fn main() {}\n")
    with (tmp_path / "crates/app/Cargo.toml").open("a") as manifest:
        manifest.write('[[bin]]\nname = "tool"\npath = "src/tool.rs"\n')
    _run(tmp_path, "cargo", "generate-lockfile", "--offline")

    _generate(tmp_path)

    util = (tmp_path / "crates/util/BUILD.bazel").read_text()
    assert 'crate_features = ["base", "default", "extra", "implied"]' in util
    assert 'load("@rules_rust//rust:defs.bzl", "rust_library", "rust_test")\n' in util
    assert "cargo_build_script" not in util and "rust_binary" not in util
    app = (tmp_path / "crates/app/BUILD.bazel").read_text()
    assert 'proc_macro_deps = [\n        "//crates/derive:derive",' in app
    rules = {block.split('"')[1]: block for block in app.split("\nrust_")[1:]}
    assert {"app", "app_bin", "tool", "dirbin", "app_itest_suite"} <= rules.keys()
    assert 'crate_root = "src/bin/dirbin/main.rs"' in rules["dirbin"]
    assert 'edition = "2021",' in rules["app"]
    assert not (tmp_path / "crates/stray/BUILD.bazel").exists()
    assert all("compile_data = " in rules[name] for name in ("app_bin", "tool"))
    assert 'crate_root = "tests/suite/main.rs"' in rules["app_itest_suite"]
    assert (tmp_path / "crates/gsd-cli/BUILD.bazel").read_text().startswith("# gsd-cli: no Bazel targets")


def test_committed_build_files_match_the_generator(tmp_path: Path) -> None:
    for name in ("Cargo.toml", "Cargo.lock"):
        shutil.copy(ROOT / name, tmp_path / name)
    shutil.copytree(ROOT / "crates", tmp_path / "crates", ignore=shutil.ignore_patterns("target"))

    _generate(tmp_path)

    stale = [
        str(built.relative_to(tmp_path))
        for built in sorted(tmp_path.glob("crates/*/BUILD.bazel"))
        if built.read_text() != (ROOT / built.relative_to(tmp_path)).read_text()
    ]
    assert not stale, f"run python3 bazel/gen_crate_builds.py and commit: {stale}"
