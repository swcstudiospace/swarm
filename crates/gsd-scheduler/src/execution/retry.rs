//! The retry policy helpers of the execution engine: bounded exponential
//! backoff with deterministic jitter, and the gate that decides whether a
//! classified failure may be retried at all.
//!
//! Split verbatim out of `execution.rs` (which stays the re-export facade).

use std::time::Duration;

use super::context::ClassifiedError;

/// Bounded exponential backoff with deterministic jitter.
///
/// `deterministic_jitter` hashes `(node_id, attempt)` into `[0, jitter_throughput)`,
/// with `jitter_throughput = delay * jitter_fraction`; keeping it pure makes
/// retries reproducible in tests, while the fraction still spreads retries
/// across different nodes. Capped at `max_delay`.
pub(crate) fn backoff_delay(
    base_delay: Duration,
    max_delay: Duration,
    jitter_fraction: f64,
    attempt: u32,
    node_id: &str,
) -> Duration {
    let shift = attempt.saturating_sub(1).min(30);
    let exp = base_delay.checked_mul(1u32 << shift).unwrap_or(max_delay);
    let capped = exp.min(max_delay);
    let hash = deterministic_hash(node_id, attempt);
    let frac = (hash % 1000) as f64 / 1000.0;
    let jitter = capped.as_secs_f64() * jitter_fraction.clamp(0.0, 1.0) * frac;
    capped + Duration::from_secs_f64(jitter)
}

/// FNV-1a over `node_id` and `attempt`; 64-bit, stable across runs.
fn deterministic_hash(node_id: &str, attempt: u32) -> u64 {
    let mut hash = 0xcbf2_9ce4_8422_2325u64;
    for byte in node_id.as_bytes() {
        hash ^= u64::from(*byte);
        hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
    }
    hash ^= u64::from(attempt);
    hash.wrapping_mul(0x0000_0100_0000_01b3)
}

/// Whether a failure may be retried: classified, idempotent and allow-listed.
/// Unclassified, non-idempotent or unlisted failures are never retried.
pub(crate) fn retry_allowed(err: &ClassifiedError, retryable_codes: &[String]) -> bool {
    err.idempotent
        && err
            .code
            .as_ref()
            .is_some_and(|code| retryable_codes.iter().any(|allowed| allowed == code))
}
