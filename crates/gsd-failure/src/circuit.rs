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
use std::time::{Duration, Instant};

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

/// One key's breaker and its lifetime counters.
struct Entry {
    breaker: CircuitBreaker,
    failures_total: u64,
    successes_total: u64,
    rejections_total: u64,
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
        self.entries
            .lock()
            .insert(key.to_string(), Entry::new(self.config));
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
