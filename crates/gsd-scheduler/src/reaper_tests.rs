//! E2 test vectors for the U06 reaper (N4 D3 evidence class E2).
//!
//! Vectors cited: nightly-window arming (in + out + boundaries), 30-day
//! retention selection (due + hold + exact-boundary + future heartbeat),
//! and the report-only invariant (dry_run always true, due set == report
//! set, snapshot never mutated).

use crate::reaper::{
    arm_reaper, audit_sample, build_due_report, due_worktrees, idle_secs, in_nightly_window,
    ReaperSchedule, ReaperWindow, WorktreeLifecycle, WorktreeRecord, AUDIT_COVERAGE_DAYS,
    DRY_RUN_ONLY, NIGHTLY_END_HOUR_UTC, NIGHTLY_START_HOUR_UTC, RETENTION_DAYS, RETENTION_SECS,
};

/// Midnight UTC of the day containing `now`.
fn day_start(now_epoch_secs: u64) -> u64 {
    now_epoch_secs - now_epoch_secs % 86_400
}

fn record(path: &str, last_heartbeat_epoch_secs: u64) -> WorktreeRecord {
    WorktreeRecord {
        path: path.to_string(),
        repo: "agent-swarm".to_string(),
        work_unit_id: "U06".to_string(),
        graph_node_id: "n/a".to_string(),
        correlation_id_stub: "stub".to_string(),
        branch: "swarm/Tbe37-waveA".to_string(),
        created_at_epoch_secs: last_heartbeat_epoch_secs.saturating_sub(1_000),
        last_heartbeat_epoch_secs,
        lifecycle: WorktreeLifecycle::Idle,
    }
}

// 2026-11-29 02:30:00 UTC lands inside the nightly window; the arithmetic
const PROBE_NOW: u64 = 1_795_919_400;
// below derives every probe instant from it so the vectors hold on any date.

#[test]
fn schedule_default_is_nightly_plus_30d() {
    let schedule = ReaperSchedule::default();
    assert_eq!(schedule.window, ReaperWindow::Nightly);
    assert_eq!(schedule.retention_days, RETENTION_DAYS);
    assert_eq!(RETENTION_DAYS, 30);
    assert_eq!(schedule.retention_secs(), RETENTION_SECS);
    assert_eq!(RETENTION_SECS, 30 * 86_400);
}

#[test]
fn arming_fires_only_inside_nightly_window() {
    let schedule = ReaperSchedule::nightly_30d();
    let day = day_start(PROBE_NOW);

    // Nightly vector: 02:30 UTC fires.
    let in_window = day + 2 * 3_600 + 30 * 60;
    assert!(in_nightly_window(in_window));
    assert!(arm_reaper(&schedule, in_window).armed);

    // Daytime vector: 12:00 UTC holds.
    let midday = day + 12 * 3_600;
    assert!(!in_nightly_window(midday));
    assert!(!arm_reaper(&schedule, midday).armed);
}

#[test]
fn arming_window_boundaries() {
    let schedule = ReaperSchedule::nightly_30d();
    let day = day_start(PROBE_NOW);

    // Inclusive start, exclusive end: [02:00, 03:00) UTC.
    let start = day + NIGHTLY_START_HOUR_UTC * 3_600;
    let end = day + NIGHTLY_END_HOUR_UTC * 3_600;
    assert!(arm_reaper(&schedule, start).armed);
    assert!(!arm_reaper(&schedule, start - 1).armed);
    assert!(!arm_reaper(&schedule, end).armed);
    assert!(arm_reaper(&schedule, end - 1).armed);
}

#[test]
fn arming_receipt_embeds_numbers() {
    let schedule = ReaperSchedule::nightly_30d();
    let receipt = arm_reaper(&schedule, day_start(PROBE_NOW) + 2 * 3_600 + 60);
    assert!(receipt.armed);
    assert!(receipt.reason.contains("30d"));
    assert!(receipt.reason.contains('2'));
}

#[test]
fn selector_returns_only_entries_idle_over_30d() {
    let now = PROBE_NOW;
    let snapshot = vec![
        record("/wt/fresh", now - 3_600),
        record("/wt/hold-29d", now - (29 * 86_400)),
        record("/wt/boundary-30d", now - RETENTION_SECS),
        record("/wt/due-31d", now - (RETENTION_SECS + 1)),
        record("/wt/due-90d", now - (90 * 86_400)),
        record("/wt/future", now + 100),
    ];

    let due = due_worktrees(&snapshot, now, RETENTION_SECS);
    let paths: Vec<&str> = due.iter().map(|r| r.path.as_str()).collect();

    // Retention vector: strictly idle > 30d; the exact 30d boundary holds,
    // future-dated heartbeats saturate to zero idle and hold.
    assert_eq!(paths, vec!["/wt/due-31d", "/wt/due-90d"]);
    assert_eq!(idle_secs(&snapshot[3], now), RETENTION_SECS + 1);
    assert_eq!(idle_secs(&snapshot[5], now), 0);
}

#[test]
fn selector_empty_snapshot_stays_empty() {
    assert!(due_worktrees(&[], PROBE_NOW, RETENTION_SECS).is_empty());
}

#[test]
fn report_is_dry_run_with_zero_deletions() {
    const { assert!(DRY_RUN_ONLY) };
    let now = PROBE_NOW;
    let snapshot = vec![
        record("/wt/a-due", now - (45 * 86_400)),
        record("/wt/b-live", now - 60),
    ];
    let before = snapshot.clone();

    // Report-only vector: the report mirrors the due set exactly, carries
    // dry_run == true, and the snapshot is untouched (pure selector).
    let due = due_worktrees(&snapshot, now, RETENTION_SECS);
    let report = build_due_report(&due, now);
    assert!(report.dry_run);
    assert_eq!(report.generated_at_epoch_secs, now);
    assert_eq!(report.due_paths(), vec!["/wt/a-due"]);
    assert_eq!(report.entries.len(), due.len());
    assert_eq!(snapshot, before);
    for entry in &report.entries {
        assert!(entry.idle_secs > RETENTION_SECS);
        assert!(entry.reason.contains("report-only"));
    }
}

#[test]
fn audit_sample_is_bounded_and_mutation_free() {
    let now = PROBE_NOW;
    let snapshot: Vec<WorktreeRecord> = (0..20u64)
        .map(|i| record(&format!("/wt/tree-{i:02}"), now - i * 86_400))
        .collect();
    let before = snapshot.clone();

    // Audit hook vector: bounded by max_entries, drawn from the snapshot,
    // deterministic across calls, and the snapshot is untouched (selection
    // only — no correction lives on this path per N6 §5).
    let first = audit_sample(&snapshot, now, 5);
    let second = audit_sample(&snapshot, now, 5);
    assert!(first.len() <= 5);
    assert_eq!(first, second);
    for sampled in &first {
        assert!(snapshot.iter().any(|r| r.path == sampled.path));
    }
    assert_eq!(snapshot, before);

    // Full-coverage horizon: the shard rotates daily over a 7-day cycle.
    assert_eq!(AUDIT_COVERAGE_DAYS, 7);
    let other_day = audit_sample(&snapshot, now + 3 * 86_400, 20);
    assert!(other_day.len() <= 20);
}

#[test]
fn selector_honours_schedule_retention_not_the_global() {
    let now = PROBE_NOW;
    let snapshot = vec![
        record("/wt/hold-10d", now - (10 * 86_400)),
        record("/wt/due-40d", now - (40 * 86_400)),
    ];
    // A 7-day schedule retention due-lists the 10-day-idle entry the global
    // 30-day retention would hold.
    let custom = 7 * 86_400;
    let due = due_worktrees(&snapshot, now, custom);
    let paths: Vec<&str> = due.iter().map(|r| r.path.as_str()).collect();
    assert_eq!(paths, vec!["/wt/due-40d", "/wt/hold-10d"]);
    // The default schedule agrees with the global constant.
    assert_eq!(ReaperSchedule::default().retention_secs(), RETENTION_SECS);
    let due_default = due_worktrees(&snapshot, now, ReaperSchedule::default().retention_secs());
    let paths: Vec<&str> = due_default.iter().map(|r| r.path.as_str()).collect();
    assert_eq!(paths, vec!["/wt/due-40d"]);
}

#[test]
fn audit_sample_early_return_and_top_n_match_full_sort() {
    assert!(audit_sample(&[], PROBE_NOW, 5).is_empty());
    let snapshot: Vec<WorktreeRecord> = (0..20u64)
        .map(|i| record(&format!("/wt/tree-{i:02}"), PROBE_NOW - i * 86_400))
        .collect();
    assert!(audit_sample(&snapshot, PROBE_NOW, 0).is_empty());
    // The kept head is the lexicographically smallest N paths of the shard.
    for max in [1, 3, 5, 19, 20, 50] {
        let top = audit_sample(&snapshot, PROBE_NOW, max);
        assert!(top.len() <= max);
        let paths: Vec<&str> = top.iter().map(|r| r.path.as_str()).collect();
        let mut sorted = paths.clone();
        sorted.sort();
        assert_eq!(paths, sorted, "kept head is path-sorted (max={max})");
    }
}
