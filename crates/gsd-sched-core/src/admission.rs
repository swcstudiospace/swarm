//! Host-health admission gate of the scheduler (Phase 14.4, unit S2.3a).
//!
//! The governor (`gsd-governor::host_health`) **measures** the host: root-disk
//! free space, swap pressure, 1-minute load against core count, and the
//! cargo-freeze-guard hold flag. This module **decides**, and it is the only
//! place that does: [`evaluate`] runs before a work unit is offered, i.e.
//! before the selection calls any port for that task.
//!
//! # Rules (thresholds are [`AdmissionConfig`], never constants)
//!
//! - Disk free below `disk_critical_free_bytes` (default 10GiB): admit nothing
//!   that builds.
//! - Disk free below `disk_warn_free_bytes` (default 20GiB): only non-build
//!   work is admitted, and the pass parallelism is halved
//!   ([`apply_throttle`]).
//! - Swap active and 1-minute load above the core count: queue everything.
//! - Freeze-guard state file non-empty: builds are held, like disk-critical.
//!
//! # Queue semantics
//!
//! A refused unit stays `QUEUED`: the selection records a `host-health:*`
//! skip reason (which always embeds the measured numbers) and moves on
//! **without consuming a slot and without calling any port** — no `agent_for`,
//! no `claims_for`, no `lease` (the lease is untouched), no `block` (the task
//! is never failed, and no attempt history is incremented: selection keeps no
//! such history, and the refusal returns before anything that feeds it).
//! [`queue_depth_by_reason`] groups the skips for the status report, and
//! recovery needs no extra step: the next pass re-evaluates a fresh snapshot,
//! so a healthy host re-offers the refused unit while leased units stay out
//! of `begin_pass` exactly as before.
//!
//! The [`HostSnapshot`] mirrors `gsd-governor::host_health::HostHealthSnapshot`
//! field for field (this crate is std-only and takes no dependency on the
//! governor); the host copies the fields across.

use std::collections::BTreeMap;

use crate::ports::{SchedCode, SchedError, SkippedTask};

/// Bytes in one GiB. Threshold defaults are expressed through this.
pub const BYTES_PER_GIB: u64 = 1024 * 1024 * 1024;

/// Default refusal threshold: below this much free root-disk space, nothing
/// that builds is admitted. Overridable per [`AdmissionConfig`].
pub const DEFAULT_DISK_CRITICAL_FREE_BYTES: u64 = 10 * BYTES_PER_GIB;

/// Default throttle threshold: below this much free root-disk space, only
/// non-build work is admitted and pool concurrency is halved. Overridable per
/// [`AdmissionConfig`].
pub const DEFAULT_DISK_WARN_FREE_BYTES: u64 = 20 * BYTES_PER_GIB;

/// Reason class of a disk-critical refusal.
pub const CLASS_DISK_CRITICAL: &str = "disk-critical";
/// Reason class of a disk-warn refusal.
pub const CLASS_DISK_WARN: &str = "disk-warn";
/// Reason class of a swap-plus-load refusal.
pub const CLASS_SWAP_LOAD: &str = "swap-load";
/// Reason class of a freeze-guard refusal.
pub const CLASS_FREEZE_GUARD: &str = "freeze-guard";

/// Thresholds of the host-health admission gate. Thresholds are config, never
/// constants: every limit [`evaluate`] enforces comes from here.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AdmissionConfig {
    /// Free root-disk bytes below which nothing that builds is admitted.
    pub disk_critical_free_bytes: u64,
    /// Free root-disk bytes below which only non-build work is admitted and
    /// pool concurrency is halved. Must be at least the critical threshold.
    pub disk_warn_free_bytes: u64,
}

impl Default for AdmissionConfig {
    fn default() -> Self {
        Self {
            disk_critical_free_bytes: DEFAULT_DISK_CRITICAL_FREE_BYTES,
            disk_warn_free_bytes: DEFAULT_DISK_WARN_FREE_BYTES,
        }
    }
}

impl AdmissionConfig {
    /// Checks the config: the warn threshold must cover the critical one.
    ///
    /// # Errors
    ///
    /// Returns [`SchedCode::Input`] when `disk_warn_free_bytes` is below
    /// `disk_critical_free_bytes`.
    pub fn validate(&self) -> Result<(), SchedError> {
        if self.disk_warn_free_bytes < self.disk_critical_free_bytes {
            return Err(SchedError::new(
                SchedCode::Input,
                format!(
                    "disk_warn_free_bytes must be >= disk_critical_free_bytes ({} < {})",
                    self.disk_warn_free_bytes, self.disk_critical_free_bytes
                ),
            ));
        }
        Ok(())
    }
}
/// Canonical at-the-line boundary shared by the admission gate and the P3
/// build ceiling (`gsd-scheduler::build_ceiling::level_for`): a disk band
/// trips when free space is at *or below* its threshold. Both gates
/// delegate here so the warn and refuse lines agree exactly (previously the
/// ceiling tripped at `<=` while this gate used `<`, diverging by one byte
/// at the line).
#[inline]
pub fn trips_at_or_below(free_bytes: u64, threshold_bytes: u64) -> bool {
    free_bytes <= threshold_bytes
}

/// Canonical disk-pressure band over one free-space reading, shared by the
/// admission gate and the P3 build ceiling. Trips at `<=` (at the line).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DiskBand {
    /// Above warn: admit normally.
    Normal,
    /// At/below warn: warn path (advisory + halved parallelism).
    Warn,
    /// At/below critical/refuse: refuse path armed.
    Critical,
}

/// Classifies one free-space reading into its [`DiskBand`]: critical first
/// (it is covered by the warn range), then warn, else normal.
pub fn disk_band_for(free_bytes: u64, warn_free_bytes: u64, critical_free_bytes: u64) -> DiskBand {
    if trips_at_or_below(free_bytes, critical_free_bytes) {
        DiskBand::Critical
    } else if trips_at_or_below(free_bytes, warn_free_bytes) {
        DiskBand::Warn
    } else {
        DiskBand::Normal
    }
}

/// One host-health measurement, as the governor probe reported it. Mirrors
/// `gsd-governor::host_health::HostHealthSnapshot` field for field; the host
/// copies the fields across.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct HostSnapshot {
    /// Root filesystem size in bytes.
    pub root_total_bytes: u64,
    /// Root filesystem available bytes.
    pub root_free_bytes: u64,
    /// `100 * free / total`, or `0.0` when the total is unknown.
    pub root_free_pct: f64,
    /// `SwapTotal` in KiB.
    pub swap_total_kib: u64,
    /// `SwapFree` in KiB.
    pub swap_free_kib: u64,
    /// 1-minute load average.
    pub load_1min: f64,
    /// Logical cores the load is weighed against.
    pub num_cpus: u32,
    /// `true` when the freeze-guard state file is non-empty: builds are held.
    pub freeze_guard_stopped: bool,
}

impl HostSnapshot {
    /// A healthy host: ample disk, no swap, idle load. Tests start from here
    /// and degrade one signal at a time.
    pub fn healthy() -> Self {
        Self {
            root_total_bytes: 100 * BYTES_PER_GIB,
            root_free_bytes: 60 * BYTES_PER_GIB,
            root_free_pct: 60.0,
            swap_total_kib: 0,
            swap_free_kib: 0,
            load_1min: 0.5,
            num_cpus: 8,
            freeze_guard_stopped: false,
        }
    }

    /// Swap in use, in KiB, saturating when the counters disagree.
    pub fn swap_used_kib(&self) -> u64 {
        self.swap_total_kib.saturating_sub(self.swap_free_kib)
    }

    /// Swap pressure counts only when swap exists and some of it is in use.
    pub fn swap_active(&self) -> bool {
        self.swap_total_kib > 0 && self.swap_used_kib() > 0
    }

    /// `true` when the 1-minute load exceeds the core count while swap is
    /// active: the queue-everything condition.
    pub fn load_saturated(&self) -> bool {
        self.swap_active() && self.load_1min > f64::from(self.num_cpus.max(1))
    }
}

/// One admission refusal: the reason class for grouping and the full reason
/// for the skip line, which always embeds the measured numbers.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AdmissionRefusal {
    /// One of the `CLASS_*` constants, for [`queue_depth_by_reason`].
    pub class: &'static str,
    /// The `host-health:<class>:...` skip reason with the measured numbers.
    pub reason: String,
}

/// The inputs of one admission check: the fresh probe, the thresholds, and
/// how the host classes a task id as build work.
pub struct AdmissionGate<'a> {
    /// The fresh host-health probe of this pass.
    pub snapshot: &'a HostSnapshot,
    /// The thresholds in force.
    pub config: &'a AdmissionConfig,
    /// Classes a task id as build work (`true`) or not. The host owns this:
    /// typically the capability or agent the task would run as.
    pub is_build: &'a dyn Fn(&str) -> bool,
}

/// Evaluates the gate for one work unit: `None` admits it, `Some` queues it
/// with a reason that embeds the measured numbers. Builds are refused first
/// by freeze-guard hold, then by disk-critical, then everything is queued by
/// swap-plus-load, then builds are refused by disk-warn.
pub fn evaluate(
    snapshot: &HostSnapshot,
    config: &AdmissionConfig,
    is_build: bool,
) -> Option<AdmissionRefusal> {
    if is_build && snapshot.freeze_guard_stopped {
        return Some(AdmissionRefusal {
            class: CLASS_FREEZE_GUARD,
            reason: format!(
                "host-health:{CLASS_FREEZE_GUARD}:builds_held=true:free_bytes={}:free_pct={:.1}",
                snapshot.root_free_bytes, snapshot.root_free_pct,
            ),
        });
    }
    if is_build && trips_at_or_below(snapshot.root_free_bytes, config.disk_critical_free_bytes) {
        return Some(AdmissionRefusal {
            class: CLASS_DISK_CRITICAL,
            reason: format!(
                "host-health:{CLASS_DISK_CRITICAL}:free_bytes={}:free_pct={:.1}:critical_bytes={}",
                snapshot.root_free_bytes, snapshot.root_free_pct, config.disk_critical_free_bytes,
            ),
        });
    }
    if snapshot.load_saturated() {
        return Some(AdmissionRefusal {
            class: CLASS_SWAP_LOAD,
            reason: format!(
                "host-health:{CLASS_SWAP_LOAD}:swap_used_kib={}:load_1min={:.2}:cpus={}",
                snapshot.swap_used_kib(),
                snapshot.load_1min,
                snapshot.num_cpus,
            ),
        });
    }
    // P3 build ceiling (Phase A, warn-only — N3 §4, N6 §3): the warn refusal
    // above stays the enforcement point. `gsd-scheduler/build_ceiling.rs`
    // only adds an LRU eviction *advisory* + halved parallelism here; its
    // refuse-at-10 path ships behind `EnforcementMode::WarnOnly` (off).
    if is_build && trips_at_or_below(snapshot.root_free_bytes, config.disk_warn_free_bytes) {
        return Some(AdmissionRefusal {
            class: CLASS_DISK_WARN,
            reason: format!(
                "host-health:{CLASS_DISK_WARN}:free_bytes={}:free_pct={:.1}:warn_bytes={}",
                snapshot.root_free_bytes, snapshot.root_free_pct, config.disk_warn_free_bytes,
            ),
        });
    }
    None
}

/// The concurrency divisor of a pass: 2 while free disk is at/below the warn
/// threshold (which covers the critical range), else 1. Delegates to the
/// canonical [`disk_band_for`] helper shared with the P3 build ceiling.
pub fn throttle_divisor(snapshot: &HostSnapshot, config: &AdmissionConfig) -> u32 {
    match disk_band_for(
        snapshot.root_free_bytes,
        config.disk_warn_free_bytes,
        config.disk_critical_free_bytes,
    ) {
        DiskBand::Normal => 1,
        DiskBand::Warn | DiskBand::Critical => 2,
    }
}

/// Halves the effective parallelism of a pass while the disk-warn throttle
/// holds, never below 1.
pub fn apply_throttle(
    effective_parallel: u32,
    snapshot: &HostSnapshot,
    config: &AdmissionConfig,
) -> u32 {
    (effective_parallel / throttle_divisor(snapshot, config)).max(1)
}

/// Groups the `host-health:*` skip reasons of a pass by reason class, for the
/// status report: the queue depth by reason. Non-host-health skips are
/// ignored.
pub fn queue_depth_by_reason(skipped: &[SkippedTask]) -> BTreeMap<String, usize> {
    let mut depths = BTreeMap::new();
    for skip in skipped {
        let mut parts = skip.reason.split(':');
        if parts.next() != Some("host-health") {
            continue;
        }
        if let Some(class) = parts.next() {
            *depths.entry(class.to_owned()).or_insert(0) += 1;
        }
    }
    depths
}

/// Status report of the gate: the probe numbers plus the queue depth by
/// reason of the pass that just ran.
pub fn admission_status(
    snapshot: &HostSnapshot,
    config: &AdmissionConfig,
    depths: &BTreeMap<String, usize>,
) -> String {
    let mut queued: Vec<String> = depths
        .iter()
        .map(|(class, depth)| format!("{class}={depth}"))
        .collect();
    queued.sort();
    format!(
        "host-health: free_bytes={} free_pct={:.1} critical_bytes={} warn_bytes={} swap_used_kib={} load_1min={:.2} cpus={} frozen={} throttle_divisor={} queued=[{}]",
        snapshot.root_free_bytes,
        snapshot.root_free_pct,
        config.disk_critical_free_bytes,
        config.disk_warn_free_bytes,
        snapshot.swap_used_kib(),
        snapshot.load_1min,
        snapshot.num_cpus,
        snapshot.freeze_guard_stopped,
        throttle_divisor(snapshot, config),
        queued.join(" "),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::claims::ClaimTable;
    use crate::ports::{
        AgentInfo, CancelState, ClaimsVerdict, Completion, LeaseVerdict, PassInfo, PortError,
        ReadyRow, RunConfig, Submission, WorkerDone,
    };
    use crate::select::{
        plan_pass_with_admission, select_batch_with_admission, AdmissionSelect, PassState,
    };
    use std::collections::HashMap;
    use std::sync::Mutex;

    const GIB: u64 = BYTES_PER_GIB;

    fn low_disk_snapshot() -> HostSnapshot {
        HostSnapshot {
            root_total_bytes: 100 * GIB,
            root_free_bytes: 5 * GIB,
            root_free_pct: 5.0,
            swap_total_kib: 0,
            swap_free_kib: 0,
            load_1min: 0.5,
            num_cpus: 8,
            freeze_guard_stopped: false,
        }
    }

    fn warn_disk_snapshot() -> HostSnapshot {
        HostSnapshot {
            root_free_bytes: 15 * GIB,
            root_free_pct: 15.0,
            ..HostSnapshot::healthy()
        }
    }

    fn saturated_snapshot() -> HostSnapshot {
        HostSnapshot {
            swap_total_kib: 2_097_148,
            swap_free_kib: 1_048_574,
            load_1min: 9.25,
            num_cpus: 8,
            ..HostSnapshot::healthy()
        }
    }

    /// A scripted host that records every selection port call as one line.
    struct RecordingPorts {
        calls: Mutex<Vec<String>>,
    }

    impl RecordingPorts {
        fn new() -> Self {
            Self {
                calls: Mutex::new(Vec::new()),
            }
        }

        fn record(&self, line: String) {
            self.calls.lock().expect("calls mutex").push(line);
        }

        fn calls(&self) -> Vec<String> {
            self.calls.lock().expect("calls mutex").clone()
        }

        fn unexpected(&self, name: &str) -> PortError {
            self.record(format!("UNEXPECTED {name}"));
            PortError::new(format!("{name} is not a selection port"), Box::new(()))
        }
    }

    impl crate::ports::SchedulerPorts for RecordingPorts {
        fn begin_pass(&self, _: u64, _: &[&str]) -> Result<Vec<ReadyRow>, PortError> {
            Err(self.unexpected("begin_pass"))
        }

        fn agent_for(&self, task_id: &str) -> Result<Option<AgentInfo>, PortError> {
            self.record(format!("agent_for {task_id}"));
            Ok(Some(AgentInfo {
                agent_id: "worker".to_owned(),
                slug: "worker".to_owned(),
                max_parallel: 8,
            }))
        }

        fn claims_for(&self, task_id: &str) -> Result<ClaimsVerdict, PortError> {
            self.record(format!("claims_for {task_id}"));
            Ok(ClaimsVerdict::Claims(Vec::new()))
        }

        fn block(&self, task_id: &str, reason: &str) -> Result<(), PortError> {
            self.record(format!("block {task_id} {reason}"));
            Ok(())
        }

        fn lease(&self, task_id: &str, agent_id: &str) -> Result<Option<LeaseVerdict>, PortError> {
            self.record(format!("lease {task_id} {agent_id}"));
            Ok(Some(LeaseVerdict {
                dispatch: true,
                status: "held".to_owned(),
                holder: None,
            }))
        }

        fn observe_pass(&self, _: &PassInfo<'_>) -> Result<(), PortError> {
            Err(self.unexpected("observe_pass"))
        }

        fn submit(&self, _: &str, _: &str) -> Result<Submission, PortError> {
            Err(self.unexpected("submit"))
        }

        fn worker(&self, _: &str, _: &str, _: &str) -> Result<WorkerDone, PortError> {
            Err(self.unexpected("worker"))
        }

        fn internal_failure(&self, _: &str, _: &str, _: &str) -> Result<WorkerDone, PortError> {
            Err(self.unexpected("internal_failure"))
        }

        fn complete(&self, _: &WorkerDone) -> Result<Completion, PortError> {
            Err(self.unexpected("complete"))
        }

        fn set_retry_after(&self, _: &str, _: f64) -> Result<(), PortError> {
            Err(self.unexpected("set_retry_after"))
        }

        fn random_unit(&self) -> Result<f64, PortError> {
            Err(self.unexpected("random_unit"))
        }

        fn cancel_state(&self) -> Result<CancelState, PortError> {
            Err(self.unexpected("cancel_state"))
        }

        fn cancel_begin(&self, _: &str, _: f64, _: usize) -> Result<(), PortError> {
            Err(self.unexpected("cancel_begin"))
        }

        fn kill(&self, _: f64, _: &str) -> Result<(), PortError> {
            Err(self.unexpected("kill"))
        }

        fn log(&self, _: &str) -> Result<(), PortError> {
            Err(self.unexpected("log"))
        }
    }

    fn is_build(task_id: &str) -> bool {
        task_id.starts_with("build-")
    }

    fn gate_for<'a>(snapshot: &'a HostSnapshot, config: &'a AdmissionConfig) -> AdmissionGate<'a> {
        AdmissionGate {
            snapshot,
            config,
            is_build: &is_build,
        }
    }

    fn select_with(
        ports: &RecordingPorts,
        ready: &[&str],
        snapshot: &HostSnapshot,
        config: &AdmissionConfig,
    ) -> (crate::select::Batch, Vec<SkippedTask>, Vec<String>) {
        let gate = gate_for(snapshot, config);
        let mut claims = ClaimTable::new();
        let mut skipped = Vec::new();
        let batch = select_batch_with_admission(
            ports,
            ready,
            4,
            AdmissionSelect {
                running: &HashMap::new(),
                claims: &mut claims,
                leases_off: &mut true,
                skipped: &mut skipped,
                admission: &gate,
            },
        )
        .expect("selection succeeds");
        let calls = ports.calls();
        (batch, skipped, calls)
    }

    #[test]
    fn low_disk_refuses_builds_with_numbers_and_touches_no_lease() {
        let ports = RecordingPorts::new();
        let snapshot = low_disk_snapshot();
        let config = AdmissionConfig::default();
        let (batch, skipped, calls) =
            select_with(&ports, &["build-cargo", "write-docs"], &snapshot, &config);

        assert_eq!(
            batch
                .dispatch
                .iter()
                .map(|d| d.task_id.as_str())
                .collect::<Vec<_>>(),
            vec!["write-docs"],
            "only the non-build unit is admitted"
        );
        assert_eq!(skipped.len(), 1);
        assert_eq!(skipped[0].task_id, "build-cargo");
        assert!(
            skipped[0].reason.starts_with("host-health:disk-critical:"),
            "refusal names the class: {}",
            skipped[0].reason
        );
        for needle in ["5368709120", "10737418240"] {
            assert!(
                skipped[0].reason.contains(needle),
                "refusal carries measured numbers: {}",
                skipped[0].reason
            );
        }
        assert!(
            calls
                .iter()
                .all(|call| !call.starts_with("lease build-cargo")),
            "lease untouched for the refused unit: {calls:?}"
        );
        assert!(
            calls.iter().all(|call| !call.starts_with("block ")),
            "refusal never fails or blocks the unit: {calls:?}"
        );
        assert!(
            calls.contains(&"claims_for write-docs".to_owned()),
            "the admitted unit still takes its lease: {calls:?}"
        );
    }

    #[test]
    fn healthy_host_admits_builds() {
        let ports = RecordingPorts::new();
        let snapshot = HostSnapshot::healthy();
        let config = AdmissionConfig::default();
        let (batch, skipped, _) =
            select_with(&ports, &["build-cargo", "write-docs"], &snapshot, &config);
        assert_eq!(batch.dispatch.len(), 2);
        assert!(skipped.is_empty());
    }

    #[test]
    fn warn_disk_admits_non_build_only() {
        let ports = RecordingPorts::new();
        let snapshot = warn_disk_snapshot();
        let config = AdmissionConfig::default();
        let (batch, skipped, _) =
            select_with(&ports, &["build-cargo", "write-docs"], &snapshot, &config);
        assert_eq!(
            batch
                .dispatch
                .iter()
                .map(|d| d.task_id.as_str())
                .collect::<Vec<_>>(),
            vec!["write-docs"]
        );
        assert_eq!(skipped.len(), 1);
        assert!(
            skipped[0].reason.starts_with("host-health:disk-warn:"),
            "warn class, not critical: {}",
            skipped[0].reason
        );
        assert_eq!(throttle_divisor(&snapshot, &config), 2);
    }
    #[test]
    fn at_the_line_trips_warn_and_critical_with_shared_helper() {
        // Parity pin: the shared helper and this gate agree exactly at the
        // warn and refuse lines (both trip at `<=`), matching the P3 build
        // ceiling's `level_for`, which delegates to the same helper.
        let config = AdmissionConfig::default();
        assert_eq!(
            disk_band_for(
                config.disk_warn_free_bytes,
                config.disk_warn_free_bytes,
                config.disk_critical_free_bytes
            ),
            DiskBand::Warn,
            "warn line trips (<=)"
        );
        assert_eq!(
            disk_band_for(
                config.disk_critical_free_bytes,
                config.disk_warn_free_bytes,
                config.disk_critical_free_bytes
            ),
            DiskBand::Critical,
            "refuse line trips (<=)"
        );
        assert_eq!(
            disk_band_for(
                config.disk_warn_free_bytes + 1,
                config.disk_warn_free_bytes,
                config.disk_critical_free_bytes
            ),
            DiskBand::Normal,
            "one byte above warn admits"
        );
        // The gate refuses builds at the exact lines, with numbers embedded.
        let at_warn = HostSnapshot {
            root_free_bytes: config.disk_warn_free_bytes,
            ..HostSnapshot::healthy()
        };
        let warn_refusal = evaluate(&at_warn, &config, true).expect("warn line refuses builds");
        assert!(
            warn_refusal.reason.starts_with("host-health:disk-warn:"),
            "warn class at the line: {}",
            warn_refusal.reason
        );
        assert_eq!(throttle_divisor(&at_warn, &config), 2);
        assert!(
            evaluate(&at_warn, &config, false).is_none(),
            "non-build work still admitted at the warn line"
        );
        let at_critical = HostSnapshot {
            root_free_bytes: config.disk_critical_free_bytes,
            ..HostSnapshot::healthy()
        };
        let critical_refusal =
            evaluate(&at_critical, &config, true).expect("refuse line refuses builds");
        assert!(
            critical_refusal
                .reason
                .starts_with("host-health:disk-critical:"),
            "critical class at the line: {}",
            critical_refusal.reason
        );
        assert_eq!(throttle_divisor(&at_critical, &config), 2);
    }

    #[test]
    fn swap_and_load_queue_everything() {
        let ports = RecordingPorts::new();
        let snapshot = saturated_snapshot();
        let config = AdmissionConfig::default();
        let (batch, skipped, calls) =
            select_with(&ports, &["build-cargo", "write-docs"], &snapshot, &config);
        assert!(batch.dispatch.is_empty());
        assert_eq!(skipped.len(), 2);
        for skip in &skipped {
            assert!(
                skip.reason.starts_with("host-health:swap-load:"),
                "swap-load class: {}",
                skip.reason
            );
            assert!(
                skip.reason.contains("1048574"),
                "swap numbers: {}",
                skip.reason
            );
            assert!(
                skip.reason.contains("9.25"),
                "load numbers: {}",
                skip.reason
            );
        }
        assert!(
            calls.iter().all(|call| !call.starts_with("lease ")),
            "no lease is consumed while queued: {calls:?}"
        );
    }

    #[test]
    fn warn_pass_halves_parallelism() {
        let ports = RecordingPorts::new();
        let snapshot = warn_disk_snapshot();
        let config = AdmissionConfig::default();
        let gate = gate_for(&snapshot, &config);
        let rows: Vec<ReadyRow> = ["build-a", "build-b", "note-c", "note-d"]
            .iter()
            .map(|task_id| ReadyRow {
                task_id: (*task_id).to_owned(),
                priority: Some("P2".to_owned()),
                dag_depth: Some(0),
                created_at: Some(0.0),
                retry_after: None,
            })
            .collect();
        let running: HashMap<String, u32> = HashMap::new();
        let internal: HashMap<String, u32> = HashMap::new();
        let run_config = RunConfig {
            max_concurrent: 4,
            ..RunConfig::default()
        };
        let state = PassState {
            config: &run_config,
            limiter_current: 4,
            dispatched: 0,
            in_flight: 0,
            per_class: &running,
            internal_failures: &internal,
            now_wall: 0.0,
            leases_off: true,
        };
        let mut claims = ClaimTable::new();
        let plan = plan_pass_with_admission(&ports, &rows, &state, &mut claims, &gate)
            .expect("pass succeeds");
        assert_eq!(plan.effective_parallel, 2, "warn disk halves the pool");
        assert_eq!(plan.free, 2);
        assert_eq!(
            plan.batch.dispatch.len(),
            2,
            "non-build units fill the halved pool"
        );
        assert!(
            plan.batch
                .dispatch
                .iter()
                .all(|d| !d.task_id.starts_with("build-")),
            "no build unit is admitted: {:?}",
            plan.batch.dispatch
        );
        let depths = queue_depth_by_reason(&plan.skipped);
        assert_eq!(depths.get("disk-warn"), Some(&2));
    }

    #[test]
    fn thresholds_are_config_not_constants() {
        let snapshot = low_disk_snapshot();
        let relaxed = AdmissionConfig {
            disk_critical_free_bytes: GIB,
            disk_warn_free_bytes: 2 * GIB,
        };
        relaxed.validate().expect("relaxed config is valid");
        assert!(
            evaluate(&snapshot, &relaxed, true).is_none(),
            "what the default refuses, a relaxed config admits"
        );
        assert!(evaluate(&snapshot, &AdmissionConfig::default(), true).is_some());
        let bad = AdmissionConfig {
            disk_critical_free_bytes: 20 * GIB,
            disk_warn_free_bytes: 10 * GIB,
        };
        assert!(bad.validate().is_err());
    }

    #[test]
    fn recovery_re_offers_refused_units_without_re_offering_leased_ones() {
        let ports = RecordingPorts::new();
        let config = AdmissionConfig::default();
        let low = low_disk_snapshot();
        let gate_low = gate_for(&low, &config);
        let mut claims = ClaimTable::new();
        let mut skipped = Vec::new();
        let refused = select_batch_with_admission(
            &ports,
            &["build-cargo", "write-docs"],
            4,
            AdmissionSelect {
                running: &HashMap::new(),
                claims: &mut claims,
                leases_off: &mut true,
                skipped: &mut skipped,
                admission: &gate_low,
            },
        )
        .expect("low-disk pass succeeds");
        assert_eq!(refused.dispatch.len(), 1);
        assert!(
            claims.held().next().is_none(),
            "refused units hold no claims"
        );

        // Recovery: a fresh healthy probe re-offers the refused unit. The
        // leased unit (`write-docs`, now in flight) is excluded by
        // `begin_pass`, which never returns in-flight ids — modelled here by
        // passing only the previously refused task.
        let healthy = HostSnapshot::healthy();
        let gate_healthy = gate_for(&healthy, &config);
        let mut skipped_again = Vec::new();
        let recovered = select_batch_with_admission(
            &ports,
            &["build-cargo"],
            4,
            AdmissionSelect {
                running: &HashMap::new(),
                claims: &mut claims,
                leases_off: &mut true,
                skipped: &mut skipped_again,
                admission: &gate_healthy,
            },
        )
        .expect("recovered pass succeeds");
        assert_eq!(recovered.dispatch.len(), 1);
        assert_eq!(recovered.dispatch[0].task_id, "build-cargo");
        assert!(skipped_again.is_empty());
        let depths = queue_depth_by_reason(&skipped);
        assert_eq!(depths.get("disk-critical"), Some(&1));
    }

    #[test]
    fn admission_status_carries_numbers_and_queue_depths() {
        let snapshot = low_disk_snapshot();
        let config = AdmissionConfig::default();
        let mut depths = BTreeMap::new();
        depths.insert("disk-critical".to_owned(), 3);
        let status = admission_status(&snapshot, &config, &depths);
        for needle in [
            "5368709120",
            "10737418240",
            "disk-critical=3",
            "throttle_divisor=2",
        ] {
            assert!(status.contains(needle), "status lacks {needle}: {status}");
        }
    }
}
