"""Import gate for the required PyO3 extension ``swarm._native``.

The extension is required for every install. ``load_native`` never falls back to pure Python:
when the extension cannot be imported it raises an ``ImportError`` that names the install step.
``SWARM_PURE_PYTHON=1`` skips the native import; the test suite sets it so the pure-Python
oracles run without building the extension.
"""
from __future__ import annotations

import importlib
import logging
import os
import struct
import sys
from pathlib import Path
from types import ModuleType

_MODULE = "swarm._native"
_MISSING_TEXT = f"No module named '{_MODULE}'"
_MISSING_ATTR = object()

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


NATIVE_API_VERSION = "native/1"
"""The ``swarm._native`` module version this loader expects (U26 handshake)."""


class NativeVersionMismatchError(ImportError):
    """The extension imported but its ``native_api_version()`` is not the expected module version.

    Carries ``expected`` and ``actual`` (``None`` when the getter is missing,
    not callable, or raised); the message names both so a stale binary is
    diagnosable from the error alone. Subclasses ``ImportError`` so existing
    import-failure handling still catches it.
    """

    def __init__(self, expected: str, actual: object) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"swarm._native version handshake failed: expected native_api_version={expected!r}, "
            f"actual={actual!r}. Rebuild and reinstall the extension "
            f"(`pip install -e .` or `maturin develop` from the repository root), then retry."
        )


def check_native_version(module: ModuleType, expected: str = NATIVE_API_VERSION) -> str:
    """Return ``module``'s native version; raise ``NativeVersionMismatchError`` on any mismatch.

    The check is the whole handshake: no-op (returns the version) when the
    extension's ``native_api_version()`` equals ``expected``, loud typed
    failure otherwise — including a missing/non-callable getter or a getter
    that raises. It never selects an artifact, so the debug ``.so`` default
    import (HITL-12) is unchanged.
    """
    try:
        getter = getattr(module, "native_api_version", None)
        if not callable(getter):
            raise NativeVersionMismatchError(expected, None)
        actual = getter()
    except NativeVersionMismatchError:
        raise
    except Exception as exc:
        raise NativeVersionMismatchError(expected, f"<native_api_version raised {type(exc).__name__}: {exc}>") from exc
    if actual != expected:
        raise NativeVersionMismatchError(expected, actual)
    return actual


def load_native() -> ModuleType:
    """Import and return ``swarm._native``; raise an actionable ImportError when it is unavailable.

    After a successful import the module version handshake runs outside the
    ImportError wrap below, so a stale binary fails loudly with
    ``NativeVersionMismatchError`` instead of the generic install hint.

    Backward compatibility: a legacy binary with no ``native_api_version``
    attribute at all (built before the handshake existed) is warned about
    and accepted — existing deployments that upgrade only the Python package
    degrade gracefully (engines feature-detect) instead of breaking at
    import. A present-but-wrong/raising getter still fails via
    ``check_native_version``.
    """
    try:
        module = importlib.import_module(_MODULE)
    except ImportError as exc:
        if str(exc) == _MISSING_TEXT:
            raise ImportError(_INSTALL_HINT) from None
        raise ImportError(f"{_INSTALL_HINT} Import failed with: {exc}") from exc
    try:
        getter = getattr(module, "native_api_version", _MISSING_ATTR)
    except Exception:
        getter = None  # attribute lookup raised; check_native_version wraps it
    if getter is _MISSING_ATTR:
        # logging, not warnings.warn: PYTHONWARNINGS=error must not turn
        # this degrade-gracefully path into an import failure.
        logging.getLogger(__name__).warning(
            "swarm._native has no native_api_version (legacy pre-handshake build); "
            "accepting it for backward compatibility — rebuild and reinstall the "
            "extension (`pip install -e .` or `maturin develop`) to silence this warning."
        )
        return module
    check_native_version(module)
    return module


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
    """True when the ELF section table carries a non-empty DWARF/debug section.

    Release wheels are stripped (`strip = "symbols"`) and may still contain stale
    `.debug_*` strings in data, so only real section headers count. A stripped ELF
    with no section table has no debug sections (profile determined by size).
    """
    try:
        file_size = path.stat().st_size
        with path.open("rb") as fh:
            head = fh.read(64)
            if len(head) < 64 or head[:4] != b"\x7fELF" or head[4] != 2 or head[5] != 1:
                return False
            shoff = struct.unpack_from("<Q", head, 0x28)[0]
            shentsize = struct.unpack_from("<H", head, 0x3A)[0]
            shnum = struct.unpack_from("<H", head, 0x3C)[0]
            shstrndx = struct.unpack_from("<H", head, 0x3E)[0]
            if shoff == 0 or shnum == 0 or shstrndx >= shnum or shentsize < 64:
                return False
            if shoff + shnum * shentsize > file_size:
                return False
            fh.seek(shoff + shstrndx * shentsize)
            shstr_hdr = fh.read(64)
            if len(shstr_hdr) < 64:
                return False
            shstr_off = struct.unpack_from("<Q", shstr_hdr, 0x18)[0]
            shstr_size = struct.unpack_from("<Q", shstr_hdr, 0x20)[0]
            if shstr_size == 0 or shstr_off + shstr_size > file_size:
                return False
            fh.seek(shstr_off)
            names = fh.read(shstr_size)
            fh.seek(shoff)
            headers = fh.read(shnum * shentsize)
            for index in range(shnum):
                entry = headers[index * shentsize : index * shentsize + 64]
                if len(entry) < 64:
                    return False
                name_off = struct.unpack_from("<I", entry, 0)[0]
                section_size = struct.unpack_from("<Q", entry, 0x20)[0]
                if section_size == 0 or name_off >= len(names):
                    continue
                end = names.find(b"\x00", name_off)
                name = names[name_off:end if end >= 0 else len(names)]
                if name.startswith(b".debug_") or name.startswith(b".zdebug_"):
                    return True
            return False
    except (OSError, struct.error):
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
