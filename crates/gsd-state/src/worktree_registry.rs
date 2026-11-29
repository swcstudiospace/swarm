//! Worktree registry and report-only (dry-run) reaper.
//!
//! Playbook: poteto-mode `worktree-cleanup.md`, probe-then-verify discipline —
//! snapshot and audit first (the registry is the audit source, read the same
//! way that playbook reads `git worktree list`: from recorded state, never
//! hand-typed), verify usage before acting, and pause on irreversible loss.
//! This tranche implements the audit half only.
//!
//! [`WorktreeRegistry`] records every worktree (path, repo, work-unit id,
//! graph node id, correlation id stub, branch, created-at, last heartbeat,
//! lifecycle). [`dry_run_worktree_reaper`] classifies each entry as
//! `Eligible` or `Hold` with reasons. The [`ReaperReport`] lands in the
//! status surface ([`crate::StateStore::publish_reaper_report`] /
//! [`crate::StateStore::last_reaper_report`]) plus the crate's event hook
//! ([`crate::StateBackend::append_event`], via [`reaper_report_event`]).
//!
//! DRY-RUN ONLY: [`DRY_RUN_ONLY`] is `true` and there is intentionally NO
//! filesystem-deletion path in this module — no `git worktree remove`, no
//! `rm -rf`, no branch deletion. The exact deletion follow-up, including the
//! required owner HITL gate, is documented in [`DELETION_FOLLOW_UP`].

use std::collections::HashMap;
use std::path::Path;

/// Seconds of heartbeat silence after which a worktree counts as idle: 7 days.
pub const IDLE_THRESHOLD_SECS: u64 = 7 * 24 * 60 * 60;

/// Tranche marker: the reaper only reports. It never deletes.
pub const DRY_RUN_ONLY: bool = true;

/// Exact follow-up that implements deletion, plus the required owner HITL gate.
///
/// FOLLOW-UP (not implemented in this tranche): add a `reap_eligible` step
/// that, for entries decided `Eligible` only, runs
/// `git worktree remove --force <path>` then `git worktree prune` (branch
/// refs survive, so no commits are lost), and re-verifies every gate — clean,
/// merged-or-pushed, no live cwd, idle > 7d, no running build — immediately
/// before removing, because a stale dry-run report is not permission.
/// REQUIRED OWNER HITL GATE: owner approval per `.planning/HITL_GATE.md`
/// (q1 approve-each) before any deletion executes; deletions stay
/// individually owner-approved, never batched silently.
pub const DELETION_FOLLOW_UP: &str =
    "Follow-up: implement `reap_eligible` (`git worktree remove --force` + \
     `git worktree prune` for Eligible entries only, re-verify all gates at \
     removal time). Required owner HITL gate: owner approval per \
     `.planning/HITL_GATE.md` (q1 approve-each) before any deletion executes.";

/// Lifecycle of a registered worktree.
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub enum WorktreeLifecycle {
    /// Currently in use.
    Active,
    /// Not currently in use, but retained.
    Idle,
    /// Work finished; awaiting the (not yet implemented) deletion follow-up.
    Done,
}

/// One registered worktree.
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

/// Registry errors.
#[derive(Debug, thiserror::Error, PartialEq, Eq)]
pub enum WorktreeError {
    /// A record already exists for this path.
    #[error("worktree already registered: {0}")]
    AlreadyRegistered(String),
    /// No record exists for this path.
    #[error("worktree not registered: {0}")]
    NotRegistered(String),
    /// The record's path is empty.
    #[error("worktree path is empty")]
    EmptyPath,
}

/// In-memory registry of worktrees, keyed by path.
#[derive(Debug, Default)]
pub struct WorktreeRegistry {
    entries: parking_lot::RwLock<HashMap<String, WorktreeRecord>>,
}

impl WorktreeRegistry {
    /// An empty registry.
    pub fn new() -> Self {
        Self {
            entries: parking_lot::RwLock::new(HashMap::new()),
        }
    }

    /// Register a worktree. Refuses empty paths and duplicates.
    pub fn register(&self, record: WorktreeRecord) -> Result<(), WorktreeError> {
        if record.path.is_empty() {
            return Err(WorktreeError::EmptyPath);
        }
        let mut entries = self.entries.write();
        if entries.contains_key(&record.path) {
            return Err(WorktreeError::AlreadyRegistered(record.path));
        }
        entries.insert(record.path.clone(), record);
        Ok(())
    }

    /// Record a heartbeat. Heartbeats never transition lifecycle: a `Done`
    /// entry showing activity stays `Done` — a stale heartbeat must not
    /// resurrect finished work. Use [`Self::reopen`] to reactivate.
    pub fn heartbeat(&self, path: &str, now_epoch_secs: u64) -> Result<(), WorktreeError> {
        let mut entries = self.entries.write();
        let record = entries
            .get_mut(path)
            .ok_or_else(|| WorktreeError::NotRegistered(path.to_string()))?;
        record.last_heartbeat_epoch_secs = now_epoch_secs;
        Ok(())
    }

    /// Reactivate a finished worktree (`Done` → `Idle`). Explicit and
    /// idempotent: entries that are not `Done` are left untouched.
    pub fn reopen(&self, path: &str) -> Result<(), WorktreeError> {
        let mut entries = self.entries.write();
        let record = entries
            .get_mut(path)
            .ok_or_else(|| WorktreeError::NotRegistered(path.to_string()))?;
        if record.lifecycle == WorktreeLifecycle::Done {
            record.lifecycle = WorktreeLifecycle::Idle;
        }
        Ok(())
    }

    /// Mark a worktree's work finished. Retention still follows the reaper.
    pub fn mark_done(&self, path: &str) -> Result<(), WorktreeError> {
        let mut entries = self.entries.write();
        let record = entries
            .get_mut(path)
            .ok_or_else(|| WorktreeError::NotRegistered(path.to_string()))?;
        record.lifecycle = WorktreeLifecycle::Done;
        Ok(())
    }

    /// Fetch one record by path.
    pub fn get(&self, path: &str) -> Option<WorktreeRecord> {
        self.entries.read().get(path).cloned()
    }

    /// All records, sorted by path for deterministic reports.
    pub fn list(&self) -> Vec<WorktreeRecord> {
        let mut records: Vec<WorktreeRecord> = self.entries.read().values().cloned().collect();
        records.sort_by(|a, b| a.path.cmp(&b.path));
        records
    }

    /// Number of registered worktrees.
    pub fn len(&self) -> usize {
        self.entries.read().len()
    }

    /// Whether the registry is empty.
    pub fn is_empty(&self) -> bool {
        self.entries.read().is_empty()
    }
}

/// Probe half of probe-then-verify: read-only observations about a worktree.
///
/// Every method is read-only. Implementations must not mutate the worktree,
/// which is what makes the dry run zero-deletion by construction.
pub trait WorktreeProbe: Send + Sync {
    /// `true` when tracked files carry uncommitted changes (`wip:N`, N > 0).
    fn tracked_dirty(&self, path: &str) -> bool;
    /// Untracked scratch files (`scratch:N`): listed in the report, then
    /// disposable. Never blocks eligibility on its own.
    fn untracked_scratch(&self, path: &str) -> Vec<String>;
    /// `true` when the worktree's branch is merged into its base.
    fn branch_merged(&self, path: &str, branch: &str) -> bool;
    /// `true` when the worktree's HEAD is pushed to its remote.
    fn head_pushed(&self, path: &str) -> bool;
    /// `true` when a live process cwd sits inside the worktree.
    fn live_cwd_inside(&self, path: &str) -> bool;
    /// `true` when a build is running in the worktree. The reaper never
    /// touches running-build worktrees, whatever else holds.
    fn running_build(&self, path: &str) -> bool;
    /// On-disk size (informational, for the report), plus the count of
    /// entries skipped after an I/O error. Probes delegating to the free
    /// [`dir_size_bytes`] helper get both; hand-rolled probes must count
    /// their own skips — a partial sum reported with `errors: 0` is a lie.
    fn dir_size_bytes(&self, path: &str) -> DirSizeOutcome;
}

/// Reaper verdict for one worktree.
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub enum ReaperDecision {
    /// All gates passed. (Still report-only: see [`DRY_RUN_ONLY`].)
    Eligible,
    /// At least one gate failed; `reasons` names each.
    Hold,
}

/// One classified worktree in a [`ReaperReport`].
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct ReaperEntry {
    /// Worktree root path.
    pub path: String,
    /// Eligibility verdict.
    pub decision: ReaperDecision,
    /// One line per failed gate, or the single eligibility line.
    pub reasons: Vec<String>,
    /// On-disk size in bytes (informational).
    pub size_bytes: u64,
    /// I/O errors skipped while measuring `size_bytes` (see
    /// [`DirSizeOutcome`]). Nonzero means the size is a partial sum.
    /// `#[serde(default)]` keeps pre-existing serialized reports readable.
    #[serde(default)]
    pub size_errors: u64,
    /// Untracked scratch files: listed, then disposable.
    pub untracked_scratch: Vec<String>,
}

/// Dry-run report over a whole registry. Never authorizes deletion.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct ReaperReport {
    /// One entry per registered worktree, sorted by path.
    pub entries: Vec<ReaperEntry>,
    /// Report time, epoch seconds.
    pub generated_at_epoch_secs: u64,
    /// Always `true` in this tranche: report-only, zero deletions.
    pub dry_run: bool,
}

impl ReaperReport {
    /// Number of `Eligible` entries.
    pub fn eligible_count(&self) -> usize {
        self.entries
            .iter()
            .filter(|e| e.decision == ReaperDecision::Eligible)
            .count()
    }

    /// Number of `Hold` entries.
    pub fn held_count(&self) -> usize {
        self.entries
            .iter()
            .filter(|e| e.decision == ReaperDecision::Hold)
            .count()
    }

    /// Paths decided `Eligible`, sorted.
    pub fn eligible_paths(&self) -> Vec<&str> {
        let mut paths: Vec<&str> = self
            .entries
            .iter()
            .filter(|e| e.decision == ReaperDecision::Eligible)
            .map(|e| e.path.as_str())
            .collect();
        paths.sort();
        paths
    }

    /// Summed `size_bytes` of `Eligible` entries.
    pub fn eligible_bytes(&self) -> u64 {
        self.entries
            .iter()
            .filter(|e| e.decision == ReaperDecision::Eligible)
            .map(|e| e.size_bytes)
            .fold(0u64, |a, b| a.saturating_add(b))
    }
}

/// Classify one record against every reaper gate.
fn decide(record: &WorktreeRecord, probe: &dyn WorktreeProbe, now_epoch_secs: u64) -> ReaperEntry {
    let mut reasons = Vec::new();
    let scratch = probe.untracked_scratch(&record.path);

    if probe.tracked_dirty(&record.path) {
        reasons.push("HOLD: tracked uncommitted changes present; resolve wip first".to_string());
    }
    let merged = probe.branch_merged(&record.path, &record.branch);
    let pushed = probe.head_pushed(&record.path);
    if !merged && !pushed {
        reasons.push("HOLD: branch neither merged nor HEAD pushed".to_string());
    }
    if probe.live_cwd_inside(&record.path) {
        reasons.push("HOLD: live cwd inside worktree".to_string());
    }
    if probe.running_build(&record.path) {
        reasons.push(
            "HOLD: running build detected; reaper never touches running-build worktrees"
                .to_string(),
        );
    }
    let idle_secs = now_epoch_secs.saturating_sub(record.last_heartbeat_epoch_secs);
    if idle_secs <= IDLE_THRESHOLD_SECS {
        reasons.push(format!(
            "HOLD: idle {idle_secs}s <= threshold {IDLE_THRESHOLD_SECS}s (7d)"
        ));
    }

    let decision = if reasons.is_empty() {
        ReaperDecision::Eligible
    } else {
        ReaperDecision::Hold
    };
    if decision == ReaperDecision::Eligible {
        reasons.push(format!(
            "eligible: clean AND (merged={merged} OR pushed={pushed}) AND no live cwd \
             AND no running build AND idle {idle_secs}s > 7d; \
             untracked scratch ({} files) listed as disposable",
            scratch.len()
        ));
    }

    let size = probe.dir_size_bytes(&record.path);
    if size.errors > 0 {
        reasons.push(format!(
            "NOTE: size {} is a partial sum ({} entries skipped after I/O errors)",
            size.bytes, size.errors
        ));
    }

    ReaperEntry {
        path: record.path.clone(),
        decision,
        reasons,
        size_bytes: size.bytes,
        size_errors: size.errors,
        untracked_scratch: scratch,
    }
}

/// Report-only reaper pass: classify every registered worktree.
///
/// Pure read path — registry reads plus [`WorktreeProbe`] reads. Performs
/// zero deletions by construction: no filesystem mutation exists anywhere on
/// this path. Entries come out sorted by path.
pub fn dry_run_worktree_reaper(
    registry: &WorktreeRegistry,
    probe: &dyn WorktreeProbe,
    now_epoch_secs: u64,
) -> ReaperReport {
    const _: () = assert!(DRY_RUN_ONLY, "this tranche is dry-run only");
    let entries: Vec<ReaperEntry> = registry
        .list()
        .iter()
        .map(|record| decide(record, probe, now_epoch_secs))
        .collect();
    ReaperReport {
        entries,
        generated_at_epoch_secs: now_epoch_secs,
        dry_run: true,
    }
}

/// Outcome of [`dir_size_bytes`]: summed file bytes plus the number of
/// entries skipped after an I/O error. A nonzero `errors` marks `bytes`
/// as a partial sum — surface it (see [`ReaperEntry::size_errors`]),
/// never present `bytes` alone as the whole tree.
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct DirSizeOutcome {
    /// Summed `metadata.len()` of the files successfully read.
    pub bytes: u64,
    /// Directory reads, entry reads, and metadata reads skipped after
    /// an I/O error.
    pub errors: u64,
}

/// On-disk size of a directory tree in bytes, without following symlinks.
///
/// A std-only helper probes may delegate to for [`WorktreeProbe::dir_size_bytes`].
/// Every I/O failure (unreadable directory, unreadable entry, unreadable
/// metadata) is counted in [`DirSizeOutcome::errors`] instead of being
/// swallowed: a nonzero count marks `bytes` as a partial sum.
pub fn dir_size_bytes(path: &Path) -> DirSizeOutcome {
    let mut bytes = 0u64;
    let mut errors = 0u64;
    let mut stack = vec![path.to_path_buf()];
    while let Some(dir) = stack.pop() {
        let read = match std::fs::read_dir(&dir) {
            Ok(read) => read,
            Err(_) => {
                errors = errors.saturating_add(1);
                continue;
            }
        };
        for entry in read {
            let entry = match entry {
                Ok(entry) => entry,
                Err(_) => {
                    errors = errors.saturating_add(1);
                    continue;
                }
            };
            let candidate = entry.path();
            let meta = match std::fs::symlink_metadata(&candidate) {
                Ok(meta) => meta,
                Err(_) => {
                    errors = errors.saturating_add(1);
                    continue;
                }
            };
            if meta.is_dir() && !meta.is_symlink() {
                stack.push(candidate);
            } else if meta.is_file() {
                bytes = bytes.saturating_add(meta.len());
            }
        }
    }
    DirSizeOutcome { bytes, errors }
}

/// Build the [`crate::StateBackend`] event carrying a [`ReaperReport`].
///
/// Append it with `StateBackend::append_event`; read it back with
/// `watch_events`. The proto [`gsd_proto::gsd::v1::StateEventType`] has no
/// worktree variant and `gsd-proto` is outside this target, so the event
/// type stays default and the verdict travels in `metadata` (`mode`,
/// `eligible_count`, `held_count`, `generated_at_epoch_secs`, `entries`).
pub fn reaper_report_event(report: &ReaperReport) -> gsd_proto::gsd::v1::StateEvent {
    let mut metadata = HashMap::new();
    metadata.insert("mode".to_string(), "dry-run".to_string());
    metadata.insert(
        "eligible_count".to_string(),
        report.eligible_count().to_string(),
    );
    metadata.insert("held_count".to_string(), report.held_count().to_string());
    metadata.insert(
        "generated_at_epoch_secs".to_string(),
        report.generated_at_epoch_secs.to_string(),
    );
    let lines: Vec<String> = report
        .entries
        .iter()
        .map(|entry| {
            let verdict = match entry.decision {
                ReaperDecision::Eligible => "eligible",
                ReaperDecision::Hold => "hold",
            };
            format!(
                "{}={verdict} size={} size_errors={} reasons=[{}]",
                entry.path,
                entry.size_bytes,
                entry.size_errors,
                entry.reasons.join(" | ")
            )
        })
        .collect();
    metadata.insert("entries".to_string(), lines.join("; "));
    gsd_proto::gsd::v1::StateEvent {
        id: format!("wt-reaper-{}", report.generated_at_epoch_secs),
        metadata,
        ..Default::default()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: u64 = 1_800_000_000;
    const DAY: u64 = 24 * 60 * 60;

    /// Scripted read-only probe: one canned answer per path.
    struct FakeProbe {
        dirty: HashMap<String, bool>,
        merged: HashMap<String, bool>,
        pushed: HashMap<String, bool>,
        live_cwd: HashMap<String, bool>,
        running: HashMap<String, bool>,
        sizes: HashMap<String, DirSizeOutcome>,
        scratch: HashMap<String, Vec<String>>,
    }

    impl FakeProbe {
        fn new() -> Self {
            Self {
                dirty: HashMap::new(),
                merged: HashMap::new(),
                pushed: HashMap::new(),
                live_cwd: HashMap::new(),
                running: HashMap::new(),
                sizes: HashMap::new(),
                scratch: HashMap::new(),
            }
        }

        #[allow(clippy::too_many_arguments)]
        fn with(
            mut self,
            path: &str,
            dirty: bool,
            merged: bool,
            pushed: bool,
            live_cwd: bool,
            running: bool,
            size: u64,
            scratch: &[&str],
        ) -> Self {
            self.dirty.insert(path.to_string(), dirty);
            self.merged.insert(path.to_string(), merged);
            self.pushed.insert(path.to_string(), pushed);
            self.live_cwd.insert(path.to_string(), live_cwd);
            self.running.insert(path.to_string(), running);
            self.sizes.insert(
                path.to_string(),
                DirSizeOutcome {
                    bytes: size,
                    errors: 0,
                },
            );
            self.scratch.insert(
                path.to_string(),
                scratch.iter().map(|s| s.to_string()).collect(),
            );
            self
        }

        /// Same as [`Self::with`], but the canned size carries `errors`
        /// skipped I/O errors (a partial sum).
        #[allow(clippy::too_many_arguments)]
        fn with_size_errors(
            mut self,
            path: &str,
            dirty: bool,
            merged: bool,
            pushed: bool,
            live_cwd: bool,
            running: bool,
            size: u64,
            errors: u64,
            scratch: &[&str],
        ) -> Self {
            self = self.with(
                path, dirty, merged, pushed, live_cwd, running, size, scratch,
            );
            self.sizes.insert(
                path.to_string(),
                DirSizeOutcome {
                    bytes: size,
                    errors,
                },
            );
            self
        }
    }

    impl WorktreeProbe for FakeProbe {
        fn tracked_dirty(&self, path: &str) -> bool {
            *self.dirty.get(path).unwrap_or(&false)
        }

        fn untracked_scratch(&self, path: &str) -> Vec<String> {
            self.scratch.get(path).cloned().unwrap_or_default()
        }

        fn branch_merged(&self, path: &str, _branch: &str) -> bool {
            *self.merged.get(path).unwrap_or(&false)
        }

        fn head_pushed(&self, path: &str) -> bool {
            *self.pushed.get(path).unwrap_or(&false)
        }

        fn live_cwd_inside(&self, path: &str) -> bool {
            *self.live_cwd.get(path).unwrap_or(&false)
        }

        fn running_build(&self, path: &str) -> bool {
            *self.running.get(path).unwrap_or(&false)
        }

        fn dir_size_bytes(&self, path: &str) -> DirSizeOutcome {
            self.sizes.get(path).copied().unwrap_or(DirSizeOutcome {
                bytes: 0,
                errors: 0,
            })
        }
    }

    fn record(path: &Path, idle_days: u64) -> WorktreeRecord {
        WorktreeRecord {
            path: path.to_string_lossy().to_string(),
            repo: "agent-swarm".to_string(),
            work_unit_id: "wu-1".to_string(),
            graph_node_id: "n1".to_string(),
            correlation_id_stub: "corr-abc".to_string(),
            branch: "swarm/Tbe37-be".to_string(),
            created_at_epoch_secs: NOW - 30 * DAY,
            last_heartbeat_epoch_secs: NOW - idle_days * DAY,
            lifecycle: WorktreeLifecycle::Active,
        }
    }

    /// Fixture repo: a directory standing in for a worktree checkout, with one
    /// tracked-shape file and one untracked scratch file.
    fn fixture_tree() -> tempfile::TempDir {
        let dir = tempfile::tempdir().expect("tempdir builds");
        std::fs::write(dir.path().join("tracked.txt"), b"checked-in content")
            .expect("tracked file writes");
        std::fs::write(dir.path().join("scratch.log"), b"throwaway").expect("scratch writes");
        dir
    }

    /// Full recursive snapshot (relative path + exact bytes) of a tree.
    fn snapshot_tree(root: &Path) -> Vec<(String, Vec<u8>)> {
        let mut out = Vec::new();
        let mut stack = vec![root.to_path_buf()];
        while let Some(dir) = stack.pop() {
            let mut kids: Vec<_> = std::fs::read_dir(&dir)
                .expect("read_dir works")
                .map(|entry| entry.expect("entry reads").path())
                .collect();
            kids.sort();
            for kid in kids {
                let meta = std::fs::symlink_metadata(&kid).expect("metadata reads");
                if meta.is_dir() && !meta.is_symlink() {
                    stack.push(kid);
                } else if meta.is_file() {
                    let rel = kid
                        .strip_prefix(root)
                        .expect("prefix strips")
                        .to_string_lossy()
                        .to_string();
                    out.push((rel, std::fs::read(&kid).expect("file reads")));
                }
            }
        }
        out.sort();
        out
    }

    fn key(path: &Path) -> String {
        path.to_string_lossy().to_string()
    }

    #[test]
    fn registry_register_get_list_roundtrip() {
        let registry = WorktreeRegistry::new();
        let dir = fixture_tree();
        let rec = record(dir.path(), 8);

        registry.register(rec.clone()).expect("register works");
        assert_eq!(registry.len(), 1);
        assert_eq!(registry.get(&key(dir.path())), Some(rec));

        let listed = registry.list();
        assert_eq!(listed.len(), 1);
        assert_eq!(listed[0].repo, "agent-swarm");
        assert_eq!(listed[0].correlation_id_stub, "corr-abc");
    }

    #[test]
    fn registry_rejects_duplicates_and_empty_paths() {
        let registry = WorktreeRegistry::new();
        let dir = fixture_tree();
        registry
            .register(record(dir.path(), 8))
            .expect("first register works");
        match registry.register(record(dir.path(), 8)) {
            Err(WorktreeError::AlreadyRegistered(_)) => {}
            other => panic!("expected AlreadyRegistered, got {other:?}"),
        }
        let mut empty = record(dir.path(), 8);
        empty.path = String::new();
        assert_eq!(registry.register(empty), Err(WorktreeError::EmptyPath));
        assert_eq!(registry.len(), 1, "refused writes store nothing");
    }

    #[test]
    fn heartbeat_refreshes_the_idle_clock_but_never_resurrects_done() {
        let registry = WorktreeRegistry::new();
        let dir = fixture_tree();
        registry
            .register(record(dir.path(), 8))
            .expect("register works");
        registry
            .mark_done(&key(dir.path()))
            .expect("mark_done works");
        assert_eq!(
            registry.get(&key(dir.path())).expect("present").lifecycle,
            WorktreeLifecycle::Done
        );

        registry
            .heartbeat(&key(dir.path()), NOW)
            .expect("heartbeat works");
        let after = registry.get(&key(dir.path())).expect("present");
        assert_eq!(after.last_heartbeat_epoch_secs, NOW);
        assert_eq!(
            after.lifecycle,
            WorktreeLifecycle::Done,
            "a stale heartbeat must not resurrect finished work"
        );

        assert_eq!(
            registry.heartbeat("/never/registered", NOW),
            Err(WorktreeError::NotRegistered(
                "/never/registered".to_string()
            ))
        );
    }

    #[test]
    fn reopen_reactivates_done_and_leaves_other_states_alone() {
        let registry = WorktreeRegistry::new();
        let done_dir = fixture_tree();
        let idle_dir = fixture_tree();
        registry
            .register(record(done_dir.path(), 8))
            .expect("register works");
        registry
            .register(record(idle_dir.path(), 8))
            .expect("register works");
        registry
            .mark_done(&key(done_dir.path()))
            .expect("mark_done works");

        registry
            .reopen(&key(done_dir.path()))
            .expect("reopen works");
        assert_eq!(
            registry
                .get(&key(done_dir.path()))
                .expect("present")
                .lifecycle,
            WorktreeLifecycle::Idle,
            "explicit reopen reactivates Done"
        );

        // Idempotent: reopening a non-Done entry is a no-op success.
        registry
            .reopen(&key(idle_dir.path()))
            .expect("reopen works");
        registry
            .reopen(&key(done_dir.path()))
            .expect("reopen works");
        assert_eq!(
            registry
                .get(&key(idle_dir.path()))
                .expect("present")
                .lifecycle,
            WorktreeLifecycle::Active,
            "reopen leaves Active entries alone"
        );
        assert_eq!(
            registry
                .get(&key(done_dir.path()))
                .expect("present")
                .lifecycle,
            WorktreeLifecycle::Idle,
            "reopen is idempotent"
        );

        assert_eq!(
            registry.reopen("/never/registered"),
            Err(WorktreeError::NotRegistered(
                "/never/registered".to_string()
            ))
        );
    }

    #[test]
    fn eligible_when_clean_merged_idle_and_unused() {
        let registry = WorktreeRegistry::new();
        let dir = fixture_tree();
        registry
            .register(record(dir.path(), 8))
            .expect("register works");
        let probe = FakeProbe::new().with(
            &key(dir.path()),
            false,
            true,
            false,
            false,
            false,
            4096,
            &["scratch.log"],
        );

        let report = dry_run_worktree_reaper(&registry, &probe, NOW);
        assert!(report.dry_run);
        assert_eq!(report.entries.len(), 1);
        let entry = &report.entries[0];
        assert_eq!(entry.decision, ReaperDecision::Eligible);
        assert_eq!(entry.size_bytes, 4096);
        assert_eq!(entry.untracked_scratch, vec!["scratch.log".to_string()]);
        assert!(
            entry.reasons.iter().any(|r| r.contains("merged=true")),
            "eligibility line names the merged-or-pushed arm: {entry:?}"
        );
    }

    #[test]
    fn eligible_when_pushed_but_not_merged() {
        let registry = WorktreeRegistry::new();
        let dir = fixture_tree();
        registry
            .register(record(dir.path(), 10))
            .expect("register works");
        // Merged=false, pushed=true: the OR arm still passes.
        let probe =
            FakeProbe::new().with(&key(dir.path()), false, false, true, false, false, 1, &[]);

        let report = dry_run_worktree_reaper(&registry, &probe, NOW);
        assert_eq!(report.entries[0].decision, ReaperDecision::Eligible);
    }

    #[test]
    fn hold_when_tracked_dirty() {
        let registry = WorktreeRegistry::new();
        let dir = fixture_tree();
        registry
            .register(record(dir.path(), 30))
            .expect("register works");
        let probe = FakeProbe::new().with(&key(dir.path()), true, true, true, false, false, 7, &[]);

        let report = dry_run_worktree_reaper(&registry, &probe, NOW);
        let entry = &report.entries[0];
        assert_eq!(entry.decision, ReaperDecision::Hold);
        assert!(
            entry
                .reasons
                .iter()
                .any(|r| r.contains("uncommitted changes")),
            "hold names the wip gate: {entry:?}"
        );
    }

    #[test]
    fn hold_when_neither_merged_nor_pushed() {
        let registry = WorktreeRegistry::new();
        let dir = fixture_tree();
        registry
            .register(record(dir.path(), 30))
            .expect("register works");
        let probe =
            FakeProbe::new().with(&key(dir.path()), false, false, false, false, false, 7, &[]);

        let report = dry_run_worktree_reaper(&registry, &probe, NOW);
        let entry = &report.entries[0];
        assert_eq!(entry.decision, ReaperDecision::Hold);
        assert!(
            entry
                .reasons
                .iter()
                .any(|r| r.contains("neither merged nor HEAD pushed")),
            "hold names the merged-or-pushed gate: {entry:?}"
        );
    }

    #[test]
    fn hold_when_live_cwd_inside() {
        let registry = WorktreeRegistry::new();
        let dir = fixture_tree();
        registry
            .register(record(dir.path(), 30))
            .expect("register works");
        let probe = FakeProbe::new().with(&key(dir.path()), false, true, true, true, false, 7, &[]);

        let report = dry_run_worktree_reaper(&registry, &probe, NOW);
        assert_eq!(report.entries[0].decision, ReaperDecision::Hold);
        assert!(
            report.entries[0]
                .reasons
                .iter()
                .any(|r| r.contains("live cwd")),
            "hold names the live-cwd gate"
        );
    }

    #[test]
    fn reaper_never_touches_running_build_worktrees() {
        let registry = WorktreeRegistry::new();
        let dir = fixture_tree();
        registry
            .register(record(dir.path(), 60))
            .expect("register works");
        // Every other gate passes; the running build alone must hold.
        let probe = FakeProbe::new().with(&key(dir.path()), false, true, true, false, true, 7, &[]);

        let report = dry_run_worktree_reaper(&registry, &probe, NOW);
        let entry = &report.entries[0];
        assert_eq!(entry.decision, ReaperDecision::Hold);
        assert!(
            entry.reasons.iter().any(|r| r.contains("running build")),
            "hold names the running-build guard: {entry:?}"
        );
    }

    #[test]
    fn hold_when_idle_below_threshold_boundary() {
        let registry = WorktreeRegistry::new();
        let fresh = fixture_tree();
        let stale = fixture_tree();
        let mut fresh_rec = record(fresh.path(), 0);
        fresh_rec.last_heartbeat_epoch_secs = NOW - IDLE_THRESHOLD_SECS;
        let mut stale_rec = record(stale.path(), 0);
        stale_rec.last_heartbeat_epoch_secs = NOW - IDLE_THRESHOLD_SECS - 1;
        registry.register(fresh_rec).expect("register works");
        registry.register(stale_rec).expect("register works");
        let probe = FakeProbe::new()
            .with(&key(fresh.path()), false, true, false, false, false, 2, &[])
            .with(&key(stale.path()), false, true, false, false, false, 3, &[]);

        let report = dry_run_worktree_reaper(&registry, &probe, NOW);
        let by_path: HashMap<&str, &ReaperEntry> = report
            .entries
            .iter()
            .map(|e| (e.path.as_str(), e))
            .collect();
        assert_eq!(
            by_path[key(fresh.path()).as_str()].decision,
            ReaperDecision::Hold,
            "idle exactly 7d is not > 7d"
        );
        assert_eq!(
            by_path[key(stale.path()).as_str()].decision,
            ReaperDecision::Eligible,
            "idle 7d+1s passes"
        );
    }

    #[test]
    fn dry_run_performs_zero_deletions() {
        let registry = WorktreeRegistry::new();
        let eligible_dir = fixture_tree();
        let held_dir = fixture_tree();
        registry
            .register(record(eligible_dir.path(), 30))
            .expect("register works");
        registry
            .register(record(held_dir.path(), 30))
            .expect("register works");
        let probe = FakeProbe::new()
            .with(
                &key(eligible_dir.path()),
                false,
                true,
                false,
                false,
                false,
                27,
                &["scratch.log"],
            )
            .with(
                &key(held_dir.path()),
                true,
                true,
                true,
                false,
                false,
                27,
                &[],
            );

        let before_eligible = snapshot_tree(eligible_dir.path());
        let before_held = snapshot_tree(held_dir.path());

        let report = dry_run_worktree_reaper(&registry, &probe, NOW);
        assert_eq!(report.eligible_count(), 1);
        assert_eq!(report.held_count(), 1);

        // Both trees are byte-identical after the pass: nothing was removed,
        // truncated, or rewritten — including the Eligible worktree.
        assert_eq!(snapshot_tree(eligible_dir.path()), before_eligible);
        assert_eq!(snapshot_tree(held_dir.path()), before_held);
        assert!(
            eligible_dir.path().exists() && held_dir.path().exists(),
            "both worktree directories survive the dry run"
        );
    }

    #[test]
    fn report_counts_paths_bytes_and_event_metadata() {
        let registry = WorktreeRegistry::new();
        let eligible_dir = fixture_tree();
        let held_dir = fixture_tree();
        registry
            .register(record(eligible_dir.path(), 30))
            .expect("register works");
        registry
            .register(record(held_dir.path(), 1))
            .expect("register works");
        let probe = FakeProbe::new()
            .with(
                &key(eligible_dir.path()),
                false,
                true,
                false,
                false,
                false,
                100,
                &[],
            )
            .with(
                &key(held_dir.path()),
                false,
                true,
                false,
                false,
                false,
                200,
                &[],
            );

        let report = dry_run_worktree_reaper(&registry, &probe, NOW);
        assert_eq!(report.eligible_count(), 1);
        assert_eq!(report.held_count(), 1);
        assert_eq!(
            report.eligible_paths(),
            vec![key(eligible_dir.path()).as_str()]
        );
        assert_eq!(report.eligible_bytes(), 100);

        let event = reaper_report_event(&report);
        assert_eq!(event.id, format!("wt-reaper-{NOW}"));
        assert_eq!(
            event.metadata.get("mode").map(String::as_str),
            Some("dry-run")
        );
        assert_eq!(
            event.metadata.get("eligible_count").map(String::as_str),
            Some("1")
        );
        assert_eq!(
            event.metadata.get("held_count").map(String::as_str),
            Some("1")
        );
        assert!(
            event
                .metadata
                .get("entries")
                .is_some_and(|s| s.contains(key(eligible_dir.path()).as_str())),
            "event carries per-entry verdicts with sizes+reasons"
        );
    }

    #[test]
    fn dir_size_bytes_sums_files_and_skips_symlinks() {
        let dir = fixture_tree();
        // tracked.txt (18 B) + scratch.log (9 B) = 27 B, zero skips.
        assert_eq!(
            dir_size_bytes(dir.path()),
            DirSizeOutcome {
                bytes: 27,
                errors: 0
            }
        );
        // A missing root is one counted skip, not a silent zero.
        assert_eq!(
            dir_size_bytes(&dir.path().join("missing")),
            DirSizeOutcome {
                bytes: 0,
                errors: 1
            }
        );
    }

    #[test]
    fn partial_size_surfaces_error_count_in_entry_and_event() {
        let registry = WorktreeRegistry::new();
        let dir = fixture_tree();
        registry
            .register(record(dir.path(), 30))
            .expect("register works");
        // Every gate passes, but the size walk skipped 2 entries.
        let probe = FakeProbe::new().with_size_errors(
            &key(dir.path()),
            false,
            true,
            false,
            false,
            false,
            27,
            2,
            &[],
        );

        let report = dry_run_worktree_reaper(&registry, &probe, NOW);
        let entry = &report.entries[0];
        assert_eq!(entry.size_bytes, 27);
        assert_eq!(entry.size_errors, 2);
        assert!(
            entry
                .reasons
                .iter()
                .any(|r| r.contains("partial sum") && r.contains('2')),
            "partial sums are labelled, never reported as fact: {entry:?}"
        );
        let event = reaper_report_event(&report);
        assert!(
            event
                .metadata
                .get("entries")
                .is_some_and(|s| s.contains("size_errors=2")),
            "the event carries the skip count"
        );
    }
}
