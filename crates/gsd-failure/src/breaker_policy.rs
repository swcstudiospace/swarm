//! Validated breaker policy config and failure classifier (Wave 11 breaker core).

use crate::circuit::BreakerRegistry;
use crate::taxonomy::ErrorCode;

/// Window size (samples) over which failures are evaluated.
pub const DEFAULT_WINDOW: u32 = 10;
/// Minimum samples before the window may trip.
pub const DEFAULT_MINIMUM_SAMPLES: u32 = 5;
/// Consecutive failures required to trip.
pub const DEFAULT_CONSECUTIVE_TRIP: u32 = 3;
/// Cooldown before a half-open probe, in milliseconds.
pub const DEFAULT_COOLDOWN_MS: u64 = 30_000;
/// Probe attempts admitted in half-open.
pub const DEFAULT_PROBE_COUNT: u32 = 1;

/// Validated breaker policy configuration (proposed defaults are non-production; HITL-10).
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct BreakerPolicyConfig {
    /// Evaluation window in samples.
    pub window: u32,
    /// Minimum samples before a trip is allowed.
    pub minimum_samples: u32,
    /// Consecutive transient failures that trip the breaker.
    pub consecutive_trip: u32,
    /// Cooldown in milliseconds before a half-open probe.
    pub cooldown_ms: u64,
    /// Probe attempts admitted in half-open.
    pub probe_count: u32,
}

impl Default for BreakerPolicyConfig {
    fn default() -> Self {
        Self {
            window: DEFAULT_WINDOW,
            minimum_samples: DEFAULT_MINIMUM_SAMPLES,
            consecutive_trip: DEFAULT_CONSECUTIVE_TRIP,
            cooldown_ms: DEFAULT_COOLDOWN_MS,
            probe_count: DEFAULT_PROBE_COUNT,
        }
    }
}

impl BreakerPolicyConfig {
    /// Validates the policy, returning every offending key name on failure.
    pub fn validate(&self) -> Result<(), Vec<String>> {
        let mut offending = Vec::new();
        if self.window == 0 {
            offending.push("window".to_string());
        }
        if self.minimum_samples == 0 || self.minimum_samples > self.window {
            offending.push("minimum_samples".to_string());
        }
        if self.consecutive_trip == 0 || self.consecutive_trip > self.window {
            offending.push("consecutive_trip".to_string());
        }
        if self.cooldown_ms == 0 {
            offending.push("cooldown_ms".to_string());
        }
        if self.probe_count == 0 || self.probe_count > self.consecutive_trip {
            offending.push("probe_count".to_string());
        }
        if offending.is_empty() {
            Ok(())
        } else {
            Err(offending)
        }
    }
}

/// Failure classification for circuit decisions.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FailureClass {
    /// Transient upstream failure: counts toward tripping the breaker.
    Transient,
    /// Caller/validation/policy error: the dependency answered; never trips
    /// and leaves breaker counters untouched.
    Permanent,
    /// Internal fault: never trips and leaves breaker counters untouched.
    Internal,
}

impl FailureClass {
    /// Whether this class counts as a failure for circuit tripping.
    pub fn trips(self) -> bool {
        matches!(self, FailureClass::Transient)
    }
}

/// Classifies a taxonomy code for breaker recording.
///
/// Transient codes (E-TIMEOUT, E-DEP, E-CAPACITY) trip the breaker; validation/policy/contract
/// errors (4xx-class, cancellation) and internal faults never trip it.
pub fn classify_error(code: ErrorCode) -> FailureClass {
    match code {
        ErrorCode::Timeout | ErrorCode::Dep | ErrorCode::Capacity => FailureClass::Transient,
        ErrorCode::Input | ErrorCode::Contract | ErrorCode::Policy => FailureClass::Permanent,
        ErrorCode::Internal => FailureClass::Internal,
    }
}

/// Records a classified outcome against `key`; returns true when a failure was recorded.
/// Non-tripping outcomes are neutral: they neither reset consecutive failures nor
/// inflate success totals.
pub fn record_classified(registry: &BreakerRegistry, key: &str, class: FailureClass) -> bool {
    if class.trips() {
        registry.record_failure(key);
        true
    } else {
        false
    }
}
