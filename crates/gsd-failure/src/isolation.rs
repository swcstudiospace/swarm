//! Failure isolation: circuit breaker, retry policy, and the behavior behind them.
//!
//! The declared surfaces ([`CircuitBreaker`], [`RetryPolicy`], [`FailureIsolation`]) carry their
//! behavior here: the retry entry point runs an operation under a [`RetryPolicy`], and the
//! circuit breaker is a plain state machine over its declared fields. Both follow the crate's
//! error taxonomy ([`crate::taxonomy::ErrorCode`]) and the deadline table
//! ([`crate::error_taxonomy_map::backoff_for`]).

use std::future::Future;
use std::ops::ControlFlow;
use std::time::{Duration, Instant};

use crate::error_taxonomy_map::backoff_for;
use crate::taxonomy::{ErrorCode, FailureError};

/// State of a circuit breaker.
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CircuitState {
    /// Calls flow normally.
    Closed,
    /// Calls are rejected until the cooldown elapses.
    Open,
    /// A limited number of trial calls are allowed.
    HalfOpen,
}

/// Circuit breaker guarding a single dependency.
///
/// The declared fields are the configuration and the observable state; the runtime bookkeeping
/// (consecutive failures, when the circuit opened, the outstanding half-open trial) is private,
/// so construct with [`CircuitBreaker::new`] rather than a struct literal.
///
/// In [`CircuitState::HalfOpen`] exactly one trial call is outstanding at a time: it must be
/// resolved with [`CircuitBreaker::record_success`] or [`CircuitBreaker::record_failure`] before
/// another attempt is allowed. This is the smallest sensible reading of "a limited number of
/// trial calls" (the declarations do not fix the trial count).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CircuitBreaker {
    /// Consecutive failures before the circuit opens.
    pub failure_threshold: u32,
    /// Time the circuit stays open before a trial call is allowed.
    pub cooldown: Duration,
    /// Current circuit state.
    pub state: CircuitState,
    /// Consecutive failures counted while the circuit is closed.
    consecutive_failures: u32,
    /// When the circuit last opened; the cooldown is measured from here.
    opened_at: Option<Instant>,
    /// Whether a half-open trial call has been admitted and not yet resolved.
    trial_outstanding: bool,
}

impl CircuitBreaker {
    /// Creates a closed circuit breaker with the given threshold and cooldown.
    pub fn new(failure_threshold: u32, cooldown: Duration) -> Self {
        Self {
            failure_threshold,
            cooldown,
            state: CircuitState::Closed,
            consecutive_failures: 0,
            opened_at: None,
            trial_outstanding: false,
        }
    }

    /// Rebuilds a breaker from explicit state (used by durable restore).
    pub(crate) fn from_parts(
        failure_threshold: u32,
        cooldown: Duration,
        state: CircuitState,
        consecutive_failures: u32,
        opened_at: Option<Instant>,
        trial_outstanding: bool,
    ) -> Self {
        Self {
            failure_threshold,
            cooldown,
            state,
            consecutive_failures,
            opened_at,
            trial_outstanding,
        }
    }

    /// Number of consecutive failures counted while the circuit has been closed.
    pub fn consecutive_failures(&self) -> u32 {
        self.consecutive_failures
    }

    /// When the circuit last opened, if it has opened since the last close.
    pub fn opened_at(&self) -> Option<Instant> {
        self.opened_at
    }

    /// Time left before an open circuit admits a trial call at `now`.
    ///
    /// Returns [`Duration::ZERO`] unless the circuit is [`CircuitState::Open`]; a closed or
    /// half-open circuit has no cooldown pending.
    pub fn remaining_cooldown_at(&self, now: Instant) -> Duration {
        match self.state {
            CircuitState::Open => {
                let elapsed = self.opened_at.map_or(Duration::ZERO, |opened| {
                    now.saturating_duration_since(opened)
                });
                self.cooldown.saturating_sub(elapsed)
            }
            CircuitState::Closed | CircuitState::HalfOpen => Duration::ZERO,
        }
    }

    /// Whether a half-open trial call has been admitted and not yet resolved.
    pub fn is_trial_outstanding(&self) -> bool {
        self.trial_outstanding
    }

    /// Whether a call may proceed at `now`, moving the circuit to [`CircuitState::HalfOpen`] once
    /// an open circuit's cooldown has elapsed (the move itself admits the trial call). Use
    /// [`CircuitBreaker::attempt_allowed`] for the current wall clock.
    pub fn attempt_allowed_at(&mut self, now: Instant) -> bool {
        match self.state {
            CircuitState::Closed => true,
            CircuitState::Open => {
                let elapsed = now.saturating_duration_since(self.opened_at.unwrap_or(now));
                if elapsed >= self.cooldown {
                    self.state = CircuitState::HalfOpen;
                    self.trial_outstanding = true;
                    true
                } else {
                    false
                }
            }
            CircuitState::HalfOpen => {
                if self.trial_outstanding {
                    false
                } else {
                    self.trial_outstanding = true;
                    true
                }
            }
        }
    }

    /// Whether a call may proceed now; see [`CircuitBreaker::attempt_allowed_at`].
    pub fn attempt_allowed(&mut self) -> bool {
        self.attempt_allowed_at(Instant::now())
    }

    /// Records a successful call: the circuit closes from any state and the failure count and
    /// the half-open trial reset.
    pub fn record_success(&mut self) {
        self.state = CircuitState::Closed;
        self.consecutive_failures = 0;
        self.opened_at = None;
        self.trial_outstanding = false;
    }

    /// Records a failed call at `now`. A closed circuit counts the failure and opens at the
    /// threshold; a failed half-open trial reopens the circuit at once; a failure while already
    /// open restarts the cooldown from `now`. Use [`CircuitBreaker::record_failure`] for the
    /// current wall clock.
    pub fn record_failure_at(&mut self, now: Instant) {
        match self.state {
            CircuitState::Closed => {
                self.consecutive_failures += 1;
                if self.consecutive_failures >= self.failure_threshold {
                    self.state = CircuitState::Open;
                    self.opened_at = Some(now);
                    self.consecutive_failures = 0;
                }
            }
            CircuitState::HalfOpen | CircuitState::Open => {
                self.state = CircuitState::Open;
                self.opened_at = Some(now);
                self.trial_outstanding = false;
            }
        }
    }

    /// Records a failed call now; see [`CircuitBreaker::record_failure_at`].
    pub fn record_failure(&mut self) {
        self.record_failure_at(Instant::now())
    }
}

/// Retry policy with exponential backoff bounds.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RetryPolicy {
    /// Maximum number of attempts, including the first.
    pub max_attempts: u32,
    /// Delay before the first retry.
    pub base_delay: Duration,
    /// Upper bound on any single retry delay.
    pub max_delay: Duration,
    /// Error codes eligible for retry.
    ///
    /// The default is the retryable column of the plan's n4 §2 Python-to-Rust
    /// error mapping: `E-TIMEOUT`, `E-DEP`, `E-CAPACITY`, and `E-CONTRACT`.
    /// `E-INPUT`, `E-POLICY`, and `E-INTERNAL` are not retryable.
    pub retryable_error_codes: Vec<crate::taxonomy::ErrorCode>,
}

impl Default for RetryPolicy {
    fn default() -> Self {
        Self {
            max_attempts: 3,
            base_delay: Duration::from_millis(100),
            max_delay: Duration::from_secs(5),
            retryable_error_codes: vec![
                ErrorCode::Timeout,
                ErrorCode::Dep,
                ErrorCode::Capacity,
                ErrorCode::Contract,
            ],
        }
    }
}

impl RetryPolicy {
    /// Whether a failure carrying this code may be retried under this policy.
    pub fn is_retryable(&self, code: ErrorCode) -> bool {
        self.retryable_error_codes.contains(&code)
    }
}

/// Entry point for failure isolation across dependency domains.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct FailureIsolation;

impl FailureIsolation {
    /// Creates a failure isolation handle.
    pub fn new() -> Self {
        Self
    }

    /// Runs `op` under `policy`, retrying retryable failures with backoff.
    ///
    /// At least one attempt is always made. A failure with a code outside
    /// [`RetryPolicy::retryable_error_codes`] is returned at once (fail fast); a retryable
    /// failure is retried until the effective attempt budget is spent, and the last error is
    /// returned then. The budget is the policy's [`RetryPolicy::max_attempts`], capped by the
    /// deadline table's budget when the code has an exponential-retry entry
    /// ([`crate::error_taxonomy_map::backoff_for`]): the policy may stop earlier than the table,
    /// never run longer. The delays come from [`retry_delay`].
    ///
    /// The mapping table's per-code handling notes (`E-TIMEOUT`'s "requeue-once then
    /// ESCALATED", `E-CONTRACT`'s bounded fix loop) are scheduler-level handling policies; at
    /// this layer every retryable code is retried uniformly up to the effective budget. That is
    /// the smallest behavior consistent with the declared default of
    /// [`RetryPolicy::retryable_error_codes`], which lists those codes without a per-code count.
    pub async fn retry<F, Fut, T>(&self, policy: &RetryPolicy, mut op: F) -> Result<T, FailureError>
    where
        F: FnMut() -> Fut,
        Fut: Future<Output = Result<T, FailureError>>,
    {
        gsd_continuum::drive((&mut op, 1u32), move |(op, attempt)| async move {
            let error = match op().await {
                Ok(value) => return ControlFlow::Break(Ok(value)),
                Err(error) => error,
            };
            let code = error.code();
            if attempt >= Self::attempts_allowed(policy, code) || !policy.is_retryable(code) {
                return ControlFlow::Break(Err(error));
            }
            tokio::time::sleep(retry_delay(policy, code, attempt, jitter_draw())).await;
            ControlFlow::Continue((op, attempt + 1))
        })
        .await
    }

    /// The attempt budget for `code` under `policy`: the policy's budget, capped by the deadline
    /// table's budget when the code has an exponential-retry entry.
    fn attempts_allowed(policy: &RetryPolicy, code: ErrorCode) -> u32 {
        match backoff_for(code) {
            Some(table) => policy.max_attempts.min(table.max_attempts),
            None => policy.max_attempts,
        }
    }
}

/// The delay before retry `attempt` (1-indexed: 1 is the delay after the first failure) for a
/// failure with `code`.
///
/// The deadline table drives the backoff: when [`backoff_for`] has an entry for the code (only
/// `E-DEP` today: 1 s doubling to 60 s with up to 300 ms of jitter), its base doubles per
/// attempt up to its cap and its jitter adds on top, scaled by `jitter_draw` (`0` adds none,
/// `u64::MAX` adds the full jitter). Codes without a table entry use the policy's own bounds:
/// [`RetryPolicy::base_delay`] doubling up to [`RetryPolicy::max_delay`], no jitter — the policy
/// declares no jitter field. An over-long shift or draw saturates instead of panicking; the
/// inputs here are internal, but no path panics on them.
fn retry_delay(policy: &RetryPolicy, code: ErrorCode, attempt: u32, jitter_draw: u64) -> Duration {
    let (base, cap, jitter) = match backoff_for(code) {
        Some(table) => (table.base, table.cap, table.jitter),
        None => (policy.base_delay, policy.max_delay, Duration::ZERO),
    };
    let shift = attempt.saturating_sub(1).min(30);
    let exponential = base.checked_mul(1u32 << shift).unwrap_or(cap).min(cap);
    // the table's jitter is additive on top of the exponential delay, spread over the whole draw
    let jitter_nanos = jitter.as_nanos() * u128::from(jitter_draw) / u128::from(u64::MAX);
    Duration::from_nanos(u64::try_from(exponential.as_nanos() + jitter_nanos).unwrap_or(u64::MAX))
}

/// Draws the jitter fraction of one retry from a v4 UUID: the crate has no `rand` dependency,
/// and `uuid`'s `fast-rng` already provides the entropy.
fn jitter_draw() -> u64 {
    let bytes = uuid::Uuid::new_v4().into_bytes();
    u64::from_le_bytes(bytes[..8].try_into().expect("8 of the 16 UUID bytes"))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A failure with the given code and a fixed message.
    fn err(code: ErrorCode) -> FailureError {
        FailureError::new(code, "synthetic failure")
    }

    /// A policy with fast delays (1 ms doubling to 5 ms) and the given retryable codes.
    fn fast_policy(retryable: &[ErrorCode]) -> RetryPolicy {
        RetryPolicy {
            max_attempts: 3,
            base_delay: Duration::from_millis(1),
            max_delay: Duration::from_millis(5),
            retryable_error_codes: retryable.to_vec(),
        }
    }

    // ---- retry policy ----------------------------------------------------------------------------------------------

    /// A retryable code is retried until the operation succeeds, for every code of the default
    /// retryable column whose backoff the policy itself bounds (the `E-DEP` table backoff is
    /// covered by the dedicated delay tests below; sleeping its real seconds in a loop would
    /// make the suite slow).
    #[tokio::test]
    async fn retryable_codes_are_retried_until_the_operation_succeeds() {
        let policy = fast_policy(&[ErrorCode::Timeout, ErrorCode::Capacity, ErrorCode::Contract]);
        for code in [ErrorCode::Timeout, ErrorCode::Capacity, ErrorCode::Contract] {
            let mut calls = 0u32;
            let outcome = FailureIsolation::new()
                .retry(&policy, || {
                    calls += 1;
                    let call = calls;
                    async move {
                        if call < 3 {
                            Err(err(code))
                        } else {
                            Ok(())
                        }
                    }
                })
                .await;
            assert!(outcome.is_ok(), "{code:?}");
            assert_eq!(calls, 3, "{code:?}");
        }
    }

    /// A non-retryable code fails fast: one attempt, and the original error comes back.
    #[tokio::test]
    async fn non_retryable_codes_fail_fast() {
        let policy = fast_policy(&[ErrorCode::Timeout, ErrorCode::Capacity, ErrorCode::Contract]);
        for code in [ErrorCode::Input, ErrorCode::Policy, ErrorCode::Internal] {
            let mut calls = 0u32;
            let outcome = FailureIsolation::new()
                .retry(&policy, || {
                    calls += 1;
                    async move { Err::<(), _>(err(code)) }
                })
                .await;
            assert_eq!(outcome.expect_err("fails").code(), code, "{code:?}");
            assert_eq!(calls, 1, "{code:?}");
        }
    }

    /// An empty retryable list fails fast for every code, including a table-retryable one.
    #[tokio::test]
    async fn an_empty_retryable_list_fails_fast_for_every_code() {
        // the seven shared codes, as in `error_code_from_python`
        let codes = [
            ErrorCode::Input,
            ErrorCode::Timeout,
            ErrorCode::Dep,
            ErrorCode::Capacity,
            ErrorCode::Contract,
            ErrorCode::Policy,
            ErrorCode::Internal,
        ];
        let policy = fast_policy(&[]);
        for code in codes {
            let mut calls = 0u32;
            let outcome = FailureIsolation::new()
                .retry(&policy, || {
                    calls += 1;
                    async move { Err::<(), _>(err(code)) }
                })
                .await;
            assert_eq!(outcome.expect_err("fails").code(), code, "{code:?}");
            assert_eq!(calls, 1, "{code:?}");
        }
    }

    /// Retries stop at the attempt budget and the last error is the one that comes back.
    #[tokio::test]
    async fn retries_stop_at_the_attempt_budget_and_return_the_last_error() {
        let policy = fast_policy(&[ErrorCode::Capacity]);
        let mut calls = 0u32;
        let outcome = FailureIsolation::new()
            .retry(&policy, || {
                calls += 1;
                async move { Err::<(), _>(err(ErrorCode::Capacity)) }
            })
            .await;
        assert_eq!(outcome.expect_err("fails").code(), ErrorCode::Capacity);
        assert_eq!(calls, policy.max_attempts);
    }

    // ---- deadline table --------------------------------------------------------------------------------------------

    /// The deadline table drives the backoff delays: `E-DEP` doubles 1 s to the 60 s cap and its
    /// jitter adds on top of the exponential part; codes without a table entry follow the
    /// policy's own bounds (100 ms doubling to the 5 s cap).
    #[test]
    fn the_deadline_table_drives_the_backoff_delays() {
        let policy = RetryPolicy::default();
        assert_eq!(
            retry_delay(&policy, ErrorCode::Dep, 1, 0),
            Duration::from_secs(1)
        );
        assert_eq!(
            retry_delay(&policy, ErrorCode::Dep, 2, 0),
            Duration::from_secs(2)
        );
        assert_eq!(
            retry_delay(&policy, ErrorCode::Dep, 3, 0),
            Duration::from_secs(4)
        );
        let jittered = retry_delay(&policy, ErrorCode::Dep, 1, u64::MAX);
        assert!(
            jittered >= Duration::from_secs(1)
                && jittered <= Duration::from_secs(1) + Duration::from_millis(300),
            "{jittered:?}"
        );
        assert_eq!(
            retry_delay(&policy, ErrorCode::Dep, 40, 0),
            Duration::from_secs(60)
        );
        assert_eq!(
            retry_delay(&policy, ErrorCode::Capacity, 1, 0),
            Duration::from_millis(100)
        );
        assert_eq!(
            retry_delay(&policy, ErrorCode::Capacity, 2, 0),
            Duration::from_millis(200)
        );
        assert_eq!(
            retry_delay(&policy, ErrorCode::Capacity, 30, 0),
            Duration::from_secs(5)
        );
    }

    /// The deadline table's attempt budget caps the policy's: the policy may stop earlier than
    /// the table, never run longer; codes without a table entry use the policy budget alone.
    #[test]
    fn the_deadline_table_caps_the_attempt_budget() {
        let generous = RetryPolicy {
            max_attempts: 9,
            ..RetryPolicy::default()
        };
        assert_eq!(
            FailureIsolation::attempts_allowed(&generous, ErrorCode::Dep),
            5
        );
        let tight = RetryPolicy {
            max_attempts: 2,
            ..RetryPolicy::default()
        };
        assert_eq!(
            FailureIsolation::attempts_allowed(&tight, ErrorCode::Dep),
            2
        );
        assert_eq!(
            FailureIsolation::attempts_allowed(&generous, ErrorCode::Capacity),
            9
        );
    }

    /// The retry loop sleeps the deadline table's backoff for `E-DEP`: the second attempt
    /// happens no earlier than the table's 1 s base delay (plus jitter).
    #[tokio::test]
    async fn the_retry_loop_sleeps_the_dependency_backoff() {
        let policy = RetryPolicy {
            max_attempts: 2,
            ..RetryPolicy::default()
        };
        let mut calls = 0u32;
        let started = Instant::now();
        let outcome = FailureIsolation::new()
            .retry(&policy, || {
                calls += 1;
                let call = calls;
                async move {
                    if call < 2 {
                        Err(err(ErrorCode::Dep))
                    } else {
                        Ok(())
                    }
                }
            })
            .await;
        assert!(outcome.is_ok());
        assert_eq!(calls, 2);
        assert!(
            started.elapsed() >= Duration::from_secs(1),
            "elapsed {:?}",
            started.elapsed()
        );
    }

    // ---- circuit breaker -------------------------------------------------------------------------------------------

    /// The circuit opens after the consecutive-failure threshold, rejects until the cooldown
    /// elapses, then admits exactly one half-open trial; a successful trial closes it again.
    #[test]
    fn the_circuit_opens_after_the_threshold_and_half_opens_after_the_cooldown() {
        let cooldown = Duration::from_secs(30);
        let t0 = Instant::now();
        let mut breaker = CircuitBreaker::new(2, cooldown);
        assert_eq!(breaker.state, CircuitState::Closed);
        assert!(breaker.attempt_allowed_at(t0));
        breaker.record_failure_at(t0);
        assert_eq!(
            breaker.state,
            CircuitState::Closed,
            "one failure under the threshold"
        );
        breaker.record_failure_at(t0 + Duration::from_secs(1));
        assert_eq!(breaker.state, CircuitState::Open);
        assert!(
            !breaker.attempt_allowed_at(t0 + Duration::from_secs(2)),
            "an open circuit rejects until the cooldown elapses"
        );
        assert_eq!(breaker.state, CircuitState::Open);
        // the cooldown is measured from the moment the circuit opened (t0 + 1 s)
        let opened = t0 + Duration::from_secs(1);
        assert!(
            breaker.attempt_allowed_at(opened + cooldown),
            "the elapsed cooldown admits the trial call"
        );
        assert_eq!(breaker.state, CircuitState::HalfOpen);
        assert!(
            !breaker.attempt_allowed_at(opened + cooldown + Duration::from_secs(1)),
            "one trial call at a time"
        );
        breaker.record_success();
        assert_eq!(breaker.state, CircuitState::Closed);
        assert!(breaker.attempt_allowed_at(opened + cooldown + Duration::from_secs(2)));
    }

    /// A failed half-open trial reopens the circuit, and the next cooldown admits the next trial.
    #[test]
    fn a_failed_half_open_trial_reopens_the_circuit() {
        let cooldown = Duration::from_secs(10);
        let t0 = Instant::now();
        let mut breaker = CircuitBreaker::new(1, cooldown);
        breaker.record_failure_at(t0);
        assert_eq!(breaker.state, CircuitState::Open);
        assert!(breaker.attempt_allowed_at(t0 + cooldown));
        assert_eq!(breaker.state, CircuitState::HalfOpen);
        breaker.record_failure_at(t0 + cooldown + Duration::from_secs(1));
        assert_eq!(
            breaker.state,
            CircuitState::Open,
            "the failed trial reopens"
        );
        assert!(!breaker.attempt_allowed_at(t0 + cooldown + Duration::from_secs(2)));
        // the reopened circuit's cooldown runs from the reopen (t0 + cooldown + 1 s)
        assert!(
            breaker.attempt_allowed_at(t0 + 2 * cooldown + Duration::from_secs(1)),
            "the next trial is admitted"
        );
        assert_eq!(breaker.state, CircuitState::HalfOpen);
    }

    /// Only consecutive failures count toward the threshold: an interleaved success resets the
    /// count.
    #[test]
    fn a_success_resets_the_consecutive_failure_count() {
        let t0 = Instant::now();
        let mut breaker = CircuitBreaker::new(2, Duration::from_secs(10));
        breaker.record_failure_at(t0);
        breaker.record_success();
        breaker.record_failure_at(t0 + Duration::from_secs(1));
        assert_eq!(
            breaker.state,
            CircuitState::Closed,
            "non-consecutive failures do not open"
        );
    }
}
