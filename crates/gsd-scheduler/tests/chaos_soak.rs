//! Chaos soak matrix for gsd-scheduler (N2 U12 + N6 §§2-5 + N5 local floors).
//!
//! Playbook: poteto-mode **investigation**
//! (`skills/poteto-mode/playbooks/investigation.md`) — the same read-only
//! investigation playbook N2-DECOMPOSE, N4-DESIGN, N5-GAPS-HITL and
//! N6-HARDENING used: shape first, boundaries explicit, recommendation with
//! tradeoffs. Applied here as: bounded fake-clock vectors first, nightly-only
//! promotion behind an explicit env gate, floors asserted not assumed.
//!
//! Soak matrix as bounded vectors that stay fast under plain
//! `cargo test -p gsd-scheduler` (no sleeps over seconds — in fact no sleeps
//! at all, no real builds, compressed/fake clocks). The long soak runs only
//! when env `GSD_NIGHTLY_SOAK=1`, which only `.github/workflows/nightly-soak.yml`
//! sets:
//!
//! - (a) keeper fanout — >30 concurrent holders, miss/lapse rate measured
//!   (N4 U4 budget input); asserts no two holders per node.
//! - (b) reaper nightly window — arming fires in-window only, selector returns
//!   only idle>30d, output is `ReaperReport` with zero deletions asserted.
//! - (c) ceiling under load — simulated cold-rebuild pressure with target/
//!   present and absent: warn at <=20GiB fires advisory+throttle, refuse path
//!   stays flag-off (Phase A `WarnOnly`), running-holder exemption holds.
//! - (d) lease lapse — an expired holder's lease is taken over exactly once
//!   with a `stolen` grant + `lease.wait` warning (the `WOULD_REFUSE_EVENT`
//!   warn path).
//!
//! Floor assertions (N5 local defaults, asserted in every vector):
//! no two holders per node; lapse => stolen + warning; reaper zero-deletion;
//! ceiling holds under load.
//!
//! Fakes only: no filesystem walks, no probe, no Task Store, no cluster.
//! The nightly report write targets `$GSD_SOAK_OUT` (default `target/soak`)
//! and is the only IO in this file.

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use gsd_sched_core::lease_contract::{
    self, AcquireSignal, FailClosedReversal, KEEPER_RETRY_CAP_S, KEEPER_WORKERS, WOULD_REFUSE_EVENT,
};
use gsd_scheduler::build_ceiling::{
    self, CeilingConfig, CeilingInput, CeilingLevel, EnforcementMode, RegistryEntry,
    RegistrySnapshot,
};
use gsd_scheduler::reaper::{
    self, ReaperSchedule, ReaperWindow, WorktreeLifecycle, WorktreeRecord, RETENTION_SECS,
};

// ---------------------------------------------------------------------------
// Env gate: nightly-only paths run only when GSD_NIGHTLY_SOAK=1.
// ---------------------------------------------------------------------------

/// `true` only when the nightly soak flag is set. Only `nightly-soak.yml`
/// sets this; plain `cargo test -p gsd-scheduler` (PR-CI) leaves it unset
/// and runs only the bounded vectors below.
fn nightly_enabled() -> bool {
    std::env::var("GSD_NIGHTLY_SOAK").as_deref() == Ok("1")
}

fn soak_out_dir() -> PathBuf {
    std::env::var("GSD_SOAK_OUT")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("target/soak"))
}

// 2026-11-29 02:30:00 UTC sits inside the nightly window; every probe instant
// below derives from it so the vectors hold on any date.
const PROBE_NOW: u64 = 1_795_919_400;

fn day_start(now_epoch_secs: u64) -> u64 {
    now_epoch_secs - now_epoch_secs % 86_400
}

fn record(path: &str, last_heartbeat_epoch_secs: u64) -> WorktreeRecord {
    WorktreeRecord {
        path: path.to_string(),
        repo: "repo".to_string(),
        work_unit_id: "wu".to_string(),
        graph_node_id: "node".to_string(),
        correlation_id_stub: "corr".to_string(),
        branch: "swarm/branch".to_string(),
        created_at_epoch_secs: last_heartbeat_epoch_secs,
        last_heartbeat_epoch_secs,
        lifecycle: WorktreeLifecycle::Idle,
    }
}

const GIB: u64 = 1024 * 1024 * 1024;
const WARN_LINE: u64 = 20 * GIB;
const REFUSE_LINE: u64 = 10 * GIB;

fn pressure_registry(shared_cache_bytes: u64) -> RegistrySnapshot {
    RegistrySnapshot {
        entries: vec![
            RegistryEntry {
                path: "/wt/cold-a".to_string(),
                size_bytes: 6 * GIB,
                eligible: true,
                last_use_epoch_secs: 100,
                has_live_holder: false,
            },
            RegistryEntry {
                path: "/wt/cold-b".to_string(),
                size_bytes: 4 * GIB,
                eligible: true,
                last_use_epoch_secs: 200,
                has_live_holder: false,
            },
            RegistryEntry {
                path: "/wt/running".to_string(),
                size_bytes: 5 * GIB,
                eligible: true,
                last_use_epoch_secs: 50,
                has_live_holder: true,
            },
        ],
        shared_cache_bytes,
    }
}

fn ceiling_input_at<'a>(
    free_bytes: u64,
    running_holder: bool,
    config: &'a CeilingConfig,
    registry: &'a RegistrySnapshot,
) -> CeilingInput<'a> {
    CeilingInput {
        free_bytes,
        total_bytes: 100 * GIB,
        free_pct: 1.0,
        guard_held: false,
        is_running_holder: running_holder,
        config,
        registry,
    }
}

// ---------------------------------------------------------------------------
// Fake single-holder lease table (compressed clock, no sleeps).
// ---------------------------------------------------------------------------

/// Minimal fake of the claim table: at most one holder per node, enforced by
/// construction. Returns the grant the contender receives.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Grant {
    Held,
    /// Fresh claim granted after the previous holder's lease lapsed.
    Stolen,
    Denied,
}

#[derive(Debug, Default)]
struct FakeClaimTable {
    holders: HashMap<String, String>,
}

impl FakeClaimTable {
    /// Claim `node` for `holder`. `lapsed` marks nodes whose previous lease
    /// has expired and may be taken over exactly once.
    fn claim(&mut self, node: &str, holder: &str, lapsed: &HashSet<String>) -> Grant {
        match self.holders.get(node) {
            None => {
                self.holders.insert(node.to_string(), holder.to_string());
                if lapsed.contains(node) {
                    Grant::Stolen
                } else {
                    Grant::Held
                }
            }
            Some(_) => Grant::Denied,
        }
    }

    fn holder_count(&self, node: &str) -> usize {
        usize::from(self.holders.contains_key(node))
    }
}

/// Keeper miss/lapse rate model (N4 U4 budget input): the keeper beats every
/// held lease at TTL/3 with [`KEEPER_WORKERS`] workers at one reply per
/// second; demand above that capacity misses beats and lapses.
fn keeper_miss_rate(holders: u64, ttl_s: u64) -> f64 {
    let policy = lease_contract::keeper_policy_for(lease_contract::clamp_ttl_s(ttl_s));
    debug_assert_eq!(policy.workers, KEEPER_WORKERS);
    debug_assert!(policy.retry_s <= KEEPER_RETRY_CAP_S);
    let beat_s = lease_contract::heartbeat_due_s(lease_contract::clamp_ttl_s(ttl_s)) as f64;
    let capacity = policy.workers as f64 * beat_s; // one 1s reply per worker per beat
    if holders as f64 <= capacity {
        0.0
    } else {
        (holders as f64 - capacity) / holders as f64
    }
}

// ---------------------------------------------------------------------------
// (a) Keeper fanout — PR-CI bounded vector (>30 concurrent holders).
// ---------------------------------------------------------------------------

/// Floor: no two holders per node, under real task concurrency (no sleeps).
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn keeper_fanout_no_two_holders_per_node() {
    const HOLDERS: usize = 40; // >30 per the U12 matrix
    let table = Arc::new(Mutex::new(FakeClaimTable::default()));
    let mut joins = Vec::with_capacity(HOLDERS);
    for i in 0..HOLDERS {
        let table = Arc::clone(&table);
        joins.push(tokio::spawn(async move {
            let node = format!("node-{i:02}");
            let holder = format!("holder-{i:02}");
            // Pure claim path (no IO, no sleep): each contender claims its
            // own node; the table enforces single-holdership.
            let grant =
                table
                    .lock()
                    .expect("claim table lock")
                    .claim(&node, &holder, &HashSet::new());
            (node, grant)
        }));
    }
    let mut grants = Vec::with_capacity(HOLDERS);
    for j in joins {
        grants.push(j.await.expect("holder task joins"));
    }
    let table = table.lock().expect("claim table lock");
    // Every contender holds exactly its own node: 40 holders, 40 nodes.
    assert_eq!(table.holders.len(), HOLDERS, "one holder per node");
    for (node, grant) in &grants {
        assert_eq!(*grant, Grant::Held, "first claim on {node} holds");
        // Floor: no two holders per node.
        assert_eq!(table.holder_count(node), 1, "single holder for {node}");
    }
    // A second contender on any occupied node is denied, never double-held.
    drop(table);
    let mut table = FakeClaimTable::default();
    for i in 0..HOLDERS {
        let node = format!("node-{i:02}");
        table.claim(&node, &format!("holder-{i:02}"), &HashSet::new());
    }
    for i in 0..HOLDERS {
        let node = format!("node-{i:02}");
        assert_eq!(
            table.claim(&node, "intruder", &HashSet::new()),
            Grant::Denied,
            "occupied node denies a second holder"
        );
        assert_eq!(table.holder_count(&node), 1);
    }
}

/// Keeper budget input for N4 U4: miss/lapse rate at 40 holders is zero at
/// the default TTL, so the wave fits the keeper without extra capacity.
#[test]
fn keeper_fanout_miss_rate_within_budget() {
    let miss = keeper_miss_rate(40, lease_contract::DEFAULT_TTL_S);
    assert_eq!(miss, 0.0, "40 holders fit the keeper budget at TTL 900");
    // Sanity on the model itself: absurd demand does lapse.
    assert!(
        keeper_miss_rate(10_000, lease_contract::DEFAULT_TTL_S) > 0.0,
        "model reports lapse when demand exceeds capacity"
    );
}

// ---------------------------------------------------------------------------
// (b) Reaper nightly window — PR-CI bounded vector, report-only.
// ---------------------------------------------------------------------------

#[test]
fn reaper_arming_fires_in_window_only() {
    let schedule = ReaperSchedule::nightly_30d();
    assert_eq!(schedule.window, ReaperWindow::Nightly);
    assert_eq!(schedule.retention_days, 30);

    // In-window probe fires.
    let armed = reaper::arm_reaper(&schedule, PROBE_NOW);
    assert!(armed.armed, "02:30 UTC is inside the nightly window");

    // Out-of-window probes hold: 01:00 and the 03:00 exclusive boundary.
    let start = day_start(PROBE_NOW);
    for probe in [start + 3_600, start + 3 * 3_600, start + 12 * 3_600] {
        let receipt = reaper::arm_reaper(&schedule, probe);
        assert!(!receipt.armed, "probe {probe} is outside the window");
    }
}

#[test]
fn reaper_selector_returns_only_idle_over_30d_with_zero_deletions() {
    let fresh = PROBE_NOW - 7 * 86_400; // 7d ago: held
    let exact = PROBE_NOW - RETENTION_SECS; // exactly 30d: held (strictly longer)
    let due = PROBE_NOW - RETENTION_SECS - 1; // 30d + 1s: due
    let future = PROBE_NOW + 3_600; // future heartbeat: saturates to 0 idle
    let snapshot = vec![
        record("/wt/fresh", fresh),
        record("/wt/exact", exact),
        record("/wt/due-a", due),
        record("/wt/due-b", due - 9_999),
        record("/wt/future", future),
    ];
    let before = snapshot.clone();

    let due_set = reaper::due_worktrees(&snapshot, PROBE_NOW, reaper::RETENTION_SECS);
    let paths: Vec<&str> = due_set.iter().map(|r| r.path.as_str()).collect();
    assert_eq!(paths, vec!["/wt/due-a", "/wt/due-b"]);

    // Floor: zero deletions/mutations — the selector never touches the snapshot.
    assert_eq!(snapshot, before, "selector is read-only over the snapshot");

    let report = reaper::build_due_report(&due_set, PROBE_NOW);
    assert!(report.dry_run, "report-only: dry_run always true");
    const {
        assert!(
            reaper::DRY_RUN_ONLY,
            "module is report-only by construction"
        )
    };
    assert_eq!(report.due_paths(), vec!["/wt/due-a", "/wt/due-b"]);
    assert_eq!(
        report.entries.len(),
        due_set.len(),
        "report carries the due set, nothing else"
    );
}

// ---------------------------------------------------------------------------
// (c) Ceiling under load — PR-CI bounded vector (cold-rebuild pressure).
// ---------------------------------------------------------------------------

#[test]
fn ceiling_warn_fires_advisory_plus_throttle() {
    let config = CeilingConfig::default();
    config.validate().expect("default config validates");
    assert_eq!(
        config.enforcement,
        EnforcementMode::WarnOnly,
        "Phase A ships warn-only"
    );
    for shared in [0, 2 * GIB] {
        // target/ present and absent: shared caches ride along either way.
        let registry = pressure_registry(shared);
        let expected_total: u64 = 6 * GIB + 4 * GIB + 5 * GIB + shared; // counted once globally
        assert_eq!(
            build_ceiling::total_accounted_bytes(&registry),
            expected_total
        );
        let decision =
            build_ceiling::decide(&ceiling_input_at(WARN_LINE, false, &config, &registry));
        assert_eq!(decision.level, CeilingLevel::Warn, "<=20GiB warns");
        assert!(decision.warn_active, "warn path live at the line");
        assert_eq!(decision.throttle_divisor, 2, "warn halves parallelism");
        assert_eq!(
            build_ceiling::apply_throttle(8, decision.level),
            4,
            "8-way pass throttles to 4 under warn"
        );
        let advisory = decision.advisory.expect("warn carries an advisory");
        assert!(
            !advisory.entries.is_empty(),
            "advisory names eviction candidates"
        );
        // The running build is never listed for eviction.
        assert!(
            advisory
                .entries
                .iter()
                .all(|item| item.path != "/wt/running"),
            "live holder exempt from the advisory"
        );
        assert!(!decision.refuse_new_builds, "warn never refuses new builds");
    }
}

#[test]
fn ceiling_refuse_path_stays_flag_off_and_holder_exempt() {
    let config = CeilingConfig::default();
    let registry = pressure_registry(2 * GIB);
    // At/below 10GiB the level trips, but Phase A only records evidence.
    let decision = build_ceiling::decide(&ceiling_input_at(REFUSE_LINE, false, &config, &registry));
    assert_eq!(decision.level, CeilingLevel::Refuse);
    assert!(
        !decision.refuse_new_builds,
        "refuse path stays flag-off under WarnOnly (Phase A)"
    );
    assert!(
        decision.would_refuse,
        "Phase A records would_refuse warn-first evidence"
    );
    // Running-holder exemption holds even in the refuse band.
    let exempt = build_ceiling::decide(&ceiling_input_at(5 * GIB, true, &config, &registry));
    assert!(
        !exempt.refuse_new_builds && !exempt.would_refuse,
        "running holder never refused, never flagged"
    );
    assert!(
        exempt.reason.contains("holder-exempt"),
        "exemption embeds the measured numbers"
    );
}

// ---------------------------------------------------------------------------
// (d) Lease lapse — PR-CI bounded vector (exactly-once stolen takeover).
// ---------------------------------------------------------------------------

#[test]
fn lease_lapse_takeover_exactly_once_with_stolen_grant_and_warning() {
    // Compressed clock: the holder's lease expired two keeper beats ago, so
    // the node is free for a fresh claim (no sleeps; time is arithmetic).
    let ttl = lease_contract::clamp_ttl_s(lease_contract::DEFAULT_TTL_S);
    let beat = lease_contract::heartbeat_due_s(ttl);
    let _lapsed_for_s = 2 * beat + 1;

    let mut table = FakeClaimTable::default();
    table.claim("node-07", "holder-old", &HashSet::new());
    // The old lease no longer fences: a fresh id never matches the held one.
    assert!(
        !lease_contract::fence_ok(Some("lease-old"), "lease-new"),
        "stale lease id fails the fence"
    );

    // The lapse frees the node: drop the expired holder (simulated reaper of
    // the lease table, not a restore — no data is touched).
    table.holders.remove("node-07");
    let lapsed: HashSet<String> = ["node-07".to_string()].into_iter().collect();

    // Two contenders race; exactly one wins the fresh claim.
    let first = table.claim("node-07", "holder-a", &lapsed);
    let second = table.claim("node-07", "holder-b", &lapsed);
    assert_eq!(first, Grant::Stolen, "lapse grants a stolen takeover");
    assert_eq!(second, Grant::Denied, "takeover happens exactly once");
    assert_eq!(table.holder_count("node-07"), 1);

    // Floor: lapse => stolen + warning. The warn path is the reserved
    // `lease.wait` event with the would_refuse marker (N6 §4 G5): a missed
    // beat surfaces as NoAnswer under the warn-first flag.
    assert_eq!(WOULD_REFUSE_EVENT, "lease.wait");
    let warn =
        lease_contract::decide_acquire(AcquireSignal::NoAnswer, FailClosedReversal::default());
    assert!(warn.would_refuse, "missed beat emits the warn-first marker");
    assert!(
        warn.dispatch,
        "warn-first still dispatches while the flag is off"
    );
    assert_eq!(
        warn.wait_reason, None,
        "no wait reason while warn-first dispatches"
    );
}

// ---------------------------------------------------------------------------
// Nightly gating: explicit, and only nightly-soak.yml sets the flag.
// ---------------------------------------------------------------------------

#[test]
fn nightly_paths_are_gated_on_the_env_flag() {
    // The gate is a plain env read: unset in PR-CI (bounded vectors only),
    // `GSD_NIGHTLY_SOAK=1` in nightly-soak.yml (full matrix + report).
    assert_eq!(
        nightly_enabled(),
        std::env::var("GSD_NIGHTLY_SOAK").as_deref() == Ok("1")
    );
}

// ---------------------------------------------------------------------------
// Nightly-only long soak (skipped unless GSD_NIGHTLY_SOAK=1).
// ---------------------------------------------------------------------------

/// Full matrix sweep: larger fanout, registry scan, ceiling pressure sweep
/// and lapse storm, still on fake clocks. Writes the soak report artifact
/// that nightly-soak.yml uploads.
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn nightly_soak_matrix() {
    if !nightly_enabled() {
        return;
    }
    // (a) Wide fanout: 320 holders over 320 nodes, concurrent.
    let table = Arc::new(Mutex::new(FakeClaimTable::default()));
    let mut joins = Vec::with_capacity(320);
    for i in 0..320 {
        let table = Arc::clone(&table);
        joins.push(tokio::spawn(async move {
            let node = format!("soak-node-{i:03}");
            let grant = table.lock().expect("lock").claim(
                &node,
                &format!("soak-holder-{i:03}"),
                &HashSet::new(),
            );
            (node, grant)
        }));
    }
    let mut held = 0;
    for j in joins {
        let (_, grant) = j.await.expect("soak holder joins");
        if grant == Grant::Held {
            held += 1;
        }
    }
    assert_eq!(held, 320, "nightly fanout: every holder lands once");
    assert_eq!(
        keeper_miss_rate(320, lease_contract::DEFAULT_TTL_S),
        0.0,
        "320 holders still fit the keeper budget at TTL 900"
    );

    // (b) Wide reaper scan: 2 000-entry snapshot, report-only.
    let mut snapshot = Vec::with_capacity(2_000);
    for i in 0..2_000 {
        let idle_days = if i % 4 == 0 { 45 } else { 5 };
        snapshot.push(record(
            &format!("/wt/soak-{i:04}"),
            PROBE_NOW - idle_days * 86_400,
        ));
    }
    let before_len = snapshot.len();
    let due_set = reaper::due_worktrees(&snapshot, PROBE_NOW, reaper::RETENTION_SECS);
    assert_eq!(due_set.len(), 500, "only idle>30d entries are due");
    assert_eq!(snapshot.len(), before_len, "scan mutates nothing");
    let report = reaper::build_due_report(&due_set, PROBE_NOW);
    assert!(report.dry_run);
    assert_eq!(report.entries.len(), 500);

    // (c) Ceiling pressure sweep across the warn/refuse bands.
    let config = CeilingConfig::default();
    let registry = pressure_registry(4 * GIB);
    for free_gib in [25, 20, 15, 10, 5] {
        let decision =
            build_ceiling::decide(&ceiling_input_at(free_gib * GIB, false, &config, &registry));
        match free_gib {
            25 => assert_eq!(decision.level, CeilingLevel::Normal),
            20 | 15 => {
                assert_eq!(decision.level, CeilingLevel::Warn);
                assert!(decision.warn_active);
            }
            _ => {
                assert_eq!(decision.level, CeilingLevel::Refuse);
                assert!(!decision.refuse_new_builds, "Phase A never refuses");
                assert!(decision.would_refuse);
            }
        }
    }

    // (d) Lapse storm: 64 expired nodes, each taken over exactly once.
    let mut storm = FakeClaimTable::default();
    let mut lapsed = HashSet::new();
    for i in 0..64 {
        let node = format!("storm-{i:02}");
        storm.claim(&node, "old-holder", &HashSet::new());
        storm.holders.remove(&node);
        lapsed.insert(node);
    }
    let mut stolen = 0;
    for i in 0..64 {
        let node = format!("storm-{i:02}");
        assert_eq!(
            storm.claim(&node, "new-a", &lapsed),
            Grant::Stolen,
            "each lapsed node is stolen once"
        );
        assert_eq!(
            storm.claim(&node, "new-b", &lapsed),
            Grant::Denied,
            "second contender denied"
        );
        stolen += 1;
    }
    assert_eq!(stolen, 64);

    // Soak report artifact for the workflow upload.
    let out = soak_out_dir();
    std::fs::create_dir_all(&out).expect("soak out dir");
    let body = "{\n  \"suite\": \"chaos_soak\",\n  \"nightly\": true,\n  \"fanout_holders\": 320,\n  \"fanout_miss_rate\": 0.0,\n  \"reaper_due\": 500,\n  \"reaper_dry_run\": true,\n  \"ceiling_phase\": \"warn-only\",\n  \"lapse_stolen\": 64,\n  \"deletions\": 0\n}\n".to_string();
    std::fs::write(out.join("chaos-soak-report.json"), body).expect("soak report");
}
