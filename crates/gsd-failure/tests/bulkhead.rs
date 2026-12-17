//! Bulkhead concurrency limits, typed circuit outcomes and shared-state behavior.

use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::thread;

use gsd_failure::{
    Bulkhead, BulkheadConfig, BulkheadRegistry, BulkheadStatus, CircuitOutcome,
    DEFAULT_BULKHEAD_LIMIT,
};

#[test]
fn limit_is_enforced_and_rejections_are_counted() {
    let b = Bulkhead::new("linear", 2);
    let p1 = b.try_acquire().expect("first slot");
    let p2 = b.try_acquire().expect("second slot");
    assert_eq!(b.in_flight(), 2);
    assert_eq!(b.limit(), 2);
    assert!(b.try_acquire().is_none());
    assert_eq!(b.rejected(), 1);
    drop(p1);
    assert_eq!(b.in_flight(), 1);
    let _p3 = b.try_acquire().expect("slot freed on drop");
    drop(p2);
    assert_eq!(b.in_flight(), 1);
}

#[test]
fn zero_limit_is_treated_as_one_and_default_is_positive() {
    let b = Bulkhead::new("zero", 0);
    assert_eq!(b.limit(), 1);
    let _p = b.try_acquire().unwrap();
    assert!(b.try_acquire().is_none());
    assert_eq!(BulkheadConfig::default().limit, DEFAULT_BULKHEAD_LIMIT);
}

#[test]
fn permit_releases_on_panic_unwind() {
    let b = Bulkhead::new("notion", 1);
    {
        let _p = b.try_acquire().unwrap();
    }
    assert_eq!(b.in_flight(), 0);
    let result = catch_unwind(AssertUnwindSafe(|| {
        let _p = b.try_acquire().unwrap();
        panic!("boom");
    }));
    assert!(result.is_err());
    assert_eq!(b.in_flight(), 0);
    assert!(b.try_acquire().is_some());
}

#[test]
fn registry_isolates_dependencies_and_reports_typed_saturation() {
    let reg = BulkheadRegistry::new();
    reg.configure("alpha", 1);
    reg.configure("beta", 2);
    let a1 = reg.try_acquire("alpha").unwrap();
    match reg.try_acquire("alpha") {
        Err(CircuitOutcome::BulkheadSaturated { dependency, limit }) => {
            assert_eq!(dependency, "alpha");
            assert_eq!(limit, 1);
        }
        other => panic!("expected saturation, got {other:?}"),
    }
    let _b1 = reg.try_acquire("beta").unwrap();
    let _b2 = reg.try_acquire("beta").unwrap();
    assert!(reg.try_acquire("beta").is_err());
    drop(a1);
    assert!(reg.try_acquire("alpha").is_ok());
}

#[test]
fn unknown_dependency_uses_default_limit() {
    let reg = BulkheadRegistry::new();
    let mut permits = Vec::new();
    for _ in 0..DEFAULT_BULKHEAD_LIMIT {
        permits.push(reg.try_acquire("fresh").expect("within default limit"));
    }
    match reg.try_acquire("fresh") {
        Err(CircuitOutcome::BulkheadSaturated { dependency, limit }) => {
            assert_eq!(dependency, "fresh");
            assert_eq!(limit, DEFAULT_BULKHEAD_LIMIT);
        }
        other => panic!("expected saturation, got {other:?}"),
    }
}

#[test]
fn concurrent_threads_never_exceed_the_limit() {
    let reg = Arc::new(BulkheadRegistry::new());
    reg.configure("shared", 4);
    let current = Arc::new(AtomicUsize::new(0));
    let max_seen = Arc::new(AtomicUsize::new(0));
    let mut handles = Vec::new();
    for _ in 0..8 {
        let reg = Arc::clone(&reg);
        let current = Arc::clone(&current);
        let max_seen = Arc::clone(&max_seen);
        handles.push(thread::spawn(move || {
            for _ in 0..100 {
                if let Ok(permit) = reg.try_acquire("shared") {
                    let now = current.fetch_add(1, Ordering::SeqCst) + 1;
                    max_seen.fetch_max(now, Ordering::SeqCst);
                    thread::yield_now();
                    current.fetch_sub(1, Ordering::SeqCst);
                    drop(permit);
                }
            }
        }));
    }
    for h in handles {
        h.join().unwrap();
    }
    assert!(max_seen.load(Ordering::SeqCst) <= 4);
    assert_eq!(reg.bulkhead("shared").in_flight(), 0);
    let snap: Vec<BulkheadStatus> = reg.snapshot();
    assert_eq!(snap.len(), 1);
    assert_eq!(snap[0].dependency, "shared");
    assert_eq!(snap[0].limit, 4);
    assert_eq!(snap[0].in_flight, 0);
}

#[test]
fn circuit_outcome_serializes_snake_case_and_reports_retryability() {
    let allowed = CircuitOutcome::Allowed;
    assert!(!allowed.is_retryable());
    assert_eq!(
        serde_json::to_value(&allowed).unwrap(),
        serde_json::json!("allowed")
    );

    let rejected = CircuitOutcome::RejectedByCircuit {
        dependency: "muse".to_string(),
        retry_after_ms: 1500,
    };
    assert!(rejected.is_retryable());
    let value = serde_json::to_value(&rejected).unwrap();
    assert_eq!(value["rejected_by_circuit"]["dependency"], "muse");
    assert_eq!(value["rejected_by_circuit"]["retry_after_ms"], 1500);

    let saturated = CircuitOutcome::BulkheadSaturated {
        dependency: "linear".to_string(),
        limit: 2,
    };
    let value = serde_json::to_value(&saturated).unwrap();
    assert_eq!(value["bulkhead_saturated"]["limit"], 2);

    let timeout = CircuitOutcome::Timeout {
        dependency: "omp".to_string(),
        ms: 250,
    };
    let value = serde_json::to_value(&timeout).unwrap();
    assert_eq!(value["timeout"]["ms"], 250);
    assert!(timeout.is_retryable());
}

#[test]
fn snapshot_is_sorted_and_outcome_rejected_helpers_match() {
    let reg = BulkheadRegistry::new();
    reg.configure("zeta", 1);
    reg.configure("alpha", 2);
    let names: Vec<String> = reg.snapshot().into_iter().map(|s| s.dependency).collect();
    assert_eq!(names, vec!["alpha", "zeta"]);
    assert_eq!(
        reg.outcome_rejected("muse", 42),
        CircuitOutcome::RejectedByCircuit {
            dependency: "muse".to_string(),
            retry_after_ms: 42
        }
    );
}
