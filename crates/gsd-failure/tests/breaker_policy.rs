//! Breaker policy core (Wave 11): validated thresholds listing offending keys, an injectable
//! failure classifier, and classified recording where transient failures trip and permanent
//! errors (4xx/validation/policy/cancellation) never do.

use std::time::{Duration, Instant};

use gsd_failure::breaker_policy::{
    classify_error, record_classified, BreakerPolicyConfig, FailureClass,
};
use gsd_failure::{BreakerConfig, BreakerRegistry, CircuitState, ErrorCode};

#[test]
fn default_policy_is_valid_and_documented_as_non_production_defaults() {
    let policy = BreakerPolicyConfig::default();
    assert_eq!(policy.validate(), Ok(()));
    assert_eq!(policy.window, 10);
    assert_eq!(policy.minimum_samples, 5);
    assert_eq!(policy.consecutive_trip, 3);
    assert_eq!(policy.cooldown_ms, 30_000);
    assert_eq!(policy.probe_count, 1);
}

#[test]
fn validate_lists_every_offending_key() {
    let bad = BreakerPolicyConfig {
        window: 0,
        minimum_samples: 0,
        consecutive_trip: 0,
        cooldown_ms: 0,
        probe_count: 0,
    };
    assert_eq!(
        bad.validate(),
        Err(vec![
            "window".to_string(),
            "minimum_samples".to_string(),
            "consecutive_trip".to_string(),
            "cooldown_ms".to_string(),
            "probe_count".to_string(),
        ])
    );
    let inconsistent = BreakerPolicyConfig {
        window: 4,
        minimum_samples: 5,
        consecutive_trip: 5,
        cooldown_ms: 10,
        probe_count: 20,
    };
    let offending = inconsistent.validate().expect_err("inconsistent policy");
    assert!(offending.contains(&"minimum_samples".to_string()));
    assert!(offending.contains(&"consecutive_trip".to_string()));
    assert!(offending.contains(&"probe_count".to_string()));
    assert!(!offending.contains(&"window".to_string()));
    assert!(!offending.contains(&"cooldown_ms".to_string()));
}

#[test]
fn classifier_maps_transient_permanent_and_internal_codes() {
    for code in [ErrorCode::Timeout, ErrorCode::Dep, ErrorCode::Capacity] {
        let class = classify_error(code);
        assert_eq!(class, FailureClass::Transient);
        assert!(class.trips());
    }
    for code in [ErrorCode::Input, ErrorCode::Contract, ErrorCode::Policy] {
        let class = classify_error(code);
        assert_eq!(class, FailureClass::Permanent);
        assert!(!class.trips());
    }
    assert_eq!(classify_error(ErrorCode::Internal), FailureClass::Internal);
    assert!(!classify_error(ErrorCode::Internal).trips());
}

#[test]
fn transient_failures_trip_while_permanent_errors_never_trip() {
    let registry = BreakerRegistry::new(BreakerConfig {
        failure_threshold: 2,
        cooldown: Duration::from_secs(30),
    });
    let now = Instant::now();
    // Permanent errors (validation/policy/cancellation) record success: circuit stays closed.
    for _ in 0..5 {
        assert!(registry.allow_at("dep", now));
        assert!(!record_classified(
            &registry,
            "dep",
            classify_error(ErrorCode::Input)
        ));
        assert!(!record_classified(
            &registry,
            "dep",
            classify_error(ErrorCode::Contract)
        ));
        assert!(!record_classified(
            &registry,
            "dep",
            classify_error(ErrorCode::Policy)
        ));
    }
    assert_eq!(registry.state("dep"), CircuitState::Closed);
    assert_eq!(registry.snapshot("dep").failures_total, 0);

    // Transient failures trip the breaker at the threshold.
    assert!(registry.allow_at("dep", now));
    assert!(record_classified(
        &registry,
        "dep",
        classify_error(ErrorCode::Timeout)
    ));
    assert_eq!(registry.state("dep"), CircuitState::Closed);
    assert!(registry.allow_at("dep", now));
    assert!(record_classified(
        &registry,
        "dep",
        classify_error(ErrorCode::Dep)
    ));
    assert_eq!(registry.state("dep"), CircuitState::Open);
    assert!(!registry.allow_at("dep", now));
    assert!(registry.allow_at("dep", now + Duration::from_secs(31)));
    assert!(record_classified(
        &registry,
        "dep",
        classify_error(ErrorCode::Capacity)
    ));
    assert_eq!(registry.state("dep"), CircuitState::Open);
}
