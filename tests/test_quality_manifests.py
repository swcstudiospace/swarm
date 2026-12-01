"""Manifest-only dependency removals stay removed.

For each crate, the named dependency must be absent from every dependency table of its
Cargo.toml (target-specific tables included; a `package =` rename counts as the same
dependency), and no Rust source under that crate (src, tests, benches, examples, build.rs)
may reference it by its crate identifier. Stdlib only.
"""
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CRATES = ROOT / "crates"
SOURCE_DIRS = ("src", "tests", "benches", "examples")
DEPENDENCY_TABLES = ("dependencies", "dev-dependencies", "build-dependencies")

REMOVED = {
    "gsd-scheduler": ("topo", "ulid", "serde_json", "async-trait", "crossbeam", "itertools"),
    "gsd-observability": ("metrics", "tempfile"),
    "gsd-serde": ("bytes",),
    "gsd-nexus": ("tokio", "tokio-test", "proptest", "tempfile"),
    "gsd-security": ("bytes",),
}
CASES = [(crate, dep) for crate, deps in REMOVED.items() for dep in deps]


def _manifest(crate_dir):
    return tomllib.loads((crate_dir / "Cargo.toml").read_text(encoding="utf-8"))


def _dependency_tables(manifest):
    for table in DEPENDENCY_TABLES:
        yield manifest.get(table, {})
    for target in manifest.get("target", {}).values():
        for table in DEPENDENCY_TABLES:
            yield target.get(table, {})


def _resolutions(manifest, dep):
    """(key, package) for every table entry that resolves to dep, by its key or its `package =` rename."""
    found = []
    for table in _dependency_tables(manifest):
        for key, spec in table.items():
            package = spec.get("package", key) if isinstance(spec, dict) else key
            if key == dep or package == dep:
                found.append((key, package))
    return found


def _identifiers(manifest, dep):
    """Rust identifiers source may use for dep: its crate name, plus any alias key that renames it."""
    names = {dep.replace("-", "_")}
    names |= {key.replace("-", "_") for key, _ in _resolutions(manifest, dep)}
    return names

def _local_module_idents(crate_dir):
    """Identifiers of the crate's own modules (src/<name>.rs or src/<name>/mod.rs).

    A `use <name>::` in src/ then re-exports the local module, not an external
    crate of the same name, so it must not count as a reference to the removed
    dependency. Tests, examples, benches and build.rs are separate crates
    where the local module is not in scope, so they stay fully scanned.
    """
    src = crate_dir / "src"
    names = set()
    if src.is_dir():
        for path in src.rglob("*.rs"):
            names.add(path.parent.name if path.name == "mod.rs" else path.stem)
    return names


def _rust_sources(crate_dir):
    for sub in SOURCE_DIRS:
        base = crate_dir / sub
        if base.is_dir():
            yield from sorted(base.rglob("*.rs"))
    build = crate_dir / "build.rs"
    if build.is_file():
        yield build


def _reference_pattern(ident):
    name = re.escape(ident)
    return re.compile(
        rf"(?<![\w:])(?:::)?{name}\s*::"             # path use: tokio::spawn, #[tokio::test]
        rf"|(?<![\w:]){name}\s*!(?!=)"               # macro call: proptest!(...)
        rf"|#!?\[\s*(?:::)?{name}\b"                 # attribute: #[async_trait]
        rf"|\b(?:use|extern\s+crate)\s+(?:::)?{name}\b"
    )


def _source_hits(crate_dir, idents, local_idents=()):
    patterns = {ident: _reference_pattern(ident) for ident in sorted(idents)}
    hits = []
    for path in _rust_sources(crate_dir):
        in_src = path.relative_to(crate_dir).parts[:1] == ("src",)
        active = [
            pattern
            for ident, pattern in patterns.items()
            if not (in_src and ident in local_idents)
        ]
        if not active:
            continue
        text = path.read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), 1):
            if any(pattern.search(line) for pattern in active):
                hits.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
    return hits


@pytest.mark.parametrize(("crate", "dep"), CASES, ids=[f"{c}:{d}" for c, d in CASES])
def test_removed_dependency_is_absent_from_manifest_and_source(crate, dep):
    crate_dir = CRATES / crate
    manifest = _manifest(crate_dir)
    assert _resolutions(manifest, dep) == [], f"{crate}/Cargo.toml still declares {dep}"
    assert list(_rust_sources(crate_dir)), f"{crate} has no Rust sources to scan"
    hits = _source_hits(crate_dir, _identifiers(manifest, dep), _local_module_idents(crate_dir))
    assert not hits, "\n".join(hits)
