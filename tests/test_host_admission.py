"""Unit tests for the host-health admission gate (swarm/host_admission.py).

Python mirror of crates/gsd-sched-core/src/admission.rs (decision) and
crates/gsd-governor/src/host_health.rs (probe parsing). Fixtures carry
the parsed numbers, never the host the tests happen to run on.
"""

import pytest

from swarm import host_admission
from swarm.host_admission import (
    BYTES_PER_GIB,
    AdmissionConfig,
    AdmissionDecision,
    HostHealth,
    apply_throttle,
    evaluate,
    parse_loadavg,
    parse_meminfo,
    probe_host,
    queue_depth_by_reason,
    throttle_divisor,
)

GIB = BYTES_PER_GIB
MIB = 1024 * 1024

MEMINFO = """\
MemTotal:       16384000 kB
MemFree:         2048000 kB
MemAvailable:    8192000 kB
SwapCached:            0 kB
SwapTotal:       4194304 kB
SwapFree:        3145728 kB
"""

LOADAVG = "9.50 4.25 1.00 3/512 4242\n"


def health(**overrides) -> HostHealth:
    base = dict(
        disk_free_bytes=60 * GIB,
        disk_total_bytes=100 * GIB,
        swap_used_bytes=0,
        load1=0.5,
        cores=4,
        freeze_guard_held=False,
    )
    base.update(overrides)
    return HostHealth(**base)


def cfg(**overrides) -> AdmissionConfig:
    config = AdmissionConfig()
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


# -- pure parse helpers ---------------------------------------------------


def test_parse_meminfo_fixture_swap_counters():
    mem = parse_meminfo(MEMINFO)
    assert mem["MemTotal"] == 16384000
    assert mem["SwapTotal"] == 4194304
    assert mem["SwapFree"] == 3145728
    # Swap in use is the probe's derivation from the same counters.
    assert (mem["SwapTotal"] - mem["SwapFree"]) * 1024 == 1024 * MIB


def test_parse_meminfo_missing_and_malformed_read_as_zero():
    assert parse_meminfo("") == {"MemTotal": 0, "SwapTotal": 0, "SwapFree": 0}
    mem = parse_meminfo("SwapTotal: notanumber kB\nSwapFree:\nGarbage line\n")
    assert mem["SwapTotal"] == 0
    assert mem["SwapFree"] == 0


def test_parse_loadavg_fixture_first_field():
    assert parse_loadavg(LOADAVG) == 9.50
    assert parse_loadavg("0.25 0.10 0.01 1/100 7") == 0.25


def test_parse_loadavg_unparseable_reads_zero():
    assert parse_loadavg("") == 0.0
    assert parse_loadavg("n/a n/a n/a") == 0.0


# -- rule branches ----------------------------------------------------------


def test_healthy_host_admits_build_and_non_build_without_throttle():
    for is_build in (True, False):
        decision = evaluate(health(), cfg(), is_build=is_build)
        assert decision.admit is True
        assert decision.throttle is False
        assert decision.reason_class is None
        assert "60.00" in decision.detail  # disk free GiB
        assert "load1=0.50" in decision.detail
        assert "cores=4" in decision.detail


def test_freeze_guard_refuses_builds_only_with_freeze_guard_class():
    held = health(freeze_guard_held=True)
    build = evaluate(held, cfg(), is_build=True)
    assert build.admit is False
    assert build.reason_class == "freeze-guard"
    assert "host-health:freeze-guard" in build.detail
    assert "freeze_guard_held=true" in build.detail

    non_build = evaluate(held, cfg(), is_build=False)
    assert non_build.admit is True
    assert non_build.reason_class is None


def test_freeze_guard_takes_precedence_over_disk_critical_for_builds():
    decision = evaluate(health(freeze_guard_held=True, disk_free_bytes=GIB), cfg(), is_build=True)
    assert decision.admit is False
    assert decision.reason_class == "freeze-guard"


def test_disk_critical_refuses_builds_not_non_builds_with_numbers():
    low = health(disk_free_bytes=5 * GIB)
    build = evaluate(low, cfg(), is_build=True)
    assert build.admit is False
    assert build.throttle is False
    assert build.reason_class == "disk-critical"
    assert "disk_free_gib=5.00" in build.detail
    assert f"disk_free_bytes={5 * GIB}" in build.detail

    non_build = evaluate(low, cfg(), is_build=False)
    assert non_build.admit is True
    assert non_build.reason_class is None
    # Critical sits inside the warn band, so the pass is throttled.
    assert non_build.throttle is True


def test_disk_at_threshold_trips_at_or_below_like_rust():
    at_critical = evaluate(health(disk_free_bytes=10 * GIB), cfg(), is_build=True)
    assert at_critical.reason_class == "disk-critical"
    at_warn = evaluate(health(disk_free_bytes=20 * GIB), cfg(), is_build=True)
    assert at_warn.reason_class == "disk-warn"
    above_warn = evaluate(health(disk_free_bytes=20 * GIB + 1), cfg(), is_build=True)
    assert above_warn.admit is True and above_warn.throttle is False


def test_disk_warn_refuses_builds_and_throttles_non_builds():
    warn = health(disk_free_bytes=15 * GIB)
    build = evaluate(warn, cfg(), is_build=True)
    assert build.admit is False
    assert build.reason_class == "disk-warn"
    assert "disk_free_gib=15.00" in build.detail

    non_build = evaluate(warn, cfg(), is_build=False)
    assert non_build.admit is True
    assert non_build.throttle is True
    assert non_build.reason_class is None
    assert "throttle=true" in non_build.detail


def test_swap_load_refuses_everything_with_numbers():
    loaded = health(swap_used_bytes=512 * MIB, load1=9.0, cores=4)
    for is_build in (True, False):
        decision = evaluate(loaded, cfg(), is_build=is_build)
        assert decision.admit is False
        assert decision.reason_class == "swap-load"
        assert "swap_used_mb=512.00" in decision.detail
        assert "load1=9.00" in decision.detail
        assert "cores=4" in decision.detail
        assert "load_per_core=2.25" in decision.detail


def test_swap_without_load_or_load_without_swap_admits():
    assert evaluate(health(swap_used_bytes=512 * MIB, load1=4.0), cfg(), is_build=True).admit is True
    assert evaluate(health(swap_used_bytes=0, load1=99.0), cfg(), is_build=True).admit is True


def test_swap_load_takes_precedence_over_disk_warn_for_builds():
    both = health(disk_free_bytes=15 * GIB, swap_used_bytes=MIB, load1=8.0, cores=2)
    assert evaluate(both, cfg(), is_build=True).reason_class == "swap-load"


def test_custom_thresholds_come_from_config():
    custom = cfg(disk_critical_bytes=2 * GIB, disk_warn_bytes=4 * GIB)
    assert evaluate(health(disk_free_bytes=3 * GIB), custom, is_build=True).reason_class == "disk-warn"
    assert evaluate(health(disk_free_bytes=3 * GIB), cfg(), is_build=True).reason_class == "disk-critical"


# -- throttle -----------------------------------------------------------------


def test_throttle_only_halves_parallelism_and_never_below_one():
    warn = health(disk_free_bytes=15 * GIB)
    assert throttle_divisor(warn, cfg()) == 2
    assert apply_throttle(8, warn, cfg()) == 4
    assert apply_throttle(1, warn, cfg()) == 1

    healthy = health()
    assert throttle_divisor(healthy, cfg()) == 1
    assert apply_throttle(8, healthy, cfg()) == 8


# -- queue depth ----------------------------------------------------------------


def test_queue_depth_by_reason_counts_refusals_by_class():
    config = cfg()
    decisions = [
        evaluate(health(disk_free_bytes=5 * GIB), config, is_build=True),
        evaluate(health(freeze_guard_held=True), config, is_build=True),
        evaluate(health(freeze_guard_held=True, disk_free_bytes=80 * GIB), config, is_build=True),
        evaluate(health(swap_used_bytes=MIB, load1=8.0, cores=2), config, is_build=False),
        evaluate(health(), config, is_build=True),  # admitted: not queued
        evaluate(health(disk_free_bytes=15 * GIB), config, is_build=False),  # throttled admit
    ]
    assert queue_depth_by_reason(decisions) == {
        "disk-critical": 1,
        "freeze-guard": 2,
        "swap-load": 1,
    }
    assert queue_depth_by_reason([]) == {}


def test_queue_depth_by_reason_parses_rust_style_reason_strings():
    reasons = [
        "host-health:disk-warn:free_bytes=1:free_pct=1.0:warn_bytes=2",
        "host-health:disk-warn:free_bytes=1:free_pct=1.0:warn_bytes=2",
        "host-health:swap-load:swap_used_kib=1:load_1min=9.00:cpus=2",
        "some-other-skip",
    ]
    assert queue_depth_by_reason(reasons) == {"disk-warn": 2, "swap-load": 1}


# -- config from_env ------------------------------------------------------------


def test_config_defaults_match_rust_constants():
    config = AdmissionConfig()
    assert config.disk_critical_bytes == 10 * GIB
    assert config.disk_warn_bytes == 20 * GIB
    assert config.freeze_guard_path == "/var/lib/cargo-freeze-guard/stopped.txt"


def test_config_from_env_valid_float_gib(monkeypatch):
    monkeypatch.setenv("SWARM_HOST_DISK_CRITICAL_GIB", "2.5")
    monkeypatch.setenv("SWARM_HOST_DISK_WARN_GIB", "7")
    config = AdmissionConfig.from_env()
    assert config.disk_critical_bytes == int(2.5 * GIB)
    assert config.disk_warn_bytes == 7 * GIB
    assert config.freeze_guard_path == AdmissionConfig().freeze_guard_path


def test_config_from_env_invalid_falls_back_per_field(monkeypatch):
    monkeypatch.setenv("SWARM_HOST_DISK_CRITICAL_GIB", "not-a-number")
    monkeypatch.setenv("SWARM_HOST_DISK_WARN_GIB", "3.5")
    config = AdmissionConfig.from_env()
    assert config.disk_critical_bytes == 10 * GIB
    assert config.disk_warn_bytes == int(3.5 * GIB)

    monkeypatch.setenv("SWARM_HOST_DISK_CRITICAL_GIB", "nan")
    monkeypatch.setenv("SWARM_HOST_DISK_WARN_GIB", "-4")
    config = AdmissionConfig.from_env()
    assert config.disk_critical_bytes == 10 * GIB
    assert config.disk_warn_bytes == 20 * GIB


def test_config_from_env_missing_uses_defaults(monkeypatch):
    monkeypatch.delenv("SWARM_HOST_DISK_CRITICAL_GIB", raising=False)
    monkeypatch.delenv("SWARM_HOST_DISK_WARN_GIB", raising=False)
    assert AdmissionConfig.from_env() == AdmissionConfig()


def _break_probe_sources(monkeypatch, tmp_path):
    def raising_disk_usage(_root):
        raise OSError("no disk")

    def raising_loadavg():
        raise OSError("no loadavg")

    monkeypatch.setattr(host_admission.shutil, "disk_usage", raising_disk_usage)
    monkeypatch.setattr(host_admission.os, "getloadavg", raising_loadavg)
    monkeypatch.setattr(host_admission.os, "cpu_count", lambda: None)
    monkeypatch.setattr(host_admission, "MEMINFO_PATH", str(tmp_path / "missing-meminfo"))


def test_probe_fail_open_on_missing_proc_and_broken_sources(monkeypatch, tmp_path):
    _break_probe_sources(monkeypatch, tmp_path)
    config = AdmissionConfig(freeze_guard_path=str(tmp_path / "missing-stopped.txt"))

    snapshot = probe_host(config, root="/definitely/missing")

    assert snapshot.disk_total_bytes == 0
    assert snapshot.disk_free_bytes == 0
    assert snapshot.swap_used_bytes == 0
    assert snapshot.load1 == 0.0
    assert snapshot.cores == 1
    assert snapshot.freeze_guard_held is False
    # Unknown disk is fail-open: the snapshot admits instead of
    # masquerading as a full disk.
    assert evaluate(snapshot, config, is_build=True).admit is True


def test_probe_reads_fixture_sources(monkeypatch, tmp_path):
    meminfo_path = tmp_path / "meminfo"
    meminfo_path.write_text(MEMINFO, encoding="utf-8")
    freeze_path = tmp_path / "stopped.txt"
    freeze_path.write_text("1234\n", encoding="utf-8")

    monkeypatch.setattr(host_admission, "MEMINFO_PATH", str(meminfo_path))
    monkeypatch.setattr(host_admission.shutil, "disk_usage", lambda _root: _DiskUsage(100 * GIB, 40 * GIB, 60 * GIB))
    monkeypatch.setattr(host_admission.os, "getloadavg", lambda: (9.5, 4.25, 1.0))
    monkeypatch.setattr(host_admission.os, "cpu_count", lambda: 8)

    snapshot = probe_host(AdmissionConfig(freeze_guard_path=str(freeze_path)), root="/")

    assert snapshot.disk_total_bytes == 100 * GIB
    assert snapshot.disk_free_bytes == 60 * GIB
    assert snapshot.swap_used_bytes == 1024 * MIB
    assert snapshot.load1 == 9.5
    assert snapshot.cores == 8
    assert snapshot.freeze_guard_held is True


class _DiskUsage:
    def __init__(self, total, used, free):
        self.total, self.used, self.free = total, used, free


def test_probe_freeze_guard_whitespace_only_is_not_held(monkeypatch, tmp_path):
    _break_probe_sources(monkeypatch, tmp_path)
    freeze_path = tmp_path / "stopped.txt"
    freeze_path.write_text("  \n\t\n", encoding="utf-8")
    snapshot = probe_host(AdmissionConfig(freeze_guard_path=str(freeze_path)))
    assert snapshot.freeze_guard_held is False

    freeze_path.write_text("", encoding="utf-8")
    snapshot = probe_host(AdmissionConfig(freeze_guard_path=""))
    assert snapshot.freeze_guard_held is False


def test_decision_shape_is_the_frozen_dataclass():
    decision = AdmissionDecision(admit=True, throttle=False, reason_class=None, detail="x")
    assert (decision.admit, decision.throttle, decision.reason_class, decision.detail) == (
        True,
        False,
        None,
        "x",
    )


@pytest.mark.parametrize("is_build", [True, False])
def test_unknown_disk_never_refuses_on_disk_rules(is_build):
    unknown = health(disk_free_bytes=0, disk_total_bytes=0)
    decision = evaluate(unknown, cfg(), is_build=is_build)
    assert decision.admit is True
    assert decision.throttle is False
