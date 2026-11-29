//! Unit tests for the build ceiling (fakes only: no fs walks, no probe,
//! registry polls are hand-built [`RegistrySnapshot`] values).

use super::*;
use gsd_governor::host_health::{
    DEFAULT_DISK_CRITICAL_FREE_BYTES as P1_REFUSE, DEFAULT_DISK_WARN_FREE_BYTES as P1_WARN,
};
use gsd_sched_core::admission::{
    BYTES_PER_GIB as SCHED_CORE_GIB, DEFAULT_DISK_CRITICAL_FREE_BYTES as ADMISSION_REFUSE,
    DEFAULT_DISK_WARN_FREE_BYTES as ADMISSION_WARN,
};

const GIB: u64 = 1024 * 1024 * 1024;
const WARN_LINE: u64 = 20 * GIB;
const REFUSE_LINE: u64 = 10 * GIB;

fn test_config() -> CeilingConfig {
    CeilingConfig::default()
}

fn test_registry() -> RegistrySnapshot {
    RegistrySnapshot {
        entries: vec![
            RegistryEntry {
                path: "/wt/cold".to_string(),
                size_bytes: 3 * GIB,
                eligible: true,
                last_use_epoch_secs: 100,
                has_live_holder: false,
            },
            RegistryEntry {
                path: "/wt/warm".to_string(),
                size_bytes: 2 * GIB,
                eligible: true,
                last_use_epoch_secs: 900,
                has_live_holder: false,
            },
            RegistryEntry {
                path: "/wt/held".to_string(),
                size_bytes: 8 * GIB,
                eligible: false,
                last_use_epoch_secs: 50,
                has_live_holder: false,
            },
            RegistryEntry {
                path: "/wt/running".to_string(),
                size_bytes: 5 * GIB,
                eligible: true,
                last_use_epoch_secs: 10,
                has_live_holder: true,
            },
        ],
        shared_cache_bytes: GIB,
    }
}

fn input_at<'a>(
    free_bytes: u64,
    config: &'a CeilingConfig,
    registry: &'a RegistrySnapshot,
) -> CeilingInput<'a> {
    CeilingInput {
        free_bytes,
        total_bytes: 100 * GIB,
        free_pct: 25.0,
        guard_held: false,
        is_running_holder: false,
        config,
        registry,
    }
}

#[test]
fn defaults_reference_p1_thresholds_without_redeclaring() {
    let config = CeilingConfig::default();
    assert_eq!(config.warn_free_bytes, P1_WARN);
    assert_eq!(config.refuse_free_bytes, P1_REFUSE);
    assert_eq!(config.warn_free_bytes, ADMISSION_WARN);
    assert_eq!(config.refuse_free_bytes, ADMISSION_REFUSE);
    assert_eq!(config.warn_free_bytes, WARN_LINE);
    assert_eq!(config.refuse_free_bytes, REFUSE_LINE);
    assert_eq!(P1_WARN, ADMISSION_WARN);
    assert_eq!(P1_REFUSE, ADMISSION_REFUSE);
    assert_eq!(SCHED_CORE_GIB, GIB);
    assert_eq!(config.enforcement, EnforcementMode::WarnOnly);
    config.validate().expect("defaults satisfy refuse <= warn");
}

#[test]
fn misconfiguration_fails_e_input() {
    let bad = CeilingConfig {
        warn_free_bytes: REFUSE_LINE,
        refuse_free_bytes: WARN_LINE,
        enforcement: EnforcementMode::WarnOnly,
    };
    let err = bad.validate().expect_err("warn < refuse must fail");
    assert_eq!(err.code(), ErrorCode::Input);
    assert!(
        err.to_string().starts_with("E-INPUT"),
        "unexpected display: {err}"
    );
}

#[test]
fn boundary_at_warn_line_warns_advises_and_throttles() {
    let config = test_config();
    let registry = test_registry();
    let decision = decide(&input_at(WARN_LINE, &config, &registry));
    assert_eq!(decision.level, CeilingLevel::Warn);
    assert!(decision.warn_active);
    assert!(!decision.refuse_new_builds);
    assert!(!decision.would_refuse);
    assert_eq!(decision.throttle_divisor, 2);
    let advisory = decision.advisory.expect("warn band carries an advisory");
    assert_eq!(advisory.count, advisory.entries.len());
    assert_eq!(
        advisory.total_bytes,
        advisory
            .entries
            .iter()
            .map(|e| e.bytes)
            .fold(0u64, |a, b| { a.saturating_add(b) })
    );
    assert!(
        WARN_LINE.saturating_add(advisory.total_bytes) > WARN_LINE,
        "advisory works back above warn, never down to refuse"
    );
    assert!(
        decision.reason.contains(&WARN_LINE.to_string()),
        "reason embeds the numbers: {}",
        decision.reason
    );
}

#[test]
fn just_above_warn_line_is_normal() {
    let config = test_config();
    let registry = test_registry();
    let decision = decide(&input_at(WARN_LINE + 1, &config, &registry));
    assert_eq!(decision.level, CeilingLevel::Normal);
    assert!(!decision.warn_active);
    assert_eq!(decision.throttle_divisor, 1);
    assert!(decision.advisory.is_none());
    assert!(!decision.refuse_new_builds);
}

#[test]
fn boundary_at_refuse_line_is_would_refuse_under_warn_only() {
    let config = test_config();
    assert_eq!(config.enforcement, EnforcementMode::WarnOnly);
    let registry = test_registry();
    let decision = decide(&input_at(REFUSE_LINE, &config, &registry));
    assert_eq!(decision.level, CeilingLevel::Refuse);
    assert!(decision.warn_active);
    assert!(!decision.refuse_new_builds, "Phase A refuses nothing");
    assert!(decision.would_refuse, "Phase A records warn-first evidence");
    assert_eq!(decision.throttle_divisor, 2);
    assert!(decision.advisory.is_some());
    assert!(
        decision.reason.contains(&REFUSE_LINE.to_string()),
        "reason embeds the numbers: {}",
        decision.reason
    );
}

#[test]
fn just_above_refuse_line_is_warn_not_refuse() {
    let config = test_config();
    let registry = test_registry();
    let decision = decide(&input_at(REFUSE_LINE + 1, &config, &registry));
    assert_eq!(decision.level, CeilingLevel::Warn);
    assert!(!decision.would_refuse);
    assert!(!decision.refuse_new_builds);
}

#[test]
fn refuse_path_refuses_only_when_enforcement_armed() {
    let armed = CeilingConfig {
        enforcement: EnforcementMode::EnforceRefuse,
        ..CeilingConfig::default()
    };
    armed.validate().expect("armed config is valid");
    let registry = test_registry();
    let refused = decide(&input_at(5 * GIB, &armed, &registry));
    assert_eq!(refused.level, CeilingLevel::Refuse);
    assert!(refused.refuse_new_builds);
    assert!(!refused.would_refuse);
    assert!(
        refused.reason.contains(&(5 * GIB).to_string()),
        "reason embeds the numbers: {}",
        refused.reason
    );
}

#[test]
fn running_builds_are_always_exempt_and_never_killed() {
    let armed = CeilingConfig {
        enforcement: EnforcementMode::EnforceRefuse,
        ..CeilingConfig::default()
    };
    let registry = test_registry();
    let mut held_guard = input_at(5 * GIB, &armed, &registry);
    held_guard.guard_held = true;
    held_guard.is_running_holder = true;
    let decision = decide(&held_guard);
    assert!(
        !decision.refuse_new_builds,
        "live lock/lease holder is never refused, even under guard + refuse band"
    );
    assert!(!decision.would_refuse);
    assert!(
        decision.advisory.is_none(),
        "holder-exempt fast path builds no LRU advisory"
    );
    assert!(
        decision.reason.contains("holder-exempt"),
        "exemption is explicit: {}",
        decision.reason
    );
}

#[test]
fn guard_backstop_refuses_everything_new() {
    let config = test_config();
    let registry = test_registry();
    let mut guard = input_at(60 * GIB, &config, &registry);
    guard.guard_held = true;
    let decision = decide(&guard);
    assert_eq!(decision.level, CeilingLevel::Normal);
    assert!(
        decision.refuse_new_builds,
        "non-empty guard state refuses new builds at any free-space level"
    );
    assert!(
        decision.reason.contains("freeze-guard"),
        "reason names the backstop: {}",
        decision.reason
    );
}

#[test]
fn accounting_counts_shared_caches_once_globally() {
    let registry = test_registry();
    let total = total_accounted_bytes(&registry);
    assert_eq!(total, 3 * GIB + 2 * GIB + 8 * GIB + 5 * GIB + GIB);
    let eligible = eligible_bytes(&registry);
    assert_eq!(eligible, 3 * GIB + 2 * GIB + 5 * GIB);
    let empty = RegistrySnapshot::default();
    assert_eq!(total_accounted_bytes(&empty), 0);
    assert_eq!(eligible_bytes(&empty), 0);
}

#[test]
fn advisory_is_lru_order_excludes_holders_and_holds() {
    let registry = test_registry();
    let advisory = plan_advisory(16 * GIB, WARN_LINE, &registry);
    let paths: Vec<&str> = advisory.entries.iter().map(|e| e.path.as_str()).collect();
    assert_eq!(paths, vec!["/wt/cold", "/wt/warm"]);
    assert!(!paths.contains(&"/wt/running"), "live holder never listed");
    assert!(!paths.contains(&"/wt/held"), "ineligible never listed");
    assert_eq!(advisory.count, 2);
    assert_eq!(advisory.total_bytes, 5 * GIB);
}

#[test]
fn throttle_halves_but_never_below_one() {
    assert_eq!(apply_throttle(8, CeilingLevel::Normal), 8);
    assert_eq!(apply_throttle(8, CeilingLevel::Warn), 4);
    assert_eq!(apply_throttle(8, CeilingLevel::Refuse), 4);
    assert_eq!(apply_throttle(1, CeilingLevel::Warn), 1);
    assert_eq!(apply_throttle(0, CeilingLevel::Refuse), 1);
}

#[test]
fn non_finite_free_pct_falls_back_to_computed() {
    let config = test_config();
    let registry = test_registry();
    for bad in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
        let mut input = input_at(20 * GIB, &config, &registry);
        input.free_pct = bad;
        let decision = decide(&input);
        // 20 GiB free of 100 GiB total computes to 20.0 — never NaN/inf.
        assert!(
            decision.reason.contains("free_pct=20.0"),
            "non-finite pct falls back to computed 100*free/total: {}",
            decision.reason
        );
        assert!(
            !decision.reason.contains("NaN") && !decision.reason.contains("inf"),
            "no non-finite text leaks into reasons: {}",
            decision.reason
        );
    }
    // Unknown total degrades to 0.0 rather than leaking NaN.
    let mut input = input_at(20 * GIB, &config, &registry);
    input.free_pct = f64::NAN;
    input.total_bytes = 0;
    let decision = decide(&input);
    assert!(
        decision.reason.contains("free_pct=0.0"),
        "unknown total falls back to 0.0: {}",
        decision.reason
    );
}
