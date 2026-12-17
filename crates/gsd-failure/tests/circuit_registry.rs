//! Integration tests for the keyed circuit-breaker registry.
//!
//! Every time-based assertion passes an explicit [`Instant`] through `allow_at` /
//! `record_failure_at`, so the suite never sleeps.

use std::time::{Duration, Instant};

use gsd_failure::{BreakerConfig, BreakerRegistry, BreakerSnapshot, CircuitState};

/// Builds a config from a threshold and a cooldown in milliseconds.
fn config(failure_threshold: u32, cooldown_ms: u64) -> BreakerConfig {
    BreakerConfig {
        failure_threshold,
        cooldown: Duration::from_millis(cooldown_ms),
    }
}

/// A fresh registry reads closed with zeroed counters and never creates entries on reads.
#[test]
fn closed_default_and_counters() {
    assert_eq!(
        BreakerConfig::default(),
        BreakerConfig {
            failure_threshold: 5,
            cooldown: Duration::from_secs(30),
        }
    );

    let registry = BreakerRegistry::new(config(2, 10_000));
    assert_eq!(registry.config(), config(2, 10_000));

    assert_eq!(registry.state("a"), CircuitState::Closed);
    assert!(registry.snapshots().is_empty());
    assert_eq!(
        registry.snapshot("a"),
        BreakerSnapshot {
            key: "a".to_string(),
            state: CircuitState::Closed,
            consecutive_failures: 0,
            failures_total: 0,
            successes_total: 0,
            rejections_total: 0,
            remaining_cooldown_ms: 0,
        }
    );
    assert!(
        registry.snapshots().is_empty(),
        "read-only calls must not create entries"
    );
    assert_eq!(registry.retry_after_ms("a"), 0);

    assert!(registry.allow("a"));
    let snap = registry.snapshot("a");
    assert_eq!(snap.state, CircuitState::Closed);
    assert_eq!(snap.failures_total, 0);
    assert_eq!(snap.successes_total, 0);
    assert_eq!(snap.rejections_total, 0);
    assert_eq!(snap.remaining_cooldown_ms, 0);

    registry.record_success("a");
    assert_eq!(registry.snapshot("a").successes_total, 1);

    let t0 = Instant::now();
    registry.record_failure_at("a", t0);
    let snap = registry.snapshot("a");
    assert_eq!(snap.state, CircuitState::Closed);
    assert_eq!(snap.consecutive_failures, 1);
    assert_eq!(snap.failures_total, 1);

    // A zero threshold is treated as one when building the state machine.
    let zero = BreakerRegistry::new(config(0, 1_000));
    zero.record_failure_at("z", t0);
    assert_eq!(zero.state("z"), CircuitState::Open);
}

/// The circuit opens exactly at the configured threshold; later denies count as rejections.
#[test]
fn opens_at_threshold_and_counts_rejections() {
    let registry = BreakerRegistry::new(config(3, 10_000));
    let t0 = Instant::now();
    registry.record_failure_at("a", t0);
    registry.record_failure_at("a", t0 + Duration::from_millis(1));
    assert_eq!(registry.state("a"), CircuitState::Closed);
    assert_eq!(registry.snapshot("a").consecutive_failures, 2);

    let opened = t0 + Duration::from_millis(2);
    registry.record_failure_at("a", opened);
    let snap = registry.snapshot("a");
    assert_eq!(snap.state, CircuitState::Open);
    assert_eq!(snap.failures_total, 3);
    assert_eq!(snap.consecutive_failures, 0);

    assert!(!registry.allow_at("a", opened + Duration::from_millis(5_000)));
    let snap = registry.snapshot("a");
    assert_eq!(snap.state, CircuitState::Open);
    assert_eq!(snap.rejections_total, 1);
    assert_eq!(snap.failures_total, 3);
}

/// Denies before the cooldown, admits one trial at expiry, and denies a second concurrent trial.
#[test]
fn cooldown_admits_a_single_trial() {
    let registry = BreakerRegistry::new(config(1, 10_000));
    let t0 = Instant::now();
    registry.record_failure_at("a", t0);
    assert_eq!(registry.state("a"), CircuitState::Open);

    assert!(!registry.allow_at("a", t0 + Duration::from_millis(9_999)));
    let snap = registry.snapshot("a");
    assert_eq!(snap.state, CircuitState::Open);
    assert_eq!(snap.rejections_total, 1);

    let expiry = t0 + Duration::from_millis(10_000);
    assert!(registry.allow_at("a", expiry));
    assert_eq!(registry.state("a"), CircuitState::HalfOpen);

    assert!(
        !registry.allow_at("a", expiry),
        "only one half-open trial call is outstanding at a time"
    );
    let snap = registry.snapshot("a");
    assert_eq!(snap.state, CircuitState::HalfOpen);
    assert_eq!(snap.rejections_total, 2);
}

/// A successful half-open trial closes the circuit and zeroes the consecutive-failure count.
#[test]
fn half_open_trial_success_closes() {
    let registry = BreakerRegistry::new(config(1, 1_000));
    let t0 = Instant::now();
    registry.record_failure_at("a", t0);
    assert!(registry.allow_at("a", t0 + Duration::from_millis(1_000)));
    assert_eq!(registry.state("a"), CircuitState::HalfOpen);

    registry.record_success("a");
    let snap = registry.snapshot("a");
    assert_eq!(snap.state, CircuitState::Closed);
    assert_eq!(snap.consecutive_failures, 0);
    assert_eq!(snap.successes_total, 1);
    assert_eq!(snap.failures_total, 1);
    assert_eq!(snap.remaining_cooldown_ms, 0);
    assert!(registry.allow_at("a", t0 + Duration::from_millis(1_001)));
}

/// A failed half-open trial reopens the circuit and restarts the cooldown at the failure instant.
#[test]
fn half_open_trial_failure_reopens_and_restarts_cooldown() {
    let registry = BreakerRegistry::new(config(1, 10_000));
    let t0 = Instant::now();
    registry.record_failure_at("a", t0);

    let trial_at = t0 + Duration::from_millis(10_000);
    assert!(registry.allow_at("a", trial_at));
    assert_eq!(registry.state("a"), CircuitState::HalfOpen);

    let failed_at = trial_at + Duration::from_millis(1_000);
    registry.record_failure_at("a", failed_at);
    assert_eq!(registry.state("a"), CircuitState::Open);
    assert_eq!(registry.snapshot("a").failures_total, 2);

    assert!(!registry.allow_at("a", failed_at + Duration::from_millis(9_999)));
    assert_eq!(registry.snapshot("a").rejections_total, 1);

    assert!(registry.allow_at("a", failed_at + Duration::from_millis(10_000)));
    assert_eq!(registry.state("a"), CircuitState::HalfOpen);
}

/// Reset zeroes state and counters, remove deletes, snapshots sort by key, and retry_after_ms
/// reports remaining cooldown only while open.
#[test]
fn reset_remove_snapshots_and_retry_after() {
    let registry = BreakerRegistry::new(config(1, 60_000));
    let t0 = Instant::now();
    registry.record_failure_at("b", t0);
    registry.record_success("a");

    let keys: Vec<String> = registry
        .snapshots()
        .into_iter()
        .map(|snap| snap.key)
        .collect();
    assert_eq!(keys, vec!["a".to_string(), "b".to_string()]);

    registry.reset("b");
    let b = registry.snapshot("b");
    assert_eq!(b.state, CircuitState::Closed);
    assert_eq!(b.consecutive_failures, 0);
    assert_eq!(b.failures_total, 0);
    assert_eq!(b.successes_total, 0);
    assert_eq!(b.rejections_total, 0);
    assert_eq!(b.remaining_cooldown_ms, 0);

    registry.reset("c");
    assert_eq!(registry.state("c"), CircuitState::Closed);
    assert_eq!(registry.snapshots().len(), 3);

    registry.remove("b");
    assert_eq!(registry.snapshots().len(), 2);
    assert_eq!(registry.state("b"), CircuitState::Closed);
    assert!(registry.snapshots().iter().all(|snap| snap.key != "b"));
    registry.remove("missing");

    assert_eq!(registry.retry_after_ms("a"), 0);
    assert_eq!(registry.retry_after_ms("missing"), 0);

    registry.record_failure("open");
    let wait = registry.retry_after_ms("open");
    assert!(
        wait > 0 && wait <= 60_000,
        "open key retry_after_ms was {wait}"
    );
    let snap = registry.snapshot("open");
    assert_eq!(snap.state, CircuitState::Open);
    assert!(snap.remaining_cooldown_ms > 0 && snap.remaining_cooldown_ms <= 60_000);

    assert!(registry.allow_at("open", Instant::now() + Duration::from_secs(60)));
    assert_eq!(registry.state("open"), CircuitState::HalfOpen);
    assert_eq!(registry.retry_after_ms("open"), 0);
}

/// Concurrent failures on one key lose no counts and leave a single open entry.
#[test]
fn concurrent_failures_are_counted_exactly() {
    let registry = BreakerRegistry::new(config(5, 30_000));
    let mut handles = Vec::new();
    for _ in 0..8 {
        let registry = registry.clone();
        handles.push(std::thread::spawn(move || {
            for _ in 0..500 {
                registry.record_failure("shared");
            }
        }));
    }
    for handle in handles {
        handle.join().expect("worker thread must not panic");
    }

    let snap = registry.snapshot("shared");
    assert_eq!(snap.key, "shared");
    assert_eq!(snap.state, CircuitState::Open);
    assert_eq!(snap.failures_total, 4_000);
    assert_eq!(registry.snapshots().len(), 1);
}
