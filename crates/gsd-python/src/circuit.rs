//! Keyed circuit-breaker registry bound to Python as `CircuitBreakerRegistry`.
//!
//! The pure logic lives in `gsd-failure::circuit`; this module wraps
//! [`gsd_failure::BreakerRegistry`] behind one `#[pyclass]` and exposes the
//! snapshots as plain dicts so Python callers can inspect breaker state.

use std::time::Duration;

use gsd_failure::{BreakerConfig, BreakerRegistry, BreakerSnapshot, CircuitState};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyDict;

/// Returns the lowercase state label shared with the Rust and Elixir layers.
fn state_str(state: CircuitState) -> &'static str {
    match state {
        CircuitState::Closed => "closed",
        CircuitState::Open => "open",
        CircuitState::HalfOpen => "half_open",
    }
}

/// A dict with the snapshot fields of `snapshot`.
fn snapshot_dict<'py>(py: Python<'py>, snapshot: &BreakerSnapshot) -> PyResult<Bound<'py, PyDict>> {
    let dict = PyDict::new(py);
    dict.set_item("key", snapshot.key.as_str())?;
    dict.set_item("state", state_str(snapshot.state))?;
    dict.set_item("consecutive_failures", snapshot.consecutive_failures)?;
    dict.set_item("failures_total", snapshot.failures_total)?;
    dict.set_item("successes_total", snapshot.successes_total)?;
    dict.set_item("rejections_total", snapshot.rejections_total)?;
    dict.set_item("remaining_cooldown_ms", snapshot.remaining_cooldown_ms)?;
    Ok(dict)
}

/// A thread-safe, keyed circuit-breaker registry mirroring `gsd-failure::BreakerRegistry`.
#[pyclass(name = "CircuitBreakerRegistry", frozen, module = "swarm._native")]
pub(crate) struct PyCircuitBreakerRegistry {
    inner: BreakerRegistry,
}

#[pymethods]
impl PyCircuitBreakerRegistry {
    /// Creates a registry with `failure_threshold` consecutive failures to open and a
    /// `cooldown_ms` wait before a half-open trial is allowed.
    #[new]
    #[pyo3(signature = (failure_threshold=5, cooldown_ms=30_000))]
    fn new(failure_threshold: u32, cooldown_ms: u64) -> PyResult<Self> {
        if failure_threshold == 0 {
            return Err(PyValueError::new_err(
                "E-INPUT: failure_threshold must be >= 1",
            ));
        }
        let config = BreakerConfig {
            failure_threshold,
            cooldown: Duration::from_millis(cooldown_ms),
        };
        Ok(Self {
            inner: BreakerRegistry::new(config),
        })
    }

    /// Admits one call for `key`; `False` means the circuit is open (or awaiting the trial result).
    fn allow(&self, key: &str) -> bool {
        self.inner.allow(key)
    }

    /// Records a successful call for `key`, closing the circuit.
    fn record_success(&self, key: &str) {
        self.inner.record_success(key);
    }

    /// Records a failed call for `key`; opens the circuit at the configured threshold.
    fn record_failure(&self, key: &str) {
        self.inner.record_failure(key);
    }

    /// Current circuit state: `"closed"`, `"open"` or `"half_open"` (read-only).
    fn state(&self, key: &str) -> &'static str {
        state_str(self.inner.state(key))
    }

    /// Remaining cooldown in milliseconds (`0` unless the circuit is open).
    fn retry_after_ms(&self, key: &str) -> u64 {
        self.inner.retry_after_ms(key)
    }

    /// Resets `key` to a closed circuit with zeroed counters.
    fn reset(&self, key: &str) {
        self.inner.reset(key);
    }

    /// Snapshot dict for `key` (read-only; an unknown key reads as a closed zeroed snapshot).
    fn snapshot<'py>(&self, py: Python<'py>, key: &str) -> PyResult<Bound<'py, PyDict>> {
        snapshot_dict(py, &self.inner.snapshot(key))
    }

    /// Snapshot dicts for every tracked key, sorted by key.
    fn snapshots<'py>(&self, py: Python<'py>) -> PyResult<Vec<Bound<'py, PyDict>>> {
        self.inner
            .snapshots()
            .iter()
            .map(|snapshot| snapshot_dict(py, snapshot))
            .collect()
    }
}
