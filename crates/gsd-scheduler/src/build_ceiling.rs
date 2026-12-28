//!
//! Playbook: poteto-mode **investigation**
//! (`skills/poteto-mode/playbooks/investigation.md`) — the same read-only
//! investigation playbook N3-BUILD-POLICY, N4-DESIGN, and N6-HARDENING used:
//! read the existing probe/registry evidence, weigh the measured tradeoffs,
//! then port the recommendation here with warn-first rollout. No throughput
//! checkpoint (library unit, fakes only).
//!
//! The ceiling gates *new build admissions only*. It consumes, never
//! duplicates:
//!
//! - P1 thresholds from `gsd-governor::host_health` (same 10/20 GiB defaults,
//!   referenced — [`CeilingConfig::default`] points at the P1 constants, it
//!   does not redeclare the numbers). The P1
//!   `gsd-sched-core::admission` thresholds are asserted equal in tests.
//! - P2 accounting from `gsd-state::worktree_registry` (`size_bytes` per entry,
//!   `eligible_bytes` sums): the admit path polls a [`RegistrySnapshot`]
//!   built from the reaper report. This module never walks the filesystem on
//!   the admit path (O(1) over the polled entries); shared caches
//!   (`~/.cargo`, any future sccache dir) ride in
//!   [`RegistrySnapshot::shared_cache_bytes`] and are counted once globally,
//!   never per worktree.
//!
//! # Semantics (q3 Keep 10/20, N3 §4 table)
//!
//! | Free space | Ceiling (this module) |
//! |---|---|
//! | > 20 GiB | Admit normally ([`CeilingLevel::Normal]) |
//! | ≤ 20 GiB | Warn + LRU eviction *advisory* + halved parallelism ([`CeilingLevel::Warn]) |
//! | ≤ 10 GiB | Refuse-new-builds path *exists* but sits behind [`EnforcementMode`] (default [`EnforcementMode::WarnOnly`], Phase A: warn-only, see N6 §3) |
//!
//! - Running builds (live target-dir lock / lease holder) are always exempt:
//!   never refused, never evicted, never killed. Pass
//!   [`CeilingInput::is_running_holder`] for the candidate under admission.
//! - Guard backstop: a non-empty freeze-guard state file (consumed here as
//!   [`CeilingInput::guard_held`]; the file read itself stays in the P1 probe)
//!   refuses all new builds until empty, regardless of enforcement mode.
//! - Boundary convention: every disk band trips at `<=` (at the line, per
//!   q3). The ceiling and the P1 admission gate share the canonical helper
//!   [`gsd_sched_core::admission::disk_band_for`], so the warn and refuse
//!   lines agree exactly in both gates; parity at the line is pinned by tests.
//! - [`CeilingConfig::validate`] enforces the refuse ≤ warn invariant at
//!   startup with `E-INPUT` on misconfiguration.
//!
//! # Rollout (N6 §3)
//!
//! Phase A ships [`EnforcementMode::WarnOnly`]: the refuse band reports
//! [`CeilingDecision::would_refuse`] (warn-first evidence) instead of
//! refusing. Phase B (`EnforceRefuse`) activates only after dry-run review +
//! explicit follow-up — never by flipping this file silently.

use gsd_failure::{ErrorCode, FailureError};
use gsd_governor::host_health::{
    DEFAULT_DISK_CRITICAL_FREE_BYTES as P1_REFUSE_FREE_BYTES,
    DEFAULT_DISK_WARN_FREE_BYTES as P1_WARN_FREE_BYTES,
};
use gsd_sched_core::admission::{disk_band_for, DiskBand};

/// How the ≤ 10 GiB refuse band is enforced. Phase A ships [`EnforcementMode::WarnOnly`].
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum EnforcementMode {
    /// Observe + advise + throttle, never refuse on disk readings (Phase A).
    #[default]
    WarnOnly,
    /// Refuse new build admissions at/below the refuse line (Phase B:
    /// only after dry-run review + explicit follow-up).
    EnforceRefuse,
}

/// Thresholds of the build ceiling. Thresholds are config, never constants:
/// every limit [`decide`] enforces comes from here. Defaults reference the P1
/// probe constants; they do not redeclare the numbers.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CeilingConfig {
    /// Free root-disk bytes at/below which the ceiling warns, advises
    /// eviction, and halves pass parallelism. Defaults to the P1 warn line.
    pub warn_free_bytes: u64,
    /// Free root-disk bytes at/below which new builds are refused once
    /// [`EnforcementMode::EnforceRefuse`] is armed. Must not exceed
    /// [`Self::warn_free_bytes`]. Defaults to the P1 critical line.
    pub refuse_free_bytes: u64,
    /// Whether the refuse band refuses (Phase B) or only reports
    /// `would_refuse` (Phase A, default).
    pub enforcement: EnforcementMode,
}

impl Default for CeilingConfig {
    fn default() -> Self {
        Self {
            warn_free_bytes: P1_WARN_FREE_BYTES,
            refuse_free_bytes: P1_REFUSE_FREE_BYTES,
            enforcement: EnforcementMode::WarnOnly,
        }
    }
}

impl CeilingConfig {
    /// Checks the config: the refuse threshold must not exceed the warn
    /// threshold. Called at startup; failure is `E-INPUT`.
    ///
    /// # Errors
    ///
    /// Returns `E-INPUT` when `refuse_free_bytes` exceeds `warn_free_bytes`.
    pub fn validate(&self) -> Result<(), FailureError> {
        if self.refuse_free_bytes > self.warn_free_bytes {
            return Err(FailureError::new(
                ErrorCode::Input,
                format!(
                    "refuse_free_bytes must be <= warn_free_bytes ({} > {})",
                    self.refuse_free_bytes, self.warn_free_bytes
                ),
            ));
        }
        Ok(())
    }
}

/// One polled registry entry: the P2 `ReaperEntry` shape (path, `size_bytes`,
/// eligibility) plus the live-holder check that exempts running builds.
/// Sizes arrive from the registry poll — the ceiling never re-walks the
/// filesystem on the admit path.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RegistryEntry {
    /// Worktree root path (registry key).
    pub path: String,
    /// On-disk size in bytes, as recorded by the registry poll.
    pub size_bytes: u64,
    /// P2 verdict: only `Eligible` entries are ever evictable.
    pub eligible: bool,
    /// Last-use time, epoch seconds: LRU order, coldest first.
    pub last_use_epoch_secs: u64,
    /// Live target-dir lock / lease holder: running builds are never evicted.
    pub has_live_holder: bool,
}

/// The admit-path poll: registry entries plus shared caches counted once
/// globally. Built from the P2 reaper report on every pass; `du`-style
/// sampling audits stay on the Nightly loop (N6 §5), never on this path.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct RegistrySnapshot {
    /// One entry per registered worktree.
    pub entries: Vec<RegistryEntry>,
    /// Shared caches (`~/.cargo`, any future sccache dir): counted once
    /// globally, never attributed per worktree.
    pub shared_cache_bytes: u64,
}

/// Quota accounting: Σ entry `size_bytes` plus the shared caches once.
/// Saturating: accounting must never wrap on a lying registry (N6 §5).
pub fn total_accounted_bytes(snapshot: &RegistrySnapshot) -> u64 {
    snapshot
        .entries
        .iter()
        .map(|e| e.size_bytes)
        .fold(snapshot.shared_cache_bytes, |acc, size| {
            acc.saturating_add(size)
        })
}

/// The P2 `eligible_bytes` sum over this poll: Σ `size_bytes` of `Eligible`
/// entries. Reconciles with the reaper report of the same pass.
pub fn eligible_bytes(snapshot: &RegistrySnapshot) -> u64 {
    snapshot
        .entries
        .iter()
        .filter(|e| e.eligible)
        .map(|e| e.size_bytes)
        .fold(0u64, |acc, size| acc.saturating_add(size))
}

/// One eviction candidate in advisory order: what would be evicted + bytes.
/// Same report shape as the P2 reaper report (path, bytes reclaimed, count).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EvictItem {
    /// Worktree path that would be evicted.
    pub path: String,
    /// Bytes that eviction would reclaim.
    pub bytes: u64,
}

/// LRU eviction advisory (Phase A: report-only, zero deletions): what would
/// be evicted, byte counts, entry count. Coldest first by last-use; eligible
/// entries with a live holder are never listed.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EvictionAdvisory {
    /// Candidates in eviction order (coldest first).
    pub entries: Vec<EvictItem>,
    /// Total bytes the advisory would reclaim.
    pub total_bytes: u64,
    /// Number of entries in the advisory (mirrors the P2 report count).
    pub count: usize,
    /// Free-space goal the advisory works toward (just above warn).
    pub goal_free_bytes: u64,
}

/// Plans the advisory: eligible, holder-free entries, coldest first, until
/// projected free space is back above warn (never down to refuse, N3 §5).
/// Advisory-only: performs zero deletions by construction.
pub fn plan_advisory(
    free_bytes: u64,
    warn_free_bytes: u64,
    snapshot: &RegistrySnapshot,
) -> EvictionAdvisory {
    let mut candidates: Vec<&RegistryEntry> = snapshot
        .entries
        .iter()
        .filter(|e| e.eligible && !e.has_live_holder)
        .collect();
    candidates.sort_by(|a, b| {
        a.last_use_epoch_secs
            .cmp(&b.last_use_epoch_secs)
            .then_with(|| a.path.cmp(&b.path))
    });
    let mut reclaimed = 0u64;
    let entries: Vec<EvictItem> = candidates
        .into_iter()
        .map_while(|candidate| {
            (free_bytes.saturating_add(reclaimed) <= warn_free_bytes).then(|| {
                reclaimed = reclaimed.saturating_add(candidate.size_bytes);
                EvictItem {
                    path: candidate.path.clone(),
                    bytes: candidate.size_bytes,
                }
            })
        })
        .collect();
    EvictionAdvisory {
        count: entries.len(),
        total_bytes: reclaimed,
        goal_free_bytes: warn_free_bytes.saturating_add(1),
        entries,
    }
}

/// The ceiling band for one free-space reading. Trips at `<=` (at the line).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CeilingLevel {
    /// Above warn: admit normally.
    Normal,
    /// At/below warn: warn + advisory + halve parallelism.
    Warn,
    /// At/below refuse: refuse path armed (or `would_refuse` in Phase A).
    Refuse,
}

/// Classifies one free-space reading against the config bands. Delegates to
/// the canonical [`disk_band_for`] helper shared with the P1 admission gate,
/// so the warn and refuse lines agree exactly in both gates.
pub fn level_for(free_bytes: u64, config: &CeilingConfig) -> CeilingLevel {
    match disk_band_for(free_bytes, config.warn_free_bytes, config.refuse_free_bytes) {
        DiskBand::Critical => CeilingLevel::Refuse,
        DiskBand::Warn => CeilingLevel::Warn,
        DiskBand::Normal => CeilingLevel::Normal,
    }
}

/// The concurrency divisor of a pass: 2 while warn-or-worse, else 1.
pub fn throttle_divisor(level: CeilingLevel) -> u32 {
    match level {
        CeilingLevel::Normal => 1,
        CeilingLevel::Warn | CeilingLevel::Refuse => 2,
    }
}

/// Halves the effective parallelism of a pass while the warn throttle holds,
/// never below 1.
pub fn apply_throttle(parallel: u32, level: CeilingLevel) -> u32 {
    (parallel / throttle_divisor(level)).max(1)
}

/// The inputs of one ceiling check: the fresh free-space reading, the guard
/// flag from the P1 probe, the candidate's running-holder state, the
/// thresholds, and the polled registry.
#[derive(Debug, Clone, PartialEq)]
pub struct CeilingInput<'a> {
    /// Root filesystem available bytes (P1 probe reading).
    pub free_bytes: u64,
    /// Root filesystem size in bytes (P1 probe reading): the denominator
    /// for the computed `free_pct` fallback when [`Self::free_pct`] is
    /// non-finite.
    pub total_bytes: u64,
    /// `100 * free / total`, for reason lines (P1 probe reading). Must be
    /// finite: [`decide`] substitutes the computed value when it is not.
    pub free_pct: f64,
    /// P1 freeze-guard state file non-empty: backstop, admit nothing new.
    pub guard_held: bool,
    /// The candidate under admission already holds a live build lock/lease:
    /// running builds are always exempt and never killed.
    pub is_running_holder: bool,
    /// The thresholds + enforcement mode in force.
    pub config: &'a CeilingConfig,
    /// The polled registry (entries + shared caches counted once).
    pub registry: &'a RegistrySnapshot,
}
/// Finite `free_pct` for reason lines: a non-finite input (NaN/±inf) can
/// never reach a reason string — it falls back to the computed
/// `100 * free / total`, or `0.0` when the total is unknown.
fn sane_free_pct(free_pct: f64, free_bytes: u64, total_bytes: u64) -> f64 {
    if free_pct.is_finite() {
        free_pct
    } else if total_bytes > 0 {
        100.0 * free_bytes as f64 / total_bytes as f64
    } else {
        0.0
    }
}

/// One ceiling verdict for a candidate: warn/advisory/throttle are live;
/// refusal is gated by [`EnforcementMode`], the running-holder exemption,
/// and the guard backstop. Reasons always embed the measured numbers.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CeilingDecision {
    /// The band the reading falls in.
    pub level: CeilingLevel,
    /// Warn path live (advisory + throttle engaged).
    pub warn_active: bool,
    /// Pass parallelism divisor (2 while warn-or-worse, else 1).
    pub throttle_divisor: u32,
    /// LRU eviction advisory while warn-or-worse (report-only, N3 §5 shape).
    pub advisory: Option<EvictionAdvisory>,
    /// Whether this candidate's new build is refused by the ceiling.
    pub refuse_new_builds: bool,
    /// Phase-A signal: the refuse band tripped but enforcement is
    /// [`EnforcementMode::WarnOnly`], so nothing was refused. Warn-first
    /// evidence for the Phase B review (N6 §3).
    pub would_refuse: bool,
    /// Machine-readable reason embedding the measured numbers.
    pub reason: String,
}

/// Evaluates the ceiling for one candidate: warn/advisory/throttle live at
/// ≤ warn; the refuse path refuses only under
/// [`EnforcementMode::EnforceRefuse`]; running holders are always exempt;
/// a held guard refuses everything new. The ceiling gates new admissions
/// only — it never stops, kills, or evicts a running build.
pub fn decide(input: &CeilingInput<'_>) -> CeilingDecision {
    let level = level_for(input.free_bytes, input.config);
    let free_pct = sane_free_pct(input.free_pct, input.free_bytes, input.total_bytes);
    // Running holders are always exempt: admit-path verdict first, with no
    // LRU advisory built (no wasted work on the admit path) and none
    // attached (nothing is evictable for a holder).
    if input.is_running_holder {
        return CeilingDecision {
            level,
            warn_active: level != CeilingLevel::Normal,
            throttle_divisor: throttle_divisor(level),
            advisory: None,
            refuse_new_builds: false,
            would_refuse: false,
            reason: format!(
                "ceiling:holder-exempt:free_bytes={}:free_pct={:.1}",
                input.free_bytes, free_pct,
            ),
        };
    }
    let warn_active = level != CeilingLevel::Normal;
    let divisor = throttle_divisor(level);
    let advisory = if warn_active {
        Some(plan_advisory(
            input.free_bytes,
            input.config.warn_free_bytes,
            input.registry,
        ))
    } else {
        None
    };

    if input.guard_held {
        return CeilingDecision {
            level,
            warn_active,
            throttle_divisor: divisor,
            advisory,
            refuse_new_builds: true,
            would_refuse: false,
            reason: format!(
                "ceiling:freeze-guard:builds_held=true:free_bytes={}:free_pct={:.1}",
                input.free_bytes, free_pct,
            ),
        };
    }

    if level == CeilingLevel::Refuse {
        if input.config.enforcement == EnforcementMode::EnforceRefuse {
            return CeilingDecision {
                level,
                warn_active,
                throttle_divisor: divisor,
                advisory,
                refuse_new_builds: true,
                would_refuse: false,
                reason: format!(
                    "ceiling:refuse:free_bytes={}:free_pct={:.1}:refuse_bytes={}",
                    input.free_bytes, free_pct, input.config.refuse_free_bytes,
                ),
            };
        }
        return CeilingDecision {
            level,
            warn_active,
            throttle_divisor: divisor,
            advisory,
            refuse_new_builds: false,
            would_refuse: true,
            reason: format!(
                "ceiling:would-refuse:free_bytes={}:free_pct={:.1}:refuse_bytes={}:enforcement=warn-only",
                input.free_bytes, free_pct, input.config.refuse_free_bytes,
            ),
        };
    }

    if level == CeilingLevel::Warn {
        return CeilingDecision {
            level,
            warn_active,
            throttle_divisor: divisor,
            advisory,
            refuse_new_builds: false,
            would_refuse: false,
            reason: format!(
                "ceiling:warn:free_bytes={}:free_pct={:.1}:warn_bytes={}",
                input.free_bytes, free_pct, input.config.warn_free_bytes,
            ),
        };
    }

    CeilingDecision {
        level,
        warn_active,
        throttle_divisor: divisor,
        advisory,
        refuse_new_builds: false,
        would_refuse: false,
        reason: format!(
            "ceiling:normal:free_bytes={}:free_pct={:.1}",
            input.free_bytes, free_pct,
        ),
    }
}

#[cfg(test)]
#[path = "build_ceiling_tests.rs"]
mod build_ceiling_tests;
