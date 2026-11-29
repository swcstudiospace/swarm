//! Host-health probe for the Resource Governor.
//!
//! The governor owns every capacity signal that can refuse work (token budgets,
//! rate limits, concurrency caps). The health of the host itself — root-disk
//! free space, swap pressure, 1-minute load against core count, and the
//! cargo-freeze-guard state file — is one more such signal, so the probe lives
//! here. It only **measures**: the admission decision lives in
//! `gsd-sched-core::admission`, which stays std-only and takes the plain
//! [`HostHealthSnapshot`] shape (mirrored there field for field) as input.
//!
//! Probe-then-verify discipline: every constructor that tests use takes fixture
//! text (`/proc/meminfo`, `/proc/loadavg`, `df -B1 /` output) and returns the
//! same snapshot the live probe would, so tests assert on parsed numbers, not
//! on the host they happen to run on.

use std::io::Read;
use std::path::Path;

/// Bytes in one GiB. Threshold defaults are expressed through this, never as
/// bare literals at the call site.
pub const BYTES_PER_GIB: u64 = 1024 * 1024 * 1024;

/// Default refusal threshold: below this much free root-disk space, nothing
/// that builds is admitted. Overridable per [`HostHealthConfig`].
pub const DEFAULT_DISK_CRITICAL_FREE_BYTES: u64 = 10 * BYTES_PER_GIB;

/// Default throttle threshold: below this much free root-disk space, only
/// non-build work is admitted and pool concurrency is halved. Overridable per
/// [`HostHealthConfig`].
pub const DEFAULT_DISK_WARN_FREE_BYTES: u64 = 20 * BYTES_PER_GIB;

/// Where the cargo-freeze-guard leaves its state. A non-empty file means builds
/// are currently held (SIGSTOP below 10GiB, resume above 20GiB). Read only when
/// probing; a missing or unreadable file means "not held".
pub const DEFAULT_FREEZE_GUARD_STATE_PATH: &str = "/var/lib/cargo-freeze-guard/stopped.txt";

/// How many bytes of the freeze-guard state file are read. The file holds a
/// PID list; anything beyond this cap cannot change the verdict.
pub const FREEZE_GUARD_READ_CAP_BYTES: u64 = 4096;

/// Thresholds of the host-health gate. Thresholds are config, never constants:
/// every limit the probe or the admission rule enforces comes from here.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HostHealthConfig {
    /// Free root-disk bytes below which nothing that builds is admitted.
    pub disk_critical_free_bytes: u64,
    /// Free root-disk bytes below which only non-build work is admitted and
    /// pool concurrency is halved. Must be at least the critical threshold.
    pub disk_warn_free_bytes: u64,
    /// Freeze-guard state file path. Empty disables the freeze-guard check.
    pub freeze_guard_state_path: String,
}

impl Default for HostHealthConfig {
    fn default() -> Self {
        Self {
            disk_critical_free_bytes: DEFAULT_DISK_CRITICAL_FREE_BYTES,
            disk_warn_free_bytes: DEFAULT_DISK_WARN_FREE_BYTES,
            freeze_guard_state_path: DEFAULT_FREEZE_GUARD_STATE_PATH.to_string(),
        }
    }
}

impl HostHealthConfig {
    /// Checks the config: the warn threshold must cover the critical one.
    ///
    /// # Errors
    ///
    /// Returns a description when `disk_warn_free_bytes` is below
    /// `disk_critical_free_bytes`.
    pub fn validate(&self) -> Result<(), String> {
        if self.disk_warn_free_bytes < self.disk_critical_free_bytes {
            return Err(format!(
                "disk_warn_free_bytes ({}) must be at least disk_critical_free_bytes ({})",
                self.disk_warn_free_bytes, self.disk_critical_free_bytes
            ));
        }
        Ok(())
    }
}

/// One host-health measurement: root-disk space, swap pressure, 1-minute load
/// against core count, and the freeze-guard hold flag.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct HostHealthSnapshot {
    /// Root filesystem size in bytes (`df -B1 /`).
    pub root_total_bytes: u64,
    /// Root filesystem available bytes (`df -B1 /`).
    pub root_free_bytes: u64,
    /// `100 * free / total`, or `0.0` when the total is unknown.
    pub root_free_pct: f64,
    /// `SwapTotal` in KiB (`/proc/meminfo`).
    pub swap_total_kib: u64,
    /// `SwapFree` in KiB (`/proc/meminfo`).
    pub swap_free_kib: u64,
    /// First field of `/proc/loadavg`.
    pub load_1min: f64,
    /// Logical cores the load is weighed against.
    pub num_cpus: u32,
    /// `true` when the freeze-guard state file is non-empty: builds are held.
    pub freeze_guard_stopped: bool,
}

impl HostHealthSnapshot {
    /// Builds a snapshot from measured parts, deriving the free percentage.
    /// This is the fixture entry point: tests pass parsed `/proc` + `df` text
    /// through the [`parse_meminfo`], [`parse_loadavg_1min`] and
    /// [`parse_df_b1_root`] helpers and build the snapshot here, exactly as
    /// [`probe_live`] does.
    pub fn from_parts(
        root_total_bytes: u64,
        root_free_bytes: u64,
        swap_total_kib: u64,
        swap_free_kib: u64,
        load_1min: f64,
        num_cpus: u32,
        freeze_guard_stopped: bool,
    ) -> Self {
        let root_free_pct = if root_total_bytes == 0 {
            0.0
        } else {
            100.0 * root_free_bytes as f64 / root_total_bytes as f64
        };
        Self {
            root_total_bytes,
            root_free_bytes,
            root_free_pct,
            swap_total_kib,
            swap_free_kib,
            load_1min,
            num_cpus,
            freeze_guard_stopped,
        }
    }

    /// Swap in use, in KiB, saturating when the kernel reports odd counters.
    pub fn swap_used_kib(&self) -> u64 {
        self.swap_total_kib.saturating_sub(self.swap_free_kib)
    }

    /// Swap pressure counts only when swap exists and some of it is in use.
    pub fn swap_active(&self) -> bool {
        self.swap_total_kib > 0 && self.swap_used_kib() > 0
    }

    /// 1-minute load per logical core. Zero cores (unknown) count as one so
    /// the ratio stays finite.
    pub fn load_per_core(&self) -> f64 {
        self.load_1min / f64::from(self.num_cpus.max(1))
    }

    /// `true` when the 1-minute load exceeds the core count while swap is
    /// active: the queue-everything condition.
    pub fn load_saturated(&self) -> bool {
        self.swap_active() && self.load_1min > f64::from(self.num_cpus.max(1))
    }

    /// `true` when free root-disk space is below the critical threshold.
    pub fn disk_critical(&self, config: &HostHealthConfig) -> bool {
        self.root_free_bytes < config.disk_critical_free_bytes
    }

    /// `true` when free root-disk space is below the warn threshold (which
    /// covers the critical range).
    pub fn disk_warn(&self, config: &HostHealthConfig) -> bool {
        self.root_free_bytes < config.disk_warn_free_bytes
    }

    /// One status line with every measured number: the status report and the
    /// refusal log share it so both always carry the numbers.
    pub fn status_line(&self, config: &HostHealthConfig) -> String {
        format!(
            "host-health: free_bytes={} free_pct={:.1} critical_bytes={} warn_bytes={} swap_used_kib={} load_1min={:.2} cpus={} frozen={}",
            self.root_free_bytes,
            self.root_free_pct,
            config.disk_critical_free_bytes,
            config.disk_warn_free_bytes,
            self.swap_used_kib(),
            self.load_1min,
            self.num_cpus,
            self.freeze_guard_stopped,
        )
    }
}

/// The swap counters parsed from `/proc/meminfo` text. Missing entries read as
/// zero (unknown), never as an error: the probe must not fail.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct MemInfo {
    /// `MemTotal` in KiB.
    pub mem_total_kib: u64,
    /// `SwapTotal` in KiB.
    pub swap_total_kib: u64,
    /// `SwapFree` in KiB.
    pub swap_free_kib: u64,
}

fn parse_kib_line(line: &str) -> Option<u64> {
    let mut parts = line.split_whitespace();
    parts.next()?;
    parts.next()?.parse::<u64>().ok()
}

/// Parses `/proc/meminfo` text for the memory and swap counters. Unknown or
/// malformed entries read as zero.
pub fn parse_meminfo(text: &str) -> MemInfo {
    let mut out = MemInfo::default();
    for line in text.lines() {
        if line.starts_with("MemTotal:") {
            out.mem_total_kib = parse_kib_line(line).unwrap_or(0);
        } else if line.starts_with("SwapTotal:") {
            out.swap_total_kib = parse_kib_line(line).unwrap_or(0);
        } else if line.starts_with("SwapFree:") {
            out.swap_free_kib = parse_kib_line(line).unwrap_or(0);
        }
    }
    out
}

/// Parses the 1-minute load from `/proc/loadavg` text: the first whitespace
/// field. Unparseable text reads as `0.0`.
pub fn parse_loadavg_1min(text: &str) -> f64 {
    text.split_whitespace()
        .next()
        .and_then(|first| first.parse::<f64>().ok())
        .unwrap_or(0.0)
}

/// Parses `df -B1 /` output for the root filesystem: the first data line whose
/// final column is exactly `/`, read from the right as
/// `size used avail use% mount`. Returns `(total_bytes, avail_bytes)`, or
/// `None` when no root line parses.
pub fn parse_df_b1_root(text: &str) -> Option<(u64, u64)> {
    for line in text.lines().skip(1) {
        let cols: Vec<&str> = line.split_whitespace().collect();
        if cols.len() < 6 || cols[cols.len() - 1] != "/" {
            continue;
        }
        let n = cols.len();
        let total = cols[n - 5].parse::<u64>().ok()?;
        let avail = cols[n - 3].parse::<u64>().ok()?;
        return Some((total, avail));
    }
    None
}

/// Reads the freeze-guard state file, cheaply: at most
/// [`FREEZE_GUARD_READ_CAP_BYTES`] bytes, and any read failure means "not
/// held". Non-empty (past whitespace) means builds are currently held.
pub fn read_freeze_guard_stopped(path: &Path) -> bool {
    let file = match std::fs::File::open(path) {
        Ok(file) => file,
        Err(_) => return false,
    };
    let mut buf = Vec::new();
    let mut capped = file.take(FREEZE_GUARD_READ_CAP_BYTES);
    if capped.read_to_end(&mut buf).is_err() {
        return false;
    }
    buf.iter().any(|b| !b.is_ascii_whitespace())
}

/// Probes the live host: `/proc/meminfo`, `/proc/loadavg`, `df -B1 /`,
/// logical core count, and the freeze-guard state file. The probe never fails:
/// whatever cannot be read stays zero/false, and the snapshot says so.
pub fn probe_live(config: &HostHealthConfig) -> HostHealthSnapshot {
    let meminfo = std::fs::read_to_string("/proc/meminfo").unwrap_or_default();
    let mem = parse_meminfo(&meminfo);
    let loadavg = std::fs::read_to_string("/proc/loadavg").unwrap_or_default();
    let load_1min = parse_loadavg_1min(&loadavg);
    let num_cpus = std::thread::available_parallelism()
        .map(|n| n.get() as u32)
        .unwrap_or(1)
        .max(1);
    let (root_total_bytes, root_free_bytes) = df_b1_root_live().unwrap_or((0, 0));
    let freeze_guard_stopped = if config.freeze_guard_state_path.is_empty() {
        false
    } else {
        read_freeze_guard_stopped(Path::new(&config.freeze_guard_state_path))
    };
    HostHealthSnapshot::from_parts(
        root_total_bytes,
        root_free_bytes,
        mem.swap_total_kib,
        mem.swap_free_kib,
        load_1min,
        num_cpus,
        freeze_guard_stopped,
    )
}

fn df_b1_root_live() -> Option<(u64, u64)> {
    let out = std::process::Command::new("df")
        .args(["-B1", "/"])
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let text = String::from_utf8(out.stdout).ok()?;
    parse_df_b1_root(&text)
}

#[cfg(test)]
mod tests {
    use super::*;

    const MEMINFO_FIXTURE: &str = "\
MemTotal:        4024548 kB
MemFree:          512336 kB
MemAvailable:    1024000 kB
SwapTotal:       2097148 kB
SwapFree:         1048574 kB
";

    const LOADAVG_FIXTURE: &str = "9.25 4.10 2.05 3/512 12345\n";

    const DF_FIXTURE: &str = "\
Filesystem     1B-blocks       Used  Available Use% Mounted on
/dev/vda1      41234567890 35000000000  5368709120  87% /
";

    #[test]
    fn parsers_read_fixture_proc_and_df_text() {
        let mem = parse_meminfo(MEMINFO_FIXTURE);
        assert_eq!(mem.mem_total_kib, 4_024_548);
        assert_eq!(mem.swap_total_kib, 2_097_148);
        assert_eq!(mem.swap_free_kib, 1_048_574);
        assert_eq!(parse_loadavg_1min(LOADAVG_FIXTURE), 9.25);
        let (total, avail) = parse_df_b1_root(DF_FIXTURE).expect("root line parses");
        assert_eq!(total, 41_234_567_890);
        assert_eq!(avail, 5_368_709_120);
    }

    #[test]
    fn malformed_fixture_text_reads_as_unknown_not_error() {
        let mem = parse_meminfo("garbage\nSwapTotal: lots kB\n");
        assert_eq!(mem, MemInfo::default());
        assert_eq!(parse_loadavg_1min(""), 0.0);
        assert_eq!(parse_loadavg_1min("nope nope"), 0.0);
        assert!(parse_df_b1_root("Filesystem 1B-blocks\n").is_none());
        assert!(parse_df_b1_root("").is_none());
    }

    #[test]
    fn snapshot_derives_swap_load_and_disk_states() {
        let snap = HostHealthSnapshot::from_parts(
            41_234_567_890,
            5_368_709_120,
            2_097_148,
            1_048_574,
            9.25,
            8,
            false,
        );
        assert_eq!(snap.swap_used_kib(), 1_048_574);
        assert!(snap.swap_active());
        assert!(snap.load_saturated());
        assert!((snap.load_per_core() - 9.25 / 8.0).abs() < 1e-9);
        let config = HostHealthConfig::default();
        assert!(snap.disk_critical(&config));
        assert!(snap.disk_warn(&config));
    }

    #[test]
    fn thresholds_are_config_not_constants() {
        let snap =
            HostHealthSnapshot::from_parts(41_234_567_890, 5_368_709_120, 0, 0, 0.5, 8, false);
        assert!(snap.disk_critical(&HostHealthConfig::default()));
        let relaxed = HostHealthConfig {
            disk_critical_free_bytes: BYTES_PER_GIB,
            disk_warn_free_bytes: 2 * BYTES_PER_GIB,
            freeze_guard_state_path: String::new(),
        };
        relaxed.validate().expect("relaxed config is valid");
        assert!(!snap.disk_critical(&relaxed));
        assert!(!snap.disk_warn(&relaxed));
    }

    #[test]
    fn config_rejects_warn_below_critical() {
        let bad = HostHealthConfig {
            disk_critical_free_bytes: 20 * BYTES_PER_GIB,
            disk_warn_free_bytes: 10 * BYTES_PER_GIB,
            freeze_guard_state_path: String::new(),
        };
        assert!(bad.validate().is_err());
    }

    #[test]
    fn freeze_guard_file_marks_builds_held() {
        let dir = tempfile::tempdir().expect("tempdir");
        let path = dir.path().join("stopped.txt");
        assert!(!read_freeze_guard_stopped(&path));
        std::fs::write(&path, "").expect("write empty");
        assert!(!read_freeze_guard_stopped(&path));
        std::fs::write(&path, "12345\n").expect("write pid");
        assert!(read_freeze_guard_stopped(&path));
    }

    #[test]
    fn status_line_carries_every_measured_number() {
        let snap = HostHealthSnapshot::from_parts(
            41_234_567_890,
            5_368_709_120,
            2_097_148,
            1_048_574,
            9.25,
            8,
            false,
        );
        let line = snap.status_line(&HostHealthConfig::default());
        for needle in ["5368709120", "1048574", "9.25", "cpus=8", "frozen=false"] {
            assert!(line.contains(needle), "status line lacks {needle}: {line}");
        }
    }

    #[test]
    fn metrics_and_status_expose_the_probe() {
        use crate::{Governor, GovernorConfig};

        let gov = Governor::new(GovernorConfig::default());
        assert!(
            gov.host_health_status().contains("no probe recorded"),
            "status before any probe: {}",
            gov.host_health_status()
        );
        let snap = HostHealthSnapshot::from_parts(
            41_234_567_890,
            5_368_709_120,
            2_097_148,
            1_048_574,
            9.25,
            8,
            false,
        );
        gov.record_host_snapshot(snap);
        assert_eq!(gov.metrics().host_probes(), 1);
        assert_eq!(gov.last_host_snapshot(), Some(snap));
        let status = gov.host_health_status();
        for needle in ["probes=1", "refusals=0", "5368709120", "1048574"] {
            assert!(status.contains(needle), "status lacks {needle}: {status}");
        }
        gov.note_host_refusal("disk-critical", &snap);
        assert_eq!(gov.metrics().host_refusals(), 1);
        assert!(gov.host_health_status().contains("refusals=1"));
    }

    #[test]
    fn governor_rejects_a_config_with_warn_below_critical() {
        use crate::{Governor, GovernorConfig};

        let gov = Governor::new(GovernorConfig::default());
        let bad = HostHealthConfig {
            disk_critical_free_bytes: 20 * BYTES_PER_GIB,
            disk_warn_free_bytes: 10 * BYTES_PER_GIB,
            freeze_guard_state_path: String::new(),
        };
        assert!(gov.set_host_health_config(bad).is_err());
    }
}
