//! Thread-safe keyed circuit-breaker registry.
//!
//! Each key owns an independent [`CircuitBreaker`] state machine plus lifetime counters. One
//! [`parking_lot::Mutex`] guards the key map and is held only for the duration of one operation,
//! so concurrent callers on different keys still serialize on that one lock but never block on
//! I/O or user code. Reads ([`BreakerRegistry::state`], [`BreakerRegistry::snapshot`],
//! [`BreakerRegistry::snapshots`], [`BreakerRegistry::retry_after_ms`]) never advance the state
//! machine and, for an absent key, never create an entry.

use std::collections::HashMap;
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use parking_lot::Mutex;

use crate::isolation::{CircuitBreaker, CircuitState};

/// Configuration for a [`BreakerRegistry`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BreakerConfig {
    /// Consecutive failures before a circuit opens. Zero is treated as one when building the
    /// underlying state machine.
    pub failure_threshold: u32,
    /// Time an open circuit waits before admitting a half-open trial call.
    pub cooldown: Duration,
}

impl Default for BreakerConfig {
    fn default() -> Self {
        Self {
            failure_threshold: 5,
            cooldown: Duration::from_secs(30),
        }
    }
}

/// Read-only view of one key's circuit breaker and lifetime counters.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
pub struct BreakerSnapshot {
    /// The registry key this snapshot describes.
    pub key: String,
    /// Current circuit state.
    pub state: CircuitState,
    /// Consecutive failures counted while closed.
    pub consecutive_failures: u32,
    /// Total failures recorded for this key.
    pub failures_total: u64,
    /// Total successes recorded for this key.
    pub successes_total: u64,
    /// Total calls denied because the circuit was open or a trial was already outstanding.
    pub rejections_total: u64,
    /// Milliseconds left in the open cooldown, zero when not open.
    pub remaining_cooldown_ms: u64,
}

/// Durable record of one key's breaker state and counters (the on-disk unit of [`crate::circuit_store`]).
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct BreakerRecord {
    /// The registry key this record describes.
    pub key: String,
    /// Current circuit state.
    pub state: CircuitState,
    /// Consecutive failures counted while closed.
    pub consecutive_failures: u32,
    /// Total failures recorded for this key.
    pub failures_total: u64,
    /// Total successes recorded for this key.
    pub successes_total: u64,
    /// Total calls denied because the circuit was open.
    pub rejections_total: u64,
    /// Wall-clock time (Unix ms) the circuit last opened, when open.
    pub opened_at_unix_ms: Option<u64>,
    /// Wall-clock time (Unix ms) this record was last written.
    pub updated_at_unix_ms: u64,
    /// Monotonic sequence of the last state mutation on this key (tie-breaker for equal timestamps).
    pub seq: u64,
}

/// Unix epoch milliseconds for `time`.
fn unix_ms(time: SystemTime) -> u64 {
    u64::try_from(
        time.duration_since(UNIX_EPOCH)
            .unwrap_or(Duration::ZERO)
            .as_millis(),
    )
    .unwrap_or(u64::MAX)
}

/// Current Unix epoch milliseconds.
fn now_unix_ms() -> u64 {
    unix_ms(SystemTime::now())
}

/// One key's breaker and its lifetime counters.
struct Entry {
    breaker: CircuitBreaker,
    failures_total: u64,
    successes_total: u64,
    rejections_total: u64,
    /// Monotonic sequence of state mutations, persisted with [`BreakerRecord`].
    seq: u64,
}

impl Entry {
    /// A fresh closed entry with zeroed counters.
    fn new(config: BreakerConfig) -> Self {
        // A zero threshold would never open; treat it as one and keep the stored config intact.
        let threshold = config.failure_threshold.max(1);
        Self {
            breaker: CircuitBreaker::new(threshold, config.cooldown),
            failures_total: 0,
            successes_total: 0,
            rejections_total: 0,
            seq: 0,
        }
    }

    /// Rebuilds an entry from a durable record at `now`.
    fn restored(config: BreakerConfig, record: &BreakerRecord, now: Instant) -> Self {
        let threshold = config.failure_threshold.max(1);
        let now_ms = now_unix_ms();
        let opened_at = match record.state {
            CircuitState::Open => {
                let opened_ms = record.opened_at_unix_ms.unwrap_or(now_ms);
                let elapsed_ms = now_ms.saturating_sub(opened_ms);
                let remaining = config
                    .cooldown
                    .saturating_sub(Duration::from_millis(elapsed_ms));
                let recent = config.cooldown.saturating_sub(remaining);
                now.checked_sub(recent)
            }
            CircuitState::Closed | CircuitState::HalfOpen => None,
        };
        let breaker = CircuitBreaker::from_parts(
            threshold,
            config.cooldown,
            record.state,
            record.consecutive_failures,
            opened_at,
            false,
        );
        Self {
            breaker,
            failures_total: record.failures_total,
            successes_total: record.successes_total,
            rejections_total: record.rejections_total,
            seq: record.seq,
        }
    }

    /// Projects this entry into a [`BreakerSnapshot`] at `now`.
    fn snapshot(&self, key: &str, now: Instant) -> BreakerSnapshot {
        BreakerSnapshot {
            key: key.to_string(),
            state: self.breaker.state,
            consecutive_failures: self.breaker.consecutive_failures(),
            failures_total: self.failures_total,
            successes_total: self.successes_total,
            rejections_total: self.rejections_total,
            remaining_cooldown_ms: duration_ms(self.breaker.remaining_cooldown_at(now)),
        }
    }
}

/// Converts a duration to whole milliseconds, saturating at [`u64::MAX`].
fn duration_ms(duration: Duration) -> u64 {
    u64::try_from(duration.as_millis()).unwrap_or(u64::MAX)
}

/// A keyed collection of circuit breakers guarded by one mutex.
///
/// Clone shares the same map; every clone observes the same state.
#[derive(Clone)]
pub struct BreakerRegistry {
    entries: Arc<Mutex<HashMap<String, Entry>>>,
    config: BreakerConfig,
}

impl BreakerRegistry {
    /// Creates an empty registry whose keys use `config`.
    pub fn new(config: BreakerConfig) -> Self {
        Self {
            entries: Arc::new(Mutex::new(HashMap::new())),
            config,
        }
    }

    /// The configuration every key in this registry uses.
    pub fn config(&self) -> BreakerConfig {
        self.config
    }

    /// Whether a call for `key` may proceed now.
    ///
    /// Creates the key as a closed circuit when absent. A denial increments the key's
    /// `rejections_total`.
    pub fn allow(&self, key: &str) -> bool {
        self.allow_at(key, Instant::now())
    }

    /// Whether a call for `key` may proceed at `now`; see [`BreakerRegistry::allow`].
    pub fn allow_at(&self, key: &str, now: Instant) -> bool {
        let mut entries = self.entries.lock();
        let entry = entries
            .entry(key.to_string())
            .or_insert_with(|| Entry::new(self.config));
        entry.seq = entry.seq.saturating_add(1);
        if entry.breaker.attempt_allowed_at(now) {
            true
        } else {
            entry.rejections_total = entry.rejections_total.saturating_add(1);
            false
        }
    }

    /// Records a successful call for `key` now.
    ///
    /// Creates the key as a closed circuit when absent.
    pub fn record_success(&self, key: &str) {
        let mut entries = self.entries.lock();
        let entry = entries
            .entry(key.to_string())
            .or_insert_with(|| Entry::new(self.config));
        entry.seq = entry.seq.saturating_add(1);
        entry.successes_total = entry.successes_total.saturating_add(1);
        entry.breaker.record_success();
    }

    /// Records a failed call for `key` now.
    ///
    /// Creates the key as a closed circuit when absent.
    pub fn record_failure(&self, key: &str) {
        self.record_failure_at(key, Instant::now())
    }

    /// Records a failed call for `key` at `now`; see [`BreakerRegistry::record_failure`].
    pub fn record_failure_at(&self, key: &str, now: Instant) {
        let mut entries = self.entries.lock();
        let entry = entries
            .entry(key.to_string())
            .or_insert_with(|| Entry::new(self.config));
        entry.seq = entry.seq.saturating_add(1);
        entry.failures_total = entry.failures_total.saturating_add(1);
        entry.breaker.record_failure_at(now);
    }

    /// The current state of `key`, reading [`CircuitState::Closed`] for an absent key.
    ///
    /// This is read-only: it never advances the state machine and never creates an entry.
    pub fn state(&self, key: &str) -> CircuitState {
        self.entries
            .lock()
            .get(key)
            .map_or(CircuitState::Closed, |entry| entry.breaker.state)
    }

    /// A snapshot of `key`'s breaker and counters.
    ///
    /// An absent key reads a zeroed closed snapshot carrying `key`; no entry is created.
    pub fn snapshot(&self, key: &str) -> BreakerSnapshot {
        let entries = self.entries.lock();
        match entries.get(key) {
            Some(entry) => entry.snapshot(key, Instant::now()),
            None => BreakerSnapshot {
                key: key.to_string(),
                state: CircuitState::Closed,
                consecutive_failures: 0,
                failures_total: 0,
                successes_total: 0,
                rejections_total: 0,
                remaining_cooldown_ms: 0,
            },
        }
    }

    /// Snapshots of every tracked key, sorted by key.
    pub fn snapshots(&self) -> Vec<BreakerSnapshot> {
        let entries = self.entries.lock();
        let now = Instant::now();
        let mut snapshots: Vec<BreakerSnapshot> = entries
            .iter()
            .map(|(key, entry)| entry.snapshot(key, now))
            .collect();
        snapshots.sort_by(|a, b| a.key.cmp(&b.key));
        snapshots
    }

    /// Replaces `key` with a fresh closed breaker and zeroed counters, creating it if absent.
    pub fn reset(&self, key: &str) {
        let mut entries = self.entries.lock();
        let prev_seq = entries.get(key).map(|entry| entry.seq);
        let mut entry = Entry::new(self.config);
        entry.seq = prev_seq.map_or(1, |seq| seq.saturating_add(1));
        entries.insert(key.to_string(), entry);
    }

    /// Durable records for every tracked key, sorted by key.
    ///
    /// `opened_at_unix_ms` is derived from the breaker's monotonic open instant relative to the
    /// wall clock; `updated_at_unix_ms` is now and `seq` is the key's mutation counter.
    pub fn export_records(&self) -> Vec<BreakerRecord> {
        let entries = self.entries.lock();
        let now = Instant::now();
        let now_ms = now_unix_ms();
        let mut records: Vec<BreakerRecord> = entries
            .iter()
            .map(|(key, entry)| {
                let opened_at_unix_ms = entry.breaker.opened_at().map(|opened| {
                    let ago_ms = duration_ms(now.saturating_duration_since(opened));
                    now_ms.saturating_sub(ago_ms)
                });
                BreakerRecord {
                    key: key.clone(),
                    state: entry.breaker.state,
                    consecutive_failures: entry.breaker.consecutive_failures(),
                    failures_total: entry.failures_total,
                    successes_total: entry.successes_total,
                    rejections_total: entry.rejections_total,
                    opened_at_unix_ms,
                    updated_at_unix_ms: now_ms,
                    seq: entry.seq,
                }
            })
            .collect();
        records.sort_by(|a, b| a.key.cmp(&b.key));
        records
    }

    /// Merges two record sets key by key: the record with the highest
    /// `(updated_at_unix_ms, seq)` wins, so a stale trip never overwrites a newer close.
    /// The result is sorted by key.
    pub fn merge_records(
        existing: Vec<BreakerRecord>,
        incoming: Vec<BreakerRecord>,
    ) -> Vec<BreakerRecord> {
        let mut by_key: HashMap<String, BreakerRecord> = HashMap::new();
        existing
            .into_iter()
            .chain(incoming)
            .for_each(|record| match by_key.get(&record.key) {
                Some(current)
                    if (current.updated_at_unix_ms, current.seq)
                        >= (record.updated_at_unix_ms, record.seq) => {}
                _ => {
                    by_key.insert(record.key.clone(), record);
                }
            });
        let mut out: Vec<BreakerRecord> = by_key.into_values().collect();
        out.sort_by(|a, b| a.key.cmp(&b.key));
        out
    }

    /// Builds a registry from durable records: duplicates are merged (see
    /// [`BreakerRegistry::merge_records`]) and each remaining record restores its key's state
    /// and counters. An open record keeps its remaining cooldown relative to `<= now`.
    pub fn from_records(config: BreakerConfig, records: &[BreakerRecord]) -> Self {
        let merged = Self::merge_records(Vec::new(), records.to_vec());
        let now = Instant::now();
        let entries: HashMap<String, Entry> = merged
            .iter()
            .map(|record| (record.key.clone(), Entry::restored(config, record, now)))
            .collect();
        Self {
            entries: Arc::new(Mutex::new(entries)),
            config,
        }
    }

    /// Removes `key` and its counters from the registry.
    pub fn remove(&self, key: &str) {
        self.entries.lock().remove(key);
    }

    /// Milliseconds before `key` may be tried again.
    ///
    /// Zero unless the key is [`CircuitState::Open`] with cooldown remaining at
    /// [`Instant::now`]. Read-only; an absent key returns zero.
    pub fn retry_after_ms(&self, key: &str) -> u64 {
        let entries = self.entries.lock();
        let now = Instant::now();
        match entries.get(key) {
            Some(entry) if entry.breaker.state == CircuitState::Open => {
                duration_ms(entry.breaker.remaining_cooldown_at(now))
            }
            _ => 0,
        }
    }
}
