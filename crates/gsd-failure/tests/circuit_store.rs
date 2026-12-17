//! Durable breaker store: persistence, atomic overwrite, merge conflict resolution and restore.

use std::fs;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use gsd_failure::{BreakerConfig, BreakerRecord, BreakerRegistry, BreakerStore, CircuitState};

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as u64
}

fn config(threshold: u32, cooldown_ms: u64) -> BreakerConfig {
    BreakerConfig {
        failure_threshold: threshold,
        cooldown: Duration::from_millis(cooldown_ms),
    }
}

fn record(key: &str, state: CircuitState, updated_at: u64, seq: u64) -> BreakerRecord {
    BreakerRecord {
        key: key.to_string(),
        state,
        consecutive_failures: 0,
        failures_total: 1,
        successes_total: 0,
        rejections_total: 0,
        opened_at_unix_ms: if state == CircuitState::Open {
            Some(updated_at)
        } else {
            None
        },
        updated_at_unix_ms: updated_at,
        seq,
    }
}

#[test]
fn save_and_load_round_trip_preserves_open_state_and_counters() {
    let dir = tempfile::tempdir().unwrap();
    let store = BreakerStore::new(dir.path().join("nested").join("breakers.json"));
    let cfg = config(2, 60_000);
    let reg = BreakerRegistry::new(cfg);
    assert!(reg.allow("dep"));
    reg.record_failure("dep");
    reg.record_failure("dep");
    assert_eq!(reg.state("dep"), CircuitState::Open);
    store.save(&reg).unwrap();

    let loaded = store.load().unwrap();
    assert_eq!(loaded.len(), 1);
    assert_eq!(loaded[0].key, "dep");
    assert_eq!(loaded[0].state, CircuitState::Open);
    assert_eq!(loaded[0].failures_total, 2);
    assert!(loaded[0].opened_at_unix_ms.is_some());

    let restored = store.load_into(cfg).unwrap();
    assert_eq!(restored.state("dep"), CircuitState::Open);
    assert!(
        !restored.allow("dep"),
        "restored open state must still deny inside cooldown"
    );
    let snap = restored.snapshot("dep");
    assert_eq!(snap.failures_total, 2);
    assert_eq!(snap.state, CircuitState::Open);
    assert!(snap.remaining_cooldown_ms > 0);
}

#[test]
fn missing_file_is_empty_and_corrupt_file_is_invalid_data() {
    let dir = tempfile::tempdir().unwrap();
    let store = BreakerStore::new(dir.path().join("absent.json"));
    assert!(store.load().unwrap().is_empty());

    fs::write(store.path(), "{not json").unwrap();
    let err = store.load().unwrap_err();
    assert_eq!(err.kind(), std::io::ErrorKind::InvalidData);
    assert!(store.load_into(config(5, 1000)).is_err());
}

#[test]
fn save_overwrites_and_sorts_by_key() {
    let dir = tempfile::tempdir().unwrap();
    let store = BreakerStore::new(dir.path().join("breakers.json"));
    let reg = BreakerRegistry::new(config(2, 1000));
    reg.record_failure("zeta");
    reg.record_failure("alpha");
    store.save(&reg).unwrap();
    let loaded = store.load().unwrap();
    let keys: Vec<&str> = loaded.iter().map(|r| r.key.as_str()).collect();
    assert_eq!(keys, vec!["alpha", "zeta"]);

    reg.reset("zeta");
    store.save(&reg).unwrap();
    let loaded = store.load().unwrap();
    assert_eq!(loaded[1].key, "zeta");
    assert_eq!(loaded[1].failures_total, 0);
    let temp_leftovers: Vec<_> = fs::read_dir(dir.path())
        .unwrap()
        .filter_map(Result::ok)
        .filter(|e| e.file_name().to_string_lossy().ends_with(".tmp"))
        .collect();
    assert!(
        temp_leftovers.is_empty(),
        "atomic save must leave no temp files"
    );
}

#[test]
fn concurrent_saves_from_same_process_each_publish_atomically() {
    use std::sync::Arc;
    let dir = tempfile::tempdir().unwrap();
    let store = Arc::new(BreakerStore::new(dir.path().join("breakers.json")));
    let handles: Vec<_> = (0..8)
        .map(|i| {
            let store = Arc::clone(&store);
            std::thread::spawn(move || {
                for n in 0..20 {
                    let rec = record(
                        &format!("dep-{i}"),
                        CircuitState::Closed,
                        1_000 + n,
                        n,
                    );
                    store.save_records(std::slice::from_ref(&rec)).unwrap();
                }
            })
        })
        .collect();
    for handle in handles {
        handle.join().unwrap();
    }
    // The final file must be one complete payload, never a torn write.
    let loaded = store.load().unwrap();
    assert_eq!(loaded.len(), 1);
    let leftovers: Vec<_> = fs::read_dir(dir.path())
        .unwrap()
        .filter_map(Result::ok)
        .filter(|e| e.file_name().to_string_lossy().ends_with(".tmp"))
        .collect();
    assert!(
        leftovers.is_empty(),
        "concurrent atomic saves must leave no temp files"
    );
}

#[test]
fn merge_keeps_newer_close_over_stale_trip_and_newer_trip_over_stale_close() {
    let stale_trip = record("dep", CircuitState::Open, 1_000, 9);
    let fresh_close = record("dep", CircuitState::Closed, 2_000, 1);
    let merged =
        BreakerRegistry::merge_records(vec![stale_trip.clone()], vec![fresh_close.clone()]);
    assert_eq!(merged.len(), 1);
    assert_eq!(
        merged[0].state,
        CircuitState::Closed,
        "stale trip must not overwrite newer close"
    );

    let newer_trip = record("dep", CircuitState::Open, 3_000, 1);
    let merged = BreakerRegistry::merge_records(vec![fresh_close], vec![newer_trip]);
    assert_eq!(
        merged[0].state,
        CircuitState::Open,
        "newer trip wins over older close"
    );

    // Equal timestamps: the higher sequence wins regardless of argument order.
    let mut low = record("dep", CircuitState::Closed, 5_000, 3);
    low.opened_at_unix_ms = None;
    let mut high = record("dep", CircuitState::Open, 5_000, 4);
    high.opened_at_unix_ms = Some(5_000);
    assert_eq!(
        BreakerRegistry::merge_records(vec![low.clone()], vec![high.clone()])[0].seq,
        4
    );
    assert_eq!(
        BreakerRegistry::merge_records(vec![high], vec![low])[0].seq,
        4
    );
}

#[test]
fn from_records_restores_open_cooldown_then_admits_one_half_open_trial() {
    let now = Instant::now();
    let open = BreakerRecord {
        key: "dep".to_string(),
        state: CircuitState::Open,
        consecutive_failures: 0,
        failures_total: 3,
        successes_total: 1,
        rejections_total: 2,
        opened_at_unix_ms: Some(now_ms()),
        updated_at_unix_ms: now_ms(),
        seq: 4,
    };
    let cfg = config(3, 40);
    let reg = BreakerRegistry::from_records(cfg, &[open]);
    assert_eq!(reg.state("dep"), CircuitState::Open);
    assert!(
        !reg.allow_at("dep", now),
        "open restored record denies inside cooldown"
    );
    let snap = reg.snapshot("dep");
    assert_eq!(snap.failures_total, 3);
    assert_eq!(snap.successes_total, 1);
    assert_eq!(snap.rejections_total, 3);

    let after = now + Duration::from_millis(80);
    assert!(
        reg.allow_at("dep", after),
        "cooldown elapsed admits the first trial"
    );
    assert_eq!(reg.state("dep"), CircuitState::HalfOpen);
    assert!(
        !reg.allow_at("dep", after),
        "only one half-open trial is admitted"
    );
    reg.record_success("dep");
    assert_eq!(reg.state("dep"), CircuitState::Closed);
}

#[test]
fn half_open_record_restores_as_half_open_with_fresh_trial() {
    let mut rec = record("dep", CircuitState::HalfOpen, now_ms(), 2);
    rec.opened_at_unix_ms = None;
    let reg = BreakerRegistry::from_records(config(2, 1000), &[rec]);
    assert_eq!(reg.state("dep"), CircuitState::HalfOpen);
    assert!(reg.allow("dep"));
    assert!(!reg.allow("dep"));
}

#[test]
fn export_round_trip_preserves_snapshots_and_counters() {
    let reg = BreakerRegistry::new(config(5, 60_000));
    assert!(reg.allow("a"));
    reg.record_failure("a");
    reg.record_success("b");
    reg.record_success("b");
    reg.record_failure("c");
    reg.record_failure("c");
    reg.record_failure("c");
    let before = reg.snapshots();
    let records = reg.export_records();
    let restored = BreakerRegistry::from_records(config(5, 60_000), &records);
    let after = restored.snapshots();
    assert_eq!(before.len(), after.len());
    for (b, a) in before.iter().zip(after.iter()) {
        assert_eq!(b.key, a.key);
        assert_eq!(b.state, a.state);
        assert_eq!(b.consecutive_failures, a.consecutive_failures);
        assert_eq!(b.failures_total, a.failures_total);
        assert_eq!(b.successes_total, a.successes_total);
        assert_eq!(b.rejections_total, a.rejections_total);
    }
}
