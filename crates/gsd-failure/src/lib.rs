//! Failure domain isolation for GSD-Core: error taxonomy, circuit breakers, retry policy.
//!
//! The retry and circuit-breaker behavior runs behind the declared surfaces
//! ([`FailureIsolation::retry`], [`CircuitBreaker`]); dead-letter queues and graceful
//! degradation remain declarations for later phases.

pub mod breaker_policy;
pub mod bulkhead;
pub mod circuit;
pub mod circuit_store;
pub mod error_taxonomy_map;
pub mod isolation;
pub mod panic_guard;
pub mod taxonomy;

pub use breaker_policy::{classify_error, record_classified, BreakerPolicyConfig, FailureClass};
pub use bulkhead::{
    Bulkhead, BulkheadConfig, BulkheadPermit, BulkheadRegistry, BulkheadStatus, CircuitOutcome,
    DEFAULT_BULKHEAD_LIMIT,
};
pub use circuit::{BreakerConfig, BreakerRecord, BreakerRegistry, BreakerSnapshot};
pub use circuit_store::BreakerStore;
pub use error_taxonomy_map::{error_code_from_python, ErrorKind};
pub use isolation::{CircuitBreaker, CircuitState, FailureIsolation, RetryPolicy};
pub use panic_guard::catch_nif;
pub use taxonomy::{ErrorCode, FailureError};
