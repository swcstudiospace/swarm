"""NIF leaf purity invariants that hold from manifests alone (no cargo/compiler needed)."""
from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = {"pyo3", "tokio", "gsd-python", "rustler"}


def test_workspace_includes_nif_leaf_and_no_panic_abort_profile() -> None:
    cargo = tomllib.loads((ROOT / "Cargo.toml").read_text(encoding="utf-8"))
    assert "crates/gsd-nif-core" in cargo["workspace"]["members"]
    for name, profile in (cargo.get("profile") or {}).items():
        if isinstance(profile, dict):
            assert profile.get("panic") != "abort", f"profile {name} must not abort on panic"


def test_nif_leaf_has_only_pure_dependencies_and_nif_depends_on_it() -> None:
    leaf = tomllib.loads((ROOT / "crates/gsd-nif-core/Cargo.toml").read_text(encoding="utf-8"))
    deps = set((leaf.get("dependencies") or {}).keys())
    assert deps, "leaf must declare its dependencies"
    assert not (deps & FORBIDDEN), f"leaf must not depend on {sorted(deps & FORBIDDEN)}"
    nif = tomllib.loads((ROOT / "crates/gsd-nif/Cargo.toml").read_text(encoding="utf-8"))
    assert "gsd-nif-core" in (nif.get("dependencies") or {})
