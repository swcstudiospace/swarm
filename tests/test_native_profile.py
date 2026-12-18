"""U19: native artifact profile detection and release-profile probe (careful mode keeps debug local default)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarm import _native_loader

ROOT = Path(__file__).resolve().parent.parent


def _elf(path: Path, *, debug: bool, padding: int = 0) -> Path:
    """Build a minimal ELF64 little-endian file with or without a .debug_info section."""
    if not debug:
        path.write_bytes(b"\x7fELF" + b"\x00" * 60 + b"\x00" * padding)
        return path
    shstrtab = b"\x00.shstrtab\x00.debug_info\x00"
    names = {".shstrtab": 1, ".debug_info": shstrtab.index(b".debug_info")}
    shoff = 64
    shentsize = 64
    shnum = 3
    shstr_off = shoff + shnum * shentsize
    debug_off = shstr_off + len(shstrtab)
    header = bytearray(64)
    header[0:4] = b"\x7fELF"
    header[4] = 2
    header[5] = 1
    header[6] = 1
    import struct as _struct
    _struct.pack_into("<Q", header, 0x28, shoff)
    _struct.pack_into("<H", header, 0x34, 64)
    _struct.pack_into("<H", header, 0x3A, shentsize)
    _struct.pack_into("<H", header, 0x3C, shnum)
    _struct.pack_into("<H", header, 0x3E, 1)
    sec0 = bytes(shentsize)
    sec1 = bytearray(shentsize)
    _struct.pack_into("<I", sec1, 0, names[".shstrtab"])
    _struct.pack_into("<I", sec1, 4, 3)
    _struct.pack_into("<Q", sec1, 0x18, shstr_off)
    _struct.pack_into("<Q", sec1, 0x20, len(shstrtab))
    sec2 = bytearray(shentsize)
    _struct.pack_into("<I", sec2, 0, names[".debug_info"])
    _struct.pack_into("<I", sec2, 4, 1)
    _struct.pack_into("<Q", sec2, 0x18, debug_off)
    _struct.pack_into("<Q", sec2, 0x20, 16)
    body = bytes(header) + sec0 + bytes(sec1) + bytes(sec2) + shstrtab + b"\x00" * 16
    path.write_bytes(body + b"\x00" * padding)
    return path


def test_debug_elf_reports_debug_profile(tmp_path: Path) -> None:
    path = _elf(tmp_path / "_native.abi3.so", debug=True)
    module = SimpleNamespace(__file__=str(path))
    report = _native_loader.native_build_report(module)
    assert report["profile"] == "debug"
    assert report["debug_info"] is True
    assert report["path"] == str(path)


def test_stripped_small_elf_reports_release_profile(tmp_path: Path) -> None:
    path = _elf(tmp_path / "_native.abi3.so", debug=False, padding=128)
    module = SimpleNamespace(__file__=str(path))
    report = _native_loader.native_build_report(module)
    assert report["profile"] == "release"
    assert report["debug_info"] is False
    assert report["bytes"] == path.stat().st_size


def test_stripped_elf_with_orphan_debug_strings_reports_release(tmp_path: Path) -> None:
    path = tmp_path / "_native.abi3.so"
    path.write_bytes(b"\x7fELF" + b"\x00" * 60 + b"\x00" * 16 + b".debug_info\x00.debug_line\x00")
    report = _native_loader.native_build_report(SimpleNamespace(__file__=str(path)))
    assert report["profile"] == "release"
    assert report["debug_info"] is False


def test_large_artifact_falls_back_to_debug_heuristic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _elf(tmp_path / "_native.abi3.so", debug=False, padding=64)
    module = SimpleNamespace(__file__=str(path))
    monkeypatch.setattr(_native_loader, "_DEBUG_SIZE_HEURISTIC", 16)
    report = _native_loader.native_build_report(module)
    assert report["profile"] == "debug"


def test_missing_module_path_is_unknown() -> None:
    report = _native_loader.native_build_report(SimpleNamespace())
    assert report["profile"] == "unknown"
    assert report["path"] is None


def test_probe_reports_json_when_extension_importable() -> None:
    pytest.importorskip("swarm._native")
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "_native_profile_probe.py"), "--json", "--iterations", "3"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["profile"] in ("debug", "release")
    assert isinstance(report["bytes"], int) and report["bytes"] > 0
    assert report["import_ms"] >= 0
    assert report["call_name"] in ("graph_api_version", "wire_codes", "version")
