"""Import gate for the required PyO3 extension ``swarm._native``.

The extension is required for every install. ``load_native`` never falls back to pure Python:
when the extension cannot be imported it raises an ``ImportError`` that names the install step.
``SWARM_PURE_PYTHON=1`` skips the native import; the test suite sets it so the pure-Python
oracles run without building the extension.
"""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path
from types import ModuleType

_MODULE = "swarm._native"
_MISSING_TEXT = f"No module named '{_MODULE}'"

PURE_PYTHON_ENV = "SWARM_PURE_PYTHON"

_INSTALL_HINT = (
    "swarm requires its native extension swarm._native (PyO3). Build and install it with "
    "`pip install -e .` (or `maturin develop`) from the repository root with Python 3.12+ on "
    "Linux x86_64, then retry. A plain `pip install .` is not enough for this repo's own "
    "`scripts/*.py`: they put the repository root first on `sys.path`, so the source `swarm/` "
    "package shadows an installed wheel and the extension must be importable from the tree "
    "(11-GAP-02-PLAN.md, row 20). Tests that deliberately run the pure-Python oracles may "
    "set {env}=1 instead."
).format(env=PURE_PYTHON_ENV)


def pure_python_requested() -> bool:
    """Return True when ``SWARM_PURE_PYTHON`` is exactly ``"1"``."""
    return os.environ.get(PURE_PYTHON_ENV) == "1"


def load_native() -> ModuleType:
    """Import and return ``swarm._native``; raise an actionable ImportError when it is unavailable."""
    try:
        return importlib.import_module(_MODULE)
    except ImportError as exc:
        if str(exc) == _MISSING_TEXT:
            raise ImportError(_INSTALL_HINT) from None
        raise ImportError(f"{_INSTALL_HINT} Import failed with: {exc}") from exc


_DEBUG_SECTION_MARKERS = (b".debug_info", b".debug_line", b".debug_str")
_DEBUG_SIZE_HEURISTIC = 30 * 1024 * 1024


def native_module_path(module: ModuleType | None = None) -> Path | None:
    """Return the compiled extension file backing ``swarm._native`` (or a supplied module), if known."""
    mod = module if module is not None else sys.modules.get(_MODULE)
    if mod is None:
        try:
            mod = load_native()
        except ImportError:
            return None
    file = getattr(mod, "__file__", None)
    return Path(file) if isinstance(file, str) and file else None


def _elf_has_debug_sections(path: Path) -> bool:
    """True when the ELF extension carries DWARF debug info (the debug build default)."""
    try:
        with path.open("rb") as fh:
            head = fh.read(4)
            if head != b"\x7fELF":
                return False
            overlap = 32
            tail = b""
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    return False
                window = tail + chunk
                if any(marker in window for marker in _DEBUG_SECTION_MARKERS):
                    return True
                tail = window[-overlap:]
    except OSError:
        return False


def native_build_report(module: ModuleType | None = None) -> dict[str, object]:
    """Describe the loaded native artifact: path, bytes, profile (debug/release/unknown) and debug info presence.

    Release wheel builds use `strip = "symbols"` (Cargo.toml) with default `debug = false`, so they lack
    DWARF sections and are well under the 30 MiB heuristic. The repository-local `maturin develop`
    artifact is currently the debug build (U19 careful mode keeps it the default until release evidence).
    """
    path = native_module_path(module)
    if path is None:
        return {"path": None, "bytes": None, "profile": "unknown", "debug_info": False}
    try:
        size = path.stat().st_size
    except OSError:
        return {"path": str(path), "bytes": None, "profile": "unknown", "debug_info": False}
    has_debug = _elf_has_debug_sections(path)
    if has_debug or size >= _DEBUG_SIZE_HEURISTIC:
        profile = "debug"
    else:
        profile = "release"
    return {"path": str(path), "bytes": size, "profile": profile, "debug_info": has_debug}
