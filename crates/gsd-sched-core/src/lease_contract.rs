//! Graph lease contract (N4 D2, six clauses verbatim).
//!
//! Pure decision arithmetic for the substrate-lease lifecycle the graph path
//! adopts verbatim from `swarm/substrate_lease.py` and
//! `docs/substrate-leases.md` (ADR 0001, LEASE-05..09). This crate is std-only:
//! nothing here touches the Task Store, telemetry, leases or sessions. The
//! host (Python `LeaseBridge`) provides transport; this module owns the
//! numbers so the contract is testable without I/O.
//!
//! Playbook: poteto-mode **investigation**
//! (`skills/poteto-mode/playbooks/investigation.md`) — the same read-only
//! investigation playbook N4-DESIGN, N2-DECOMPOSE, N3-BUILD-POLICY, N5-GAPS-HITL
//! and N6-HARDENING used: read the implementation, encode the numbers, cite
//! the evidence. No throughput checkpoint (pure arithmetic unit).
//!
//! # The six clauses (timings cite the implementation)
//!
//! 1. **Acquire.** `graph_claim {graph_id, node_id, session_id, ttl_seconds}`.
//!    TTL requested = `SWARM_LEASE_TTL_S`, default [`DEFAULT_TTL_S`], clamped
//!    to [`MIN_TTL_S`]..=[`MAX_TTL_S`]; a non-integer request is `E-INPUT`
//!    before any request is sent (`substrate_lease.py:74-85`).
//! 2. **Renew.** The keeper beats every held lease at TTL/3
//!    ([`heartbeat_due_s`]); two beats may be missed before lapse. Beats are
//!    never more often than every [`HEARTBEAT_FLOOR_S`] seconds
//!    (`substrate_lease.py:88-90`; doc "Heartbeats and refusals").
//!    This is NOT the telemetry heartbeat: `SWARM_HEARTBEAT_S` default 10.0 s
//!    (`telemetry.py:55,152`) drives `swarm.run.heartbeat`; the lease keeper
//!    uses TTL/3 (default 900/3 = 300 s). Same word, unrelated clocks.
//! 3. **Keeper budget (N5 U4).** [`KeeperPolicy`] `{ retry: min(TTL/3, 30 s),
//!    workers: 3 }` — `HEARTBEAT_WORKERS = MAX_IN_FLIGHT - 1` (3 slots)
//!    renews ~30 leases per TTL/3 at 1 s/reply. Wider waves are capacity
//!    input for the n6 soak (U12), not a design blocker.
//! 4. **Fail-closed acquire (N6 §2 reversal, flagged).** No answer / server
//!    error / unbound Graph ID ⇒ the task is NOT dispatched
//!    (`waiting on leases`, retried next round). Ships BEHIND
//!    [`FailClosedReversal`], which defaults to current fail-open behavior;
//!    every acquire that *would* have been refused under fail-closed emits
//!    the [`WOULD_REFUSE_EVENT`] warn event (`lease.wait`, N6 §4 G5) with
//!    the `would_refuse` marker set, while still dispatching (N6 warn-first).
//!    A01 acknowledgement + migration note + one Nightly+30d warn-data cycle.
//! 5. **Release fencing.** `graph_release` fenced on the held `lease_id`;
//!    `graph_complete` on DONE; CHANGES_REQUESTED releases then re-claims
//!    (trail reads `released` then `claim`). See [`fence_ok`].
//! 6. **Takeover + cooperative cancel.** Takeover is only via a fresh
//!    `graph_claim` once the node is free; [`FORCE_NEVER_SENT`]: no swarm
//!    token ever sends `force` (operator-only). A stop is SIGTERM of the
//!    agent session / gate-script process group, SIGKILL after
//!    [`STOP_GRACE_S`] (10 s); partial output is kept in `results/`; the
//!    result is **never applied** after a stop; FAILED (not RETRY) so the
//!    existing ladder → ESCALATED path bounds slips. See [`cancel_action`].
//!
//! # Migration note (flagged, not silent)
//!
//! The current `unleased` claim outcome dispatches **fail-open** (`dispatch`
//! is true for `HELD, UNLEASED, OFF` — `substrate_lease.py:102-104`,
//! recorded as a `lease.unleased` warning). Clause 4 reverses that default
//! for graph-path acquires and therefore needs A01 acknowledgement + this
//! rollout note before any builder enforces it. `OFF`/non-graph paths keep
//! current semantics under either flag position.

/// Default TTL request, seconds (`SWARM_LEASE_TTL_S` unset).
pub const DEFAULT_TTL_S: u64 = 900;

/// Minimum TTL request, seconds (clamp floor).
pub const MIN_TTL_S: u64 = 30;

/// Maximum TTL request, seconds (clamp ceiling).
pub const MAX_TTL_S: u64 = 86400;

/// Keeper beats are never more often than this (seconds).
pub const HEARTBEAT_FLOOR_S: u64 = 10;

/// Keeper thread-pool size (`HEARTBEAT_WORKERS = MAX_IN_FLIGHT - 1`).
pub const KEEPER_WORKERS: u32 = 3;

/// Keeper outage back-off cap, seconds (`min(TTL/3, 30 s)`).
pub const KEEPER_RETRY_CAP_S: u64 = 30;

/// Cooperative-cancel grace, seconds (SIGTERM group → SIGKILL).
pub const STOP_GRACE_S: u64 = 10;

/// Warn-first event for every acquire that *would* have been refused under
/// fail-closed while the reversal flag is still off (N6 §2). The wire name
/// is the reserved N6 §4 G5 name `lease.wait` (scrapers key on it); warn-first
/// is carried as the [`AcquireDecision::would_refuse`] marker set to `true`,
/// never as a distinct event name.
pub const WOULD_REFUSE_EVENT: &str = "lease.wait";

/// Status text when a round has candidates but every one waits on a lease.
pub const WAITING_ON_LEASES: &str = "waiting on leases";

/// `force` is never sent by any swarm token (operator-only). This constant
/// exists so the invariant is greppable; claim construction has no force
/// field to set.
pub const FORCE_NEVER_SENT: bool = false;

/// A graph-path lease claim: the four fields `graph_claim` requires.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LeaseClaim {
    /// Graph the node belongs to (opaque id).
    pub graph_id: String,
    /// Node being claimed (the task id).
    pub node_id: String,
    /// Holder session (`<AGENT>@<replica>:<graph_id>`).
    pub session_id: String,
    /// Granted TTL, seconds (already clamped).
    pub ttl_s: u64,
}

impl LeaseClaim {
    /// Builds a claim; `ttl_s` is clamped into range (see [`clamp_ttl_s`]).
    pub fn new(
        graph_id: impl Into<String>,
        node_id: impl Into<String>,
        session_id: impl Into<String>,
        ttl_s: u64,
    ) -> Self {
        Self {
            graph_id: graph_id.into(),
            node_id: node_id.into(),
            session_id: session_id.into(),
            ttl_s: clamp_ttl_s(ttl_s),
        }
    }
}

/// Why a TTL request was rejected before any request was sent.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TtlError {
    /// The raw `SWARM_LEASE_TTL_S` value is not a whole number of seconds.
    NotInteger,
}

impl std::fmt::Display for TtlError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::NotInteger => write!(f, "E-INPUT: SWARM_LEASE_TTL_S must be a whole number"),
        }
    }
}

impl std::error::Error for TtlError {}

/// Parses a raw `SWARM_LEASE_TTL_S` value: `None`/empty means
/// [`DEFAULT_TTL_S`]; otherwise the text must be ASCII digits only
/// (no decimals, signs, or whitespace inside) and is then clamped into
/// [`MIN_TTL_S`]..=[`MAX_TTL_S`]. An all-digit value too large for `u64`
/// saturates to [`MAX_TTL_S`] (it is a huge integer, not a non-integer).
/// Anything else is [`TtlError::NotInteger`] (`E-INPUT`) before any request
/// is sent.
pub fn parse_ttl_s(raw: Option<&str>) -> Result<u64, TtlError> {
    match raw {
        None => Ok(DEFAULT_TTL_S),
        Some(text) => {
            let trimmed = text.trim();
            if trimmed.is_empty() {
                return Ok(DEFAULT_TTL_S);
            }
            if !trimmed.bytes().all(|b| b.is_ascii_digit()) {
                return Err(TtlError::NotInteger);
            }
            match trimmed.parse::<u64>() {
                Ok(value) => Ok(clamp_ttl_s(value)),
                // All-ASCII-digit input fails `u64` parsing only on overflow.
                Err(_) => Ok(MAX_TTL_S),
            }
        }
    }
}

/// Clamps a TTL into [`MIN_TTL_S`]..=[`MAX_TTL_S`].
pub fn clamp_ttl_s(ttl_s: u64) -> u64 {
    ttl_s.clamp(MIN_TTL_S, MAX_TTL_S)
}

/// Keeper beat due time: `ttl_s / 3` with a [`HEARTBEAT_FLOOR_S`] floor, so
/// two beats may be missed before the lease lapses.
pub fn heartbeat_due_s(ttl_s: u64) -> u64 {
    (ttl_s / 3).max(HEARTBEAT_FLOOR_S)
}

/// Keeper thread-pool and retry budget (N5 U4 safe default).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct KeeperPolicy {
    /// Retry after an unanswered beat: `min(TTL/3, 30 s)`.
    pub retry_s: u64,
    /// Concurrent beats (`HEARTBEAT_WORKERS = MAX_IN_FLIGHT - 1`).
    pub workers: u32,
}

/// Builds the keeper policy for a TTL. The TTL is clamped into
/// [`MIN_TTL_S`]..=[`MAX_TTL_S`] first, so unclamped callers cannot widen
/// the beat or retry budget past the contract.
pub fn keeper_policy_for(ttl_s: u64) -> KeeperPolicy {
    let ttl_s = clamp_ttl_s(ttl_s);
    KeeperPolicy {
        retry_s: heartbeat_due_s(ttl_s).min(KEEPER_RETRY_CAP_S),
        workers: KEEPER_WORKERS,
    }
}

/// Fail-closed reversal flag (N6 §2).
///
/// Ships OFF: [`FailClosedReversal::default`] is fail-open, the current
/// `unleased`-dispatches behavior. Flip to [`FailClosedReversal::enforced`]
/// only after all three gates are recorded: A01 acknowledgement of the
/// availability cost (outage now pauses graph dispatch), the migration note
/// in `docs/substrate-leases.md`, and one full Nightly+30d reaper cycle of
/// [`WOULD_REFUSE_EVENT`] warn data with `would_refuse=true` (or A01
/// explicitly shortening the window on the data).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FailClosedReversal {
    /// `true` once the three N6 §2 gates are recorded.
    pub enabled: bool,
}

impl Default for FailClosedReversal {
    /// Flag ships OFF (current fail-open behavior).
    fn default() -> Self {
        Self { enabled: false }
    }
}

impl FailClosedReversal {
    /// Enforcement position: new acquires refuse closed. Requires the three
    /// N6 §2 gates; constructing this value is the builder's attestation
    /// that they are recorded.
    pub fn enforced() -> Self {
        Self { enabled: true }
    }
}

/// What the lease service answered for a new acquire.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AcquireSignal {
    /// `claimed: true` with a `lease_id`.
    Held,
    /// Another session holds a live lease.
    Denied,
    /// Server refused this caller (HTTP 401/403, `isError`).
    Refused,
    /// Local request slot or Graph ID lookup busy within deadline.
    Busy,
    /// No answer (network, deadline, back-off).
    NoAnswer,
    /// Any other server error (no Postgres, DB outage).
    ServerError,
    /// No Graph ID bound to the run.
    Unbound,
    /// Integration off: current semantics preserved under either flag.
    Off,
}

/// What the scheduler does with an acquire signal.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AcquireDecision {
    /// Whether the task is dispatched.
    pub dispatch: bool,
    /// Status text when not dispatched (`waiting on leases`).
    pub wait_reason: Option<&'static str>,
    /// Warn-first marker: this acquire *would* have been refused under
    /// fail-closed. The host emits [`WOULD_REFUSE_EVENT`] (`lease.wait`,
    /// N6 §4 G5) with `would_refuse=true`.
    pub would_refuse: bool,
}

/// Decides an acquire under the reversal flag.
///
/// * `Held`/`Off` always dispatch; `Denied`/`Refused`/`Busy` never do.
/// * `NoAnswer`/`ServerError`/`Unbound` dispatch fail-open while the flag is
///   off (with `would_refuse: true` so the host emits [`WOULD_REFUSE_EVENT`]
///   with the marker) and refuse closed once enforced.
pub fn decide_acquire(signal: AcquireSignal, flag: FailClosedReversal) -> AcquireDecision {
    match signal {
        AcquireSignal::Held | AcquireSignal::Off => AcquireDecision {
            dispatch: true,
            wait_reason: None,
            would_refuse: false,
        },
        AcquireSignal::Denied | AcquireSignal::Refused | AcquireSignal::Busy => AcquireDecision {
            dispatch: false,
            wait_reason: Some(WAITING_ON_LEASES),
            would_refuse: false,
        },
        AcquireSignal::NoAnswer | AcquireSignal::ServerError | AcquireSignal::Unbound => {
            if flag.enabled {
                AcquireDecision {
                    dispatch: false,
                    wait_reason: Some(WAITING_ON_LEASES),
                    would_refuse: false,
                }
            } else {
                AcquireDecision {
                    dispatch: true,
                    wait_reason: None,
                    would_refuse: true,
                }
            }
        }
    }
}

/// Fencing check for settlement: the presented `lease_id` must equal the
/// held one. A process with no lease in memory claims first (as the
/// producer), then settles — it never settles on an empty fence.
pub fn fence_ok(held_lease_id: Option<&str>, presented_lease_id: &str) -> bool {
    match held_lease_id {
        Some(held) => held == presented_lease_id,
        None => false,
    }
}

/// Why a held lease stopped authorizing its dispatch (keeper table).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SessionRefusal {
    /// Lease lapsed but nobody took the node: re-claim as the same session.
    Expired,
    /// Lapse + re-claim denied or refused: stop.
    ExpiredDenied,
    /// Lapse + re-claim busy/unanswered: keep working, retry sooner.
    ExpiredBusy,
    /// Another session holds the node.
    Lost,
    /// Released (or force-released) under the dispatch.
    Unheld,
    /// Runner token is not the holder's surface.
    NotHolder,
    /// HTTP 401/403 or MCP auth/identity refusal: never treat as outage.
    Refused,
    /// Any other `ok: false` reason.
    Other,
    /// No answer, or a server error: keep working, retry sooner.
    NoAnswer,
}

/// What the keeper does with a session refusal.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CancelAction {
    /// Whether the dispatch (agent session or gate-script process group) is
    /// stopped: SIGTERM the group, SIGKILL after [`STOP_GRACE_S`].
    pub stop_dispatch: bool,
    /// Task outcome. A stop records FAILED (never RETRY, never applies the
    /// session result) so the existing ladder → ESCALATED path bounds slips.
    pub task_outcome: &'static str,
    /// Whether the keeper re-claims / retries instead of stopping.
    pub retry: bool,
}

/// Cooperative-cancel table (`substrate_lease.SESSION_REFUSALS` + stop
/// semantics): maps every keeper refusal to stop/keep + task outcome.
pub fn cancel_action(refusal: &SessionRefusal) -> CancelAction {
    match refusal {
        SessionRefusal::Expired => CancelAction {
            stop_dispatch: false,
            task_outcome: "unchanged",
            retry: true,
        },
        SessionRefusal::ExpiredBusy | SessionRefusal::NoAnswer => CancelAction {
            stop_dispatch: false,
            task_outcome: "unchanged",
            retry: true,
        },
        SessionRefusal::ExpiredDenied => CancelAction {
            stop_dispatch: true,
            task_outcome: "FAILED E-TIMEOUT: lease expired and the re-claim was not granted",
            retry: false,
        },
        SessionRefusal::Lost => CancelAction {
            stop_dispatch: true,
            task_outcome: "FAILED E-TIMEOUT: lease lost",
            retry: false,
        },
        SessionRefusal::Unheld => CancelAction {
            stop_dispatch: true,
            task_outcome: "FAILED E-TIMEOUT: lease unheld",
            retry: false,
        },
        SessionRefusal::NotHolder => CancelAction {
            stop_dispatch: true,
            task_outcome: "FAILED E-POLICY: lease not-holder",
            retry: false,
        },
        SessionRefusal::Refused => CancelAction {
            stop_dispatch: true,
            task_outcome: "FAILED E-POLICY: lease refused",
            retry: false,
        },
        SessionRefusal::Other => CancelAction {
            stop_dispatch: true,
            task_outcome: "FAILED E-TIMEOUT: lease refused",
            retry: false,
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn warn_event_wire_name_is_lease_wait() {
        assert_eq!(
            WOULD_REFUSE_EVENT, "lease.wait",
            "reserved N6 §4 G5 wire name; scrapers key on it, warn-first rides the would_refuse marker"
        );
    }

    #[test]
    fn ttl_default_is_900() {
        assert_eq!(DEFAULT_TTL_S, 900);
        assert_eq!(parse_ttl_s(None).unwrap(), 900);
        assert_eq!(parse_ttl_s(Some("")).unwrap(), 900);
    }

    #[test]
    fn ttl_clamps_to_30_86400() {
        assert_eq!(parse_ttl_s(Some("1")).unwrap(), MIN_TTL_S);
        assert_eq!(parse_ttl_s(Some("100000")).unwrap(), MAX_TTL_S);
        assert_eq!(clamp_ttl_s(900), 900);
    }

    #[test]
    fn ttl_non_integer_is_e_input() {
        for bad in ["12.5", "abc", "-30", "0x10", "9 00", "900s"] {
            let err = parse_ttl_s(Some(bad)).unwrap_err();
            assert_eq!(err, TtlError::NotInteger, "input {bad:?}");
            assert!(err.to_string().starts_with("E-INPUT"), "{err}");
        }
    }
    #[test]
    fn ttl_overflow_saturates_to_max_not_integer_error() {
        // All-digit input that overflows u64 is a huge integer, not a
        // non-integer: it saturates to the ceiling instead of E-INPUT.
        assert_eq!(
            parse_ttl_s(Some("99999999999999999999999")).unwrap(),
            MAX_TTL_S
        );
        assert_eq!(
            parse_ttl_s(Some("18446744073709551616")).unwrap(),
            MAX_TTL_S,
            "u64::MAX + 1 saturates"
        );
    }

    #[test]
    fn keeper_policy_clamps_its_input_first() {
        // Unclamped callers cannot widen the beat past the contract: 0 and
        // huge TTLs behave exactly like the clamp edges.
        assert_eq!(keeper_policy_for(0), keeper_policy_for(MIN_TTL_S));
        assert_eq!(keeper_policy_for(u64::MAX), keeper_policy_for(MAX_TTL_S));
        assert_eq!(keeper_policy_for(5), keeper_policy_for(MIN_TTL_S));
    }

    #[test]
    fn heartbeat_due_is_third_with_10s_floor() {
        assert_eq!(heartbeat_due_s(900), 300, "default 900/3 = 300 s");
        assert_eq!(heartbeat_due_s(30), 10, "floor wins at the clamp floor");
        assert_eq!(heartbeat_due_s(60), 20);
        assert_eq!(heartbeat_due_s(5), HEARTBEAT_FLOOR_S);
    }

    #[test]
    fn keeper_policy_retries_capped_workers_3() {
        let full = keeper_policy_for(900);
        assert_eq!(
            full,
            KeeperPolicy {
                retry_s: 30,
                workers: 3
            },
            "min(300, 30) = 30 s back-off"
        );
        let small = keeper_policy_for(60);
        assert_eq!(small.retry_s, 20, "min(20, 30) = 20 s");
        assert_eq!(small.workers, KEEPER_WORKERS);
    }

    #[test]
    fn flag_ships_off_fail_open_with_would_refuse() {
        let flag = FailClosedReversal::default();
        assert!(!flag.enabled, "reversal flag ships OFF");
        for signal in [
            AcquireSignal::NoAnswer,
            AcquireSignal::ServerError,
            AcquireSignal::Unbound,
        ] {
            let open = decide_acquire(signal, flag);
            assert!(open.dispatch, "{signal:?} dispatches while flag is off");
            assert!(open.would_refuse, "{signal:?} sets the would_refuse marker");
            assert_eq!(open.wait_reason, None);
            let closed = decide_acquire(signal, FailClosedReversal::enforced());
            assert!(!closed.dispatch, "{signal:?} refused once enforced");
            assert_eq!(closed.wait_reason, Some(WAITING_ON_LEASES));
            assert!(
                !closed.would_refuse,
                "enforced refusal needs no warn marker"
            );
        }
    }

    #[test]
    fn held_off_dispatch_denied_refused_busy_wait() {
        assert!(decide_acquire(AcquireSignal::Held, FailClosedReversal::default()).dispatch);
        assert!(decide_acquire(AcquireSignal::Off, FailClosedReversal::enforced()).dispatch);
        for signal in [
            AcquireSignal::Denied,
            AcquireSignal::Refused,
            AcquireSignal::Busy,
        ] {
            for flag in [
                FailClosedReversal::default(),
                FailClosedReversal::enforced(),
            ] {
                let decision = decide_acquire(signal, flag);
                assert!(!decision.dispatch, "{signal:?} never dispatches");
                assert_eq!(decision.wait_reason, Some(WAITING_ON_LEASES));
            }
        }
    }

    #[test]
    fn settlement_fencing_needs_matching_lease_id() {
        assert!(fence_ok(Some("lease-1"), "lease-1"));
        assert!(!fence_ok(Some("lease-1"), "lease-2"));
        assert!(
            !fence_ok(None, "lease-1"),
            "no lease in memory settles nothing"
        );
    }

    #[test]
    fn force_is_never_sent() {
        const { assert!(!FORCE_NEVER_SENT) };
    }

    #[test]
    fn cancel_table_stops_groups_kills_after_10s_failed_to_ladder() {
        assert_eq!(STOP_GRACE_S, 10);
        // Keep working: re-claim or retry sooner, outcome unchanged.
        for refusal in [
            SessionRefusal::Expired,
            SessionRefusal::ExpiredBusy,
            SessionRefusal::NoAnswer,
        ] {
            let action = cancel_action(&refusal);
            assert!(!action.stop_dispatch, "{refusal:?} keeps working");
            assert!(action.retry);
            assert_eq!(action.task_outcome, "unchanged");
        }
        // Stop: SIGTERM group → SIGKILL after STOP_GRACE_S, FAILED so the
        // ladder (RETRY behind a fresh claim, bounded, then ESCALATED) runs.
        let stopped = [
            SessionRefusal::ExpiredDenied,
            SessionRefusal::Lost,
            SessionRefusal::Unheld,
            SessionRefusal::NotHolder,
            SessionRefusal::Refused,
            SessionRefusal::Other,
        ];
        assert_eq!(stopped.len(), 6, "every refusal row is covered");
        for refusal in stopped {
            let action = cancel_action(&refusal);
            assert!(action.stop_dispatch, "{refusal:?} stops the dispatch");
            assert!(!action.retry);
            assert!(
                action.task_outcome.starts_with("FAILED"),
                "{refusal:?} never applies the session result"
            );
        }
    }
}
