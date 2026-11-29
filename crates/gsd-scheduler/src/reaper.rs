//! Nightly reaper arming + due-worktree selector (N2 U06).
//!
//! Playbook: poteto-mode `investigation`
//! (`skills/poteto-mode/playbooks/investigation.md`) — the same read-only
//! investigation playbook N2-DECOMPOSE, N4-DESIGN, N5-GAPS-HITL and
//! N6-HARDENING used: shape first, boundaries explicit, recommendation with
//! tradeoffs. Principles applied: Foundational Thinking (schedule shape
//! before mechanism), Boundary Discipline (arming/scheduling lives here;
//! classification and the report event stay in gsd-state, owned by P2),
//! Laziness Protocol (new files over edits; this unit also lands the
//! `build_ceiling` harness line U07 wires its file into).
//!
//! Contract (N2 §U06 + N5 q2 + N6 §5):
//! - [`ReaperSchedule`] `{ window: Nightly, retention_days: 30 }`.
//! - [`arm_reaper`] fires only inside the Nightly window; outside it the
//!   receipt reports `armed == false` and nothing is scheduled.
//! - [`due_worktrees`] is a pure selector over a registry snapshot: it
//!   returns only entries idle > 30d. No IO, no deletion, no mutation.
//! - Output flows as a [`ReaperReport`] through the report event P2 owns
//!   (`reaper_report_event` in gsd-state, U03/U04). This unit never emits
//!   that event itself: gsd-scheduler takes no gsd-state dependency in this
//!   unit, so the report here is the scheduler-side due-set view with the
//!   same envelope (`entries`, `generated_at_epoch_secs`, `dry_run: true`).
//!   Full gate classification (clean / merged-or-pushed / live-cwd /
//!   running-build) stays the sole province of P2's dry-run pass.
//! - N6 §5 piggyback hook: [`audit_sample`] rides the arming cadence to
//!   select registry entries for sampled size audit. It selects only; it
//!   performs no correction here (no re-measurement, no registry write).
//!
//! Report-only by construction: every function here is pure over slices.
//! There is no filesystem-deletion path in this module — no deletion
//! syscalls, no spawned processes, no mutation of the snapshot. P2's
//! `DRY_RUN_ONLY` guarantee is mirrored by [`DRY_RUN_ONLY`] below.
//!
//! Structural mirror note: [`WorktreeRecord`] and [`WorktreeLifecycle`]
//! mirror the gsd-state registry shapes field-for-field so that binding
//! this selector to the live registry later is mechanical (pass
//! `registry.list()` through a field-wise map). No cross-crate dependency
//! is added by this unit.

/// Days of heartbeat silence after which a worktree is due (N5 q2).
pub const RETENTION_DAYS: u32 = 30;

/// [`RETENTION_DAYS`] in seconds: 30 * 86_400 = 2_592_000.
pub const RETENTION_SECS: u64 = RETENTION_DAYS as u64 * 86_400;

/// Nightly window start, hour of day UTC (inclusive).
pub const NIGHTLY_START_HOUR_UTC: u64 = 2;

/// Nightly window end, hour of day UTC (exclusive).
pub const NIGHTLY_END_HOUR_UTC: u64 = 3;

/// Tranche marker, mirroring P2: the reaper only reports.
pub const DRY_RUN_ONLY: bool = true;

/// Full registry coverage horizon for the rotating audit sample (N6 §5).
pub const AUDIT_COVERAGE_DAYS: u64 = 7;

/// Reaper firing window. Only [`ReaperWindow::Nightly`] exists (N5 q2).
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub enum ReaperWindow {
    /// Fires 02:00–03:00 UTC daily (see [`in_nightly_window`]).
    Nightly,
}

/// When the reaper may fire and how long entries are retained.
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct ReaperSchedule {
    /// Firing window. Always [`ReaperWindow::Nightly`] in this tranche.
    pub window: ReaperWindow,
    /// Heartbeat-silence days before an entry is due. Always 30 (N5 q2).
    pub retention_days: u32,
}

impl ReaperSchedule {
    /// The settled schedule: Nightly window, 30-day retention.
    pub fn nightly_30d() -> Self {
        Self {
            window: ReaperWindow::Nightly,
            retention_days: RETENTION_DAYS,
        }
    }

    /// Retention in seconds for this schedule.
    pub fn retention_secs(&self) -> u64 {
        self.retention_days as u64 * 86_400
    }
}

impl Default for ReaperSchedule {
    fn default() -> Self {
        Self::nightly_30d()
    }
}

/// Whether the schedule fired at the given instant.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct ArmingReceipt {
    /// `true` only when `now_epoch_secs` falls inside the Nightly window.
    pub armed: bool,
    /// The instant evaluated, epoch seconds.
    pub now_epoch_secs: u64,
    /// Human-readable verdict; embeds the numbers (window + retention).
    pub reason: String,
}

/// `true` when `now_epoch_secs` falls in [02:00, 03:00) UTC.
pub fn in_nightly_window(now_epoch_secs: u64) -> bool {
    let hour = (now_epoch_secs / 3_600) % 24;
    (NIGHTLY_START_HOUR_UTC..NIGHTLY_END_HOUR_UTC).contains(&hour)
}

/// Evaluate the schedule against one instant (pure: the caller supplies time).
///
/// Fires only inside the Nightly window. Outside it the receipt carries
/// `armed == false` and the caller schedules nothing.
pub fn arm_reaper(schedule: &ReaperSchedule, now_epoch_secs: u64) -> ArmingReceipt {
    let armed = match schedule.window {
        ReaperWindow::Nightly => in_nightly_window(now_epoch_secs),
    };
    let reason = if armed {
        format!(
            "armed: {now_epoch_secs}s inside nightly window \
             [{NIGHTLY_START_HOUR_UTC}:00,{NIGHTLY_END_HOUR_UTC}:00) UTC; \
             retention {}d",
            schedule.retention_days,
        )
    } else {
        format!(
            "hold: {now_epoch_secs}s outside nightly window \
             [{NIGHTLY_START_HOUR_UTC}:00,{NIGHTLY_END_HOUR_UTC}:00) UTC; \
             nothing scheduled",
        )
    };
    ArmingReceipt {
        armed,
        now_epoch_secs,
        reason,
    }
}

/// Lifecycle of a registered worktree (structural mirror of the P2 type).
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub enum WorktreeLifecycle {
    /// Currently in use.
    Active,
    /// Not currently in use, but retained.
    Idle,
    /// Work finished; awaiting the owner-gated follow-up (never this unit).
    Done,
}

/// One registered worktree (structural mirror of the P2 registry record).
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct WorktreeRecord {
    /// Worktree root path (registry key).
    pub path: String,
    /// Repository the worktree was created from.
    pub repo: String,
    /// Owning work-unit id.
    pub work_unit_id: String,
    /// Graph node id that owns the work.
    pub graph_node_id: String,
    /// Correlation id stub for tracing.
    pub correlation_id_stub: String,
    /// Checked-out branch.
    pub branch: String,
    /// Creation time, epoch seconds.
    pub created_at_epoch_secs: u64,
    /// Last heartbeat time, epoch seconds.
    pub last_heartbeat_epoch_secs: u64,
    /// Lifecycle state.
    pub lifecycle: WorktreeLifecycle,
}

/// Heartbeat silence of one record at `now`, saturating at zero for
/// future-dated heartbeats.
pub fn idle_secs(record: &WorktreeRecord, now_epoch_secs: u64) -> u64 {
    now_epoch_secs.saturating_sub(record.last_heartbeat_epoch_secs)
}

/// Pure due selector: entries idle strictly longer than `retention_secs`.
///
/// The retention comes from the caller (normally
/// [`ReaperSchedule::retention_secs`]); this function never reads the global
/// [`RETENTION_SECS`] so schedule retention is honoured, not hardcoded.
///
/// Read-only over the snapshot (sorted by path for deterministic output).
/// Performs zero deletions by construction: no IO, no mutation — the
/// returned records are clones selected for the report path only.
pub fn due_worktrees(
    registry_snapshot: &[WorktreeRecord],
    now_epoch_secs: u64,
    retention_secs: u64,
) -> Vec<WorktreeRecord> {
    let mut due: Vec<WorktreeRecord> = registry_snapshot
        .iter()
        .filter(|record| idle_secs(record, now_epoch_secs) > retention_secs)
        .cloned()
        .collect();
    due.sort_by(|a, b| a.path.cmp(&b.path));
    due
}

/// One due worktree in a [`ReaperReport`].
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct ReaperEntry {
    /// Worktree root path.
    pub path: String,
    /// Heartbeat silence at report time, epoch seconds.
    pub idle_secs: u64,
    /// Why the entry is due; embeds the numbers (idle vs retention).
    pub reason: String,
}

/// Scheduler-side due-set report. Never authorizes deletion.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct ReaperReport {
    /// One entry per due worktree, sorted by path.
    pub entries: Vec<ReaperEntry>,
    /// Report time, epoch seconds.
    pub generated_at_epoch_secs: u64,
    /// Always `true`: report-only, zero deletions.
    pub dry_run: bool,
}

impl ReaperReport {
    /// Paths decided due, sorted.
    pub fn due_paths(&self) -> Vec<&str> {
        let mut paths: Vec<&str> = self.entries.iter().map(|e| e.path.as_str()).collect();
        paths.sort();
        paths
    }
}

/// Assemble the due-set report from a selector pass (pure, report-only).
///
/// The full P2 classification pass remains the sole verdict that feeds the
/// owned report event; this envelope carries the scheduler-side due set
/// with the same `dry_run: true` marker.
pub fn build_due_report(due: &[WorktreeRecord], now_epoch_secs: u64) -> ReaperReport {
    const _: () = assert!(DRY_RUN_ONLY, "this unit is report-only");
    let mut entries: Vec<ReaperEntry> = due
        .iter()
        .map(|record| {
            let idle = idle_secs(record, now_epoch_secs);
            ReaperEntry {
                path: record.path.clone(),
                idle_secs: idle,
                reason: format!(
                    "due: idle {idle}s > retention {RETENTION_SECS}s (30d); \
                     report-only, zero deletions"
                ),
            }
        })
        .collect();
    entries.sort_by(|a, b| a.path.cmp(&b.path));
    ReaperReport {
        entries,
        generated_at_epoch_secs: now_epoch_secs,
        dry_run: true,
    }
}

/// 64-bit FNV-1a over the path (deterministic across processes, unlike the
/// std hasher, so the rotating audit shard is stable day to day).
fn fnv1a_64(bytes: &[u8]) -> u64 {
    const OFFSET: u64 = 0xcbf29ce484222325;
    const PRIME: u64 = 0x100000001b3;
    let mut hash = OFFSET;
    for byte in bytes {
        hash ^= u64::from(*byte);
        hash = hash.wrapping_mul(PRIME);
    }
    hash
}

/// N6 §5 piggyback hook: select up to `max_entries` registry entries for
/// sampled size audit on the arming cadence.
///
/// Rotating daily shard (`day % 7` over the path hash) so the full registry
/// is covered within [`AUDIT_COVERAGE_DAYS`] days. Selection only: performs
/// no correction here — no re-measurement, no registry write, no eviction.
pub fn audit_sample(
    registry_snapshot: &[WorktreeRecord],
    now_epoch_secs: u64,
    max_entries: usize,
) -> Vec<WorktreeRecord> {
    if max_entries == 0 || registry_snapshot.is_empty() {
        return Vec::new();
    }
    let shard = (now_epoch_secs / 86_400) % AUDIT_COVERAGE_DAYS;
    let mut sample: Vec<WorktreeRecord> = registry_snapshot
        .iter()
        .filter(|record| fnv1a_64(record.path.as_bytes()) % AUDIT_COVERAGE_DAYS == shard)
        .cloned()
        .collect();
    if sample.is_empty() {
        return Vec::new();
    }
    if sample.len() <= max_entries {
        sample.sort_by(|a, b| a.path.cmp(&b.path));
        return sample;
    }
    // Top-N without a full sort: partition the `max_entries` smallest paths
    // to the front, drop the rest, then sort only the kept head.
    sample.select_nth_unstable_by(max_entries, |a, b| a.path.cmp(&b.path));
    sample.truncate(max_entries);
    sample.sort_by(|a, b| a.path.cmp(&b.path));
    sample
}
