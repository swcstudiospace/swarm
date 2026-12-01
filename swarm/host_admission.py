"""Host-health admission gate (Phase 3, Python mirror).

Mirrors ``crates/gsd-sched-core/src/admission.rs`` (decision) and
``crates/gsd-governor/src/host_health.rs`` (measurement): the governor
probe *measures* root-disk free space, swap pressure, 1-minute load
against core count, and the cargo-freeze-guard hold flag; this module
*decides* whether a work unit is offered.

Rules (thresholds come from :class:`AdmissionConfig`, never constants;
a disk band trips at *or below* its threshold, the canonical
``trips_at_or_below`` boundary shared with the Rust gates):

- Freeze-guard state file non-empty: builds are held (``freeze-guard``).
- Disk free at/below critical (default 10 GiB): builds refused
  (``disk-critical``).
- Swap in use and 1-minute load above the core count: everything
  refused (``swap-load``).
- Disk free at/below warn (default 20 GiB): builds refused
  (``disk-warn``); non-build work is admitted with ``throttle=True``
  (the pass parallelism is halved, see :func:`apply_throttle`).

Evaluation order mirrors the Rust ``evaluate``: freeze-guard and
disk-critical for builds first, then swap-load for everything, then
disk-warn for builds.

Probe discipline: :func:`probe_host` never raises. Whatever cannot be
read stays at its healthy-unknown value (no swap, idle load, not held,
unknown disk with ``disk_total_bytes == 0``); disk rules only fire on a
known disk reading (``disk_total_bytes > 0``), so an unknown disk is
fail-open instead of masquerading as a full one.

Pure stdlib; importing this module has no side effects.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from typing import Iterable

__all__ = [
    "BYTES_PER_GIB",
    "CLASS_DISK_CRITICAL",
    "CLASS_DISK_WARN",
    "CLASS_FREEZE_GUARD",
    "CLASS_SWAP_LOAD",
    "DEFAULT_DISK_CRITICAL_BYTES",
    "DEFAULT_DISK_WARN_BYTES",
    "DEFAULT_FREEZE_GUARD_PATH",
    "AdmissionConfig",
    "AdmissionDecision",
    "HostHealth",
    "apply_throttle",
    "evaluate",
    "parse_loadavg",
    "parse_meminfo",
    "probe_host",
    "queue_depth_by_reason",
    "throttle_divisor",
]

#: Bytes in one GiB. Threshold defaults are expressed through this.
BYTES_PER_GIB = 1024 * 1024 * 1024

#: Default refusal threshold: at/below this much free root-disk space,
#: nothing that builds is admitted.
DEFAULT_DISK_CRITICAL_BYTES = 10 * BYTES_PER_GIB

#: Default throttle threshold: at/below this much free root-disk space,
#: only non-build work is admitted and pool concurrency is halved.
DEFAULT_DISK_WARN_BYTES = 20 * BYTES_PER_GIB

#: Where the cargo-freeze-guard leaves its state: a non-empty (past
#: whitespace) file means builds are currently held.
DEFAULT_FREEZE_GUARD_PATH = "/var/lib/cargo-freeze-guard/stopped.txt"

#: Reason class of a freeze-guard refusal.
CLASS_FREEZE_GUARD = "freeze-guard"
#: Reason class of a disk-critical refusal.
CLASS_DISK_CRITICAL = "disk-critical"
#: Reason class of a disk-warn refusal.
CLASS_DISK_WARN = "disk-warn"
#: Reason class of a swap-plus-load refusal.
CLASS_SWAP_LOAD = "swap-load"

#: /proc sources of the live probe (module-level so tests can repoint them).
MEMINFO_PATH = "/proc/meminfo"

#: How many bytes of the freeze-guard state file are read.
_FREEZE_GUARD_READ_CAP_BYTES = 4096

_ENV_DISK_CRITICAL_GIB = "SWARM_HOST_DISK_CRITICAL_GIB"
_ENV_DISK_WARN_GIB = "SWARM_HOST_DISK_WARN_GIB"


@dataclass
class HostHealth:
    """One host-health measurement, as the probe reported it."""

    disk_free_bytes: int
    disk_total_bytes: int
    swap_used_bytes: int
    load1: float
    cores: int
    freeze_guard_held: bool


@dataclass
class AdmissionConfig:
    """Thresholds of the host-health admission gate."""

    disk_critical_bytes: int = DEFAULT_DISK_CRITICAL_BYTES
    disk_warn_bytes: int = DEFAULT_DISK_WARN_BYTES
    freeze_guard_path: str = DEFAULT_FREEZE_GUARD_PATH

    @classmethod
    def from_env(cls) -> "AdmissionConfig":
        """Build from ``SWARM_HOST_DISK_CRITICAL_GIB`` / ``SWARM_HOST_DISK_WARN_GIB``.

        Each variable is a float count of GiB. A missing, unparseable,
        non-finite, or negative value falls back to the default for
        that field only.
        """
        return cls(
            disk_critical_bytes=_gib_from_env(_ENV_DISK_CRITICAL_GIB, DEFAULT_DISK_CRITICAL_BYTES),
            disk_warn_bytes=_gib_from_env(_ENV_DISK_WARN_GIB, DEFAULT_DISK_WARN_BYTES),
        )


@dataclass
class AdmissionDecision:
    """One admission verdict; ``detail`` always embeds the measured numbers."""

    admit: bool
    throttle: bool
    reason_class: str | None
    detail: str


def _gib_from_env(name: str, default_bytes: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default_bytes
    try:
        gib = float(raw)
    except (TypeError, ValueError):
        return default_bytes
    if gib != gib or gib in (float("inf"), float("-inf")) or gib < 0:
        return default_bytes
    return int(gib * BYTES_PER_GIB)


def parse_meminfo(text: str) -> dict[str, int]:
    """Parse ``/proc/meminfo`` text into KiB counters.

    Pure fixture helper. Returns ``MemTotal``, ``SwapTotal``, and
    ``SwapFree`` in KiB; missing or malformed entries read as 0,
    never as an error.
    """
    out = {"MemTotal": 0, "SwapTotal": 0, "SwapFree": 0}
    for line in text.splitlines():
        key, sep, rest = line.partition(":")
        if not sep or key not in out:
            continue
        fields = rest.split()
        if not fields:
            continue
        try:
            out[key] = int(fields[0])
        except ValueError:
            out[key] = 0
    return out


def parse_loadavg(text: str) -> float:
    """Parse the 1-minute load from ``/proc/loadavg`` text (first field).

    Pure fixture helper. Unparseable text reads as 0.0.
    """
    fields = text.split()
    if not fields:
        return 0.0
    try:
        return float(fields[0])
    except ValueError:
        return 0.0


def _read_freeze_guard_held(path: str) -> bool:
    """Non-empty (past whitespace) freeze-guard file means builds held.

    Any read failure, or an empty path, means "not held".
    """
    if not path:
        return False
    try:
        with open(path, "rb") as fh:
            data = fh.read(_FREEZE_GUARD_READ_CAP_BYTES)
    except OSError:
        return False
    return any(byte not in b" \t\r\n\x0b\x0c" for byte in data)


def probe_host(config: AdmissionConfig | None = None, *, root: str = "/") -> HostHealth:
    """Probe the live host; never raises (fail-open healthy-unknown).

    Disk from ``shutil.disk_usage(root)``, swap from ``/proc/meminfo``
    (``SwapTotal`` minus ``SwapFree``), load from ``os.getloadavg()``,
    cores from ``os.cpu_count()``, and the freeze-guard hold from the
    configured state file. Each source that cannot be read keeps its
    healthy-unknown value (disk total/free 0, swap 0, load 0.0,
    1 core, not held) while the other sources still measure.
    """
    cfg = config if config is not None else AdmissionConfig()

    disk_free_bytes = 0
    disk_total_bytes = 0
    try:
        usage = shutil.disk_usage(root)
        disk_total_bytes = int(usage.total)
        disk_free_bytes = int(usage.free)
    except Exception:
        disk_free_bytes = 0
        disk_total_bytes = 0

    swap_used_bytes = 0
    try:
        with open(MEMINFO_PATH, encoding="utf-8", errors="replace") as fh:
            mem = parse_meminfo(fh.read())
        swap_used_bytes = max(mem["SwapTotal"] - mem["SwapFree"], 0) * 1024
    except Exception:
        swap_used_bytes = 0

    load1 = 0.0
    try:
        load1 = float(os.getloadavg()[0])
    except Exception:
        load1 = 0.0

    try:
        cores = int(os.cpu_count() or 1)
    except Exception:
        cores = 1
    if cores < 1:
        cores = 1

    return HostHealth(
        disk_free_bytes=disk_free_bytes,
        disk_total_bytes=disk_total_bytes,
        swap_used_bytes=swap_used_bytes,
        load1=load1,
        cores=cores,
        freeze_guard_held=_read_freeze_guard_held(cfg.freeze_guard_path),
    )


def _detail(health: HostHealth, label: str, *, throttle: bool) -> str:
    cores = max(int(health.cores), 1)
    free_gib = health.disk_free_bytes / BYTES_PER_GIB
    swap_mb = health.swap_used_bytes / (1024 * 1024)
    return (
        f"host-health:{label}"
        f":disk_free_gib={free_gib:.2f}:disk_free_bytes={health.disk_free_bytes}"
        f":swap_used_mb={swap_mb:.2f}:swap_used_bytes={health.swap_used_bytes}"
        f":load1={health.load1:.2f}:cores={cores}"
        f":load_per_core={health.load1 / cores:.2f}"
        f":freeze_guard_held={str(health.freeze_guard_held).lower()}"
        f":throttle={str(throttle).lower()}"
    )


def _disk_known(health: HostHealth) -> bool:
    return health.disk_total_bytes > 0


def _at_or_below(free_bytes: int, threshold_bytes: int) -> bool:
    return free_bytes <= threshold_bytes


def evaluate(health: HostHealth, config: AdmissionConfig, *, is_build: bool) -> AdmissionDecision:
    """Evaluate the gate for one work unit.

    Builds are refused first by freeze-guard hold, then by
    disk-critical; then everything is refused by swap-plus-load; then
    builds are refused by disk-warn. Admitted non-build work under the
    warn band (which covers the critical band) carries
    ``throttle=True``; admitted work otherwise does not.
    """
    disk_known = _disk_known(health)
    in_critical = disk_known and _at_or_below(health.disk_free_bytes, config.disk_critical_bytes)
    in_warn = disk_known and _at_or_below(health.disk_free_bytes, config.disk_warn_bytes)

    if is_build and health.freeze_guard_held:
        return AdmissionDecision(
            admit=False, throttle=False, reason_class=CLASS_FREEZE_GUARD,
            detail=_detail(health, CLASS_FREEZE_GUARD, throttle=False),
        )
    if is_build and in_critical:
        return AdmissionDecision(
            admit=False, throttle=False, reason_class=CLASS_DISK_CRITICAL,
            detail=_detail(health, CLASS_DISK_CRITICAL, throttle=False),
        )
    if health.swap_used_bytes > 0 and health.load1 > max(int(health.cores), 1):
        return AdmissionDecision(
            admit=False, throttle=False, reason_class=CLASS_SWAP_LOAD,
            detail=_detail(health, CLASS_SWAP_LOAD, throttle=False),
        )
    if is_build and in_warn:
        return AdmissionDecision(
            admit=False, throttle=False, reason_class=CLASS_DISK_WARN,
            detail=_detail(health, CLASS_DISK_WARN, throttle=False),
        )
    throttle = in_warn
    return AdmissionDecision(
        admit=True, throttle=throttle, reason_class=None,
        detail=_detail(health, "admit", throttle=throttle),
    )


def throttle_divisor(health: HostHealth, config: AdmissionConfig) -> int:
    """Concurrency divisor of a pass: 2 under the warn band, else 1."""
    return 2 if _disk_known(health) and _at_or_below(health.disk_free_bytes, config.disk_warn_bytes) else 1


def apply_throttle(effective_parallel: int, health: HostHealth, config: AdmissionConfig) -> int:
    """Halve the effective parallelism under throttle, never below 1."""
    return max(effective_parallel // throttle_divisor(health, config), 1)


def queue_depth_by_reason(decisions: Iterable[AdmissionDecision | str]) -> dict[str, int]:
    """Group refused decisions by reason class, for the status report.

    Accepts :class:`AdmissionDecision` items (refused ones, i.e.
    ``admit`` is False with a non-None ``reason_class``, are counted)
    and, mirroring the Rust ``queue_depth_by_reason``, raw
    ``host-health:<class>:...`` reason strings. Admitted decisions and
    non-host-health strings are ignored.
    """
    depths: dict[str, int] = {}
    for item in decisions:
        reason_class: str | None = None
        if isinstance(item, AdmissionDecision):
            if item.admit or item.reason_class is None:
                continue
            reason_class = item.reason_class
        elif isinstance(item, str):
            parts = item.split(":")
            if len(parts) < 2 or parts[0] != "host-health" or not parts[1]:
                continue
            reason_class = parts[1]
        else:
            reason = getattr(item, "reason_class", None)
            if reason is None or getattr(item, "admit", False):
                continue
            reason_class = str(reason)
        depths[reason_class] = depths.get(reason_class, 0) + 1
    return depths
