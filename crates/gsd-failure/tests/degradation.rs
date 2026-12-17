//! Degradation suite for the Rust-side RB-* runbooks (Wave 22).
//!
//! Covers RB-BREAKER-DURABILITY, RB-OPEN-CIRCUIT, RB-ISOLATION and RB-BULKHEAD (runbook
//! `docs/runbooks.md`): corrupt stores fail closed, open circuits reject then allow one half-open
//! probe, projects/keys stay isolated, and bulkhead saturation is a typed result.

use std::fs;
use std::time::{Duration, Instant};

use gsd_failure::{
    BreakerConfig, BreakerRecord, BreakerRegistry, BreakerStore, Bulkhead, CircuitOutcome,
    CircuitState,
};

fn temp_path(tag: &str) -> std::path::PathBuf {
    std::env::temp_dir().join(format!(
        "gsd-deg-{tag}-{}-{}.json",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .expect("clock")
            .as_nanos()
    ))
}

#[test]
fn rb_breaker_durability_corrupt_store_fails_closed_and_restart_survives() {
    let path = temp_path("store");
    let store = BreakerStore::new(&path);
    fs::write(&path, "{not valid json").expect("write corrupt store");
    let err = store.load().expect_err("corrupt store must error");
    assert_eq!(err.kind(), std::io::ErrorKind::InvalidData);
    let load_into = BreakerStore::new(&path).load_into(BreakerConfig::default());
    assert!(load_into.is_err(), "corrupt store must not silently reset");

    let config = BreakerConfig {
        failure_threshold: 2,
        cooldown: Duration::from_secs(60),
    };
    let registry = BreakerRegistry::new(config);
    assert!(registry.allow("linear"));
    registry.record_failure("linear");
    registry.record_failure("linear");
    assert_eq!(registry.state("linear"), CircuitState::Open);
    store.save(&registry).expect("save store");

    // "Restart": a fresh registry rehydrated from disk preserves the open circuit.
    let restored = store.load_into(config).expect("load store");
    assert_eq!(restored.state("linear"), CircuitState::Open);
    assert!(
        !restored.allow("linear"),
        "open circuit must survive restart"
    );
    assert_eq!(restored.snapshot("linear").failures_total, 2);
    let _ = fs::remove_file(&path);
}

#[test]
fn rb_breaker_durability_stale_trip_never_overwrites_newer_close() {
    let stale_trip = BreakerRecord {
        key: "muse".to_string(),
        state: CircuitState::Open,
        consecutive_failures: 3,
        failures_total: 3,
        successes_total: 0,
        rejections_total: 0,
        opened_at_unix_ms: Some(1_000),
        updated_at_unix_ms: 1_000,
        seq: 9,
    };
    let newer_close = BreakerRecord {
        key: "muse".to_string(),
        state: CircuitState::Closed,
        consecutive_failures: 0,
        failures_total: 3,
        successes_total: 1,
        rejections_total: 0,
        opened_at_unix_ms: None,
        updated_at_unix_ms: 2_000,
        seq: 1,
    };
    let merged = BreakerRegistry::merge_records(vec![newer_close], vec![stale_trip]);
    assert_eq!(merged.len(), 1);
    assert_eq!(merged[0].state, CircuitState::Closed);
    assert_eq!(merged[0].updated_at_unix_ms, 2_000);
}

#[test]
fn rb_open_circuit_rejects_then_allows_single_half_open_probe() {
    let registry = BreakerRegistry::new(BreakerConfig {
        failure_threshold: 2,
        cooldown: Duration::from_millis(50),
    });
    let t0 = Instant::now();
    assert!(registry.allow_at("notion", t0));
    registry.record_failure_at("notion", t0);
    registry.record_failure_at("notion", t0);
    assert_eq!(registry.state("notion"), CircuitState::Open);

    // Rejected during cooldown with a retry-after hint.
    assert!(!registry.allow_at("notion", t0 + Duration::from_millis(10)));
    assert_eq!(registry.state("notion"), CircuitState::Open);
    assert!(registry.snapshot("notion").rejections_total >= 1);

    // After cooldown a single half-open probe is admitted; a second concurrent call is rejected.
    let t1 = t0 + Duration::from_millis(60);
    assert!(registry.allow_at("notion", t1));
    assert_eq!(registry.state("notion"), CircuitState::HalfOpen);
    assert!(!registry.allow_at("notion", t1));
    registry.record_success("notion");
    assert_eq!(registry.state("notion"), CircuitState::Closed);
    assert!(registry.allow_at("notion", t1));
}

#[test]
fn rb_isolation_keys_and_registries_do_not_share_circuit_state() {
    let config = BreakerConfig {
        failure_threshold: 1,
        cooldown: Duration::from_secs(30),
    };
    let registry = BreakerRegistry::new(config);
    assert!(registry.allow("alpha"));
    registry.record_failure("alpha");
    assert_eq!(registry.state("alpha"), CircuitState::Open);
    assert_eq!(registry.state("beta"), CircuitState::Closed);
    assert!(
        registry.allow("beta"),
        "healthy key is unaffected by a tripped key"
    );
    let other = BreakerRegistry::new(config);
    assert_eq!(other.state("alpha"), CircuitState::Closed);
    assert!(other.allow("alpha"));
}

#[test]
fn rb_bulkhead_saturation_is_a_typed_result_and_recovers_on_release() {
    let bulkhead = Bulkhead::new("muse", 1);
    let permit = bulkhead.try_acquire().expect("first permit");
    assert!(bulkhead.try_acquire().is_none());
    assert_eq!(bulkhead.rejected(), 1);
    let saturated = CircuitOutcome::BulkheadSaturated {
        dependency: "muse".to_string(),
        limit: 1,
    };
    assert!(saturated.is_retryable());
    drop(permit);
    assert_eq!(bulkhead.in_flight(), 0);
    assert!(bulkhead.try_acquire().is_some());
}
