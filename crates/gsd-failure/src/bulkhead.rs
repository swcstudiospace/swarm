//! Per-dependency bulkheads and the typed circuit outcomes callers branch on.
//!
//! A [`Bulkhead`] bounds concurrent in-flight calls for one dependency. A [`BulkheadRegistry`]
//! keeps one bulkhead per dependency name and reports saturation as a typed
//! [`CircuitOutcome::BulkheadSaturated`] instead of blocking forever. Permits release on drop,
//! including on panic unwind.

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;

use parking_lot::Mutex;

/// Typed outcome of a guarded dependency call.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
#[serde(rename_all = "snake_case")]
pub enum CircuitOutcome {
    /// The call may proceed.
    Allowed,
    /// The dependency's circuit is open; retry after `retry_after_ms`.
    RejectedByCircuit {
        /// Dependency name.
        dependency: String,
        /// Milliseconds until a trial call may be admitted.
        retry_after_ms: u64,
    },
    /// Every bulkhead slot for the dependency is in use.
    BulkheadSaturated {
        /// Dependency name.
        dependency: String,
        /// Configured concurrency limit.
        limit: usize,
    },
    /// The dependency call exceeded its deadline.
    Timeout {
        /// Dependency name.
        dependency: String,
        /// Deadline in milliseconds.
        ms: u64,
    },
}

impl CircuitOutcome {
    /// Whether retrying later can succeed (every refusal is retryable; [`Allowed`] is not).
    pub fn is_retryable(&self) -> bool {
        !matches!(self, CircuitOutcome::Allowed)
    }
}

/// Default per-dependency concurrency limit.
pub const DEFAULT_BULKHEAD_LIMIT: usize = 8;

/// Configuration for a bulkhead.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BulkheadConfig {
    /// Maximum concurrent in-flight calls (zero is treated as one).
    pub limit: usize,
}

impl Default for BulkheadConfig {
    fn default() -> Self {
        Self {
            limit: DEFAULT_BULKHEAD_LIMIT,
        }
    }
}

/// Shared state of one bulkhead.
#[derive(Debug)]
struct BulkheadInner {
    name: String,
    limit: usize,
    in_flight: Mutex<usize>,
    rejected: AtomicU64,
}

/// A concurrency limiter for one dependency. Cheap to clone; clones share the same slots.
#[derive(Debug, Clone)]
pub struct Bulkhead {
    inner: Arc<BulkheadInner>,
}

impl Bulkhead {
    /// Creates a bulkhead named `name` with `limit` slots (zero is treated as one).
    pub fn new(name: impl Into<String>, limit: usize) -> Self {
        Self {
            inner: Arc::new(BulkheadInner {
                name: name.into(),
                limit: limit.max(1),
                in_flight: Mutex::new(0),
                rejected: AtomicU64::new(0),
            }),
        }
    }

    /// The dependency name.
    pub fn name(&self) -> &str {
        &self.inner.name
    }

    /// The configured slot limit.
    pub fn limit(&self) -> usize {
        self.inner.limit
    }

    /// Current number of in-flight permits.
    pub fn in_flight(&self) -> usize {
        *self.inner.in_flight.lock()
    }

    /// Number of calls refused because every slot was taken.
    pub fn rejected(&self) -> u64 {
        self.inner.rejected.load(Ordering::Relaxed)
    }

    /// Takes one slot, or `None` when the bulkhead is saturated (counting a rejection).
    pub fn try_acquire(&self) -> Option<BulkheadPermit> {
        let mut in_flight = self.inner.in_flight.lock();
        if *in_flight >= self.inner.limit {
            self.inner.rejected.fetch_add(1, Ordering::Relaxed);
            None
        } else {
            *in_flight += 1;
            Some(BulkheadPermit {
                bulkhead: self.clone(),
            })
        }
    }
}

/// An acquired bulkhead slot; releases on drop (including panic unwind).
#[derive(Debug)]
pub struct BulkheadPermit {
    bulkhead: Bulkhead,
}

impl BulkheadPermit {
    /// The bulkhead this permit belongs to.
    pub fn bulkhead(&self) -> &Bulkhead {
        &self.bulkhead
    }
}

impl Drop for BulkheadPermit {
    fn drop(&mut self) {
        let mut in_flight = self.bulkhead.inner.in_flight.lock();
        *in_flight = in_flight.saturating_sub(1);
    }
}

/// One dependency's bulkhead counters, serializable for metrics.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
pub struct BulkheadStatus {
    /// Dependency name.
    pub dependency: String,
    /// Current in-flight permits.
    pub in_flight: usize,
    /// Configured limit.
    pub limit: usize,
    /// Refusals caused by saturation.
    pub rejected: u64,
}

/// Per-dependency bulkhead registry.
#[derive(Debug, Clone, Default)]
pub struct BulkheadRegistry {
    inner: Arc<Mutex<HashMap<String, Bulkhead>>>,
}

impl BulkheadRegistry {
    /// Creates an empty registry.
    pub fn new() -> Self {
        Self::default()
    }

    /// Sets (or replaces) the bulkhead for `dependency` to `limit` slots.
    pub fn configure(&self, dependency: &str, limit: usize) -> Bulkhead {
        let bulkhead = Bulkhead::new(dependency, limit);
        self.inner
            .lock()
            .insert(dependency.to_string(), bulkhead.clone());
        bulkhead
    }

    /// The bulkhead for `dependency`, creating one with the default limit when absent.
    pub fn bulkhead(&self, dependency: &str) -> Bulkhead {
        let mut map = self.inner.lock();
        map.entry(dependency.to_string())
            .or_insert_with(|| Bulkhead::new(dependency, BulkheadConfig::default().limit))
            .clone()
    }

    /// Takes a slot for `dependency`, returning [`CircuitOutcome::BulkheadSaturated`] when full.
    pub fn try_acquire(&self, dependency: &str) -> Result<BulkheadPermit, CircuitOutcome> {
        let bulkhead = self.bulkhead(dependency);
        bulkhead
            .try_acquire()
            .ok_or(CircuitOutcome::BulkheadSaturated {
                dependency: dependency.to_string(),
                limit: bulkhead.limit(),
            })
    }

    /// Builds a [`CircuitOutcome::RejectedByCircuit`] for `dependency`.
    pub fn outcome_rejected(&self, dependency: &str, retry_after_ms: u64) -> CircuitOutcome {
        CircuitOutcome::RejectedByCircuit {
            dependency: dependency.to_string(),
            retry_after_ms,
        }
    }

    /// A sorted snapshot of every configured dependency's counters.
    pub fn snapshot(&self) -> Vec<BulkheadStatus> {
        let map = self.inner.lock();
        let mut out: Vec<BulkheadStatus> = map
            .iter()
            .map(|(dependency, bulkhead)| BulkheadStatus {
                dependency: dependency.clone(),
                in_flight: bulkhead.in_flight(),
                limit: bulkhead.limit(),
                rejected: bulkhead.rejected(),
            })
            .collect();
        out.sort_by(|a, b| a.dependency.cmp(&b.dependency));
        out
    }
}
