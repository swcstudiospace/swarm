//! U3.4 session join: collects a session's completions through the B5 matrix join or the B6 nexus
//! join, applies each outcome to its thread's phase, and runs the cancel window.
//!
//! The barrier, merge and dispatch mechanics stay in `gsd-scheduler`; this module adds none of them.
//! Each run's stage log is emitted to a [`CompletionLedger`] under [`JoinKey`]
//! `(task id, stage, join seq, attempt)`. An emission under a key already collected is dropped,
//! and a run under such a key is not repeated, so a re-emitted completion never applies twice.
//!
//! Cancel follows the runner's flag rule. A [`CancelMarker`] is written at `cancel/<corr>` with the
//! sanitized correlation id. Each running task then has [`CancelTiming::cooperative`] (3 s) to stop, walked
//! in [`CANCEL_SLICE`] (500 ms) slices. A task still running when that window closes is force-dropped and
//! ends `FAILED` with `metadata["terminal_reason"] = "timed_out"`. A task that returns a
//! failure after the marker was set, inside the window, ends `CANCELLED_TIMED_OUT` with reason
//! `cancelled`. A task that returns success keeps `SUCCEEDED`.
//!
//! A nexus run has no cooperative exit of its own. Its join future is dropped at the end of the window,
//! and each started thread ends `FAILED` with reason `timed_out`. Stage merges that had not
//! returned by then are discarded; no retention semantics are implemented.
//!
//! A nexus participant's `E-TIMEOUT` straggler ends `FAILED` with reason `timed_out`, the same
//! terminal a matrix task stopped at the window ends. A `RateLimited` outcome ends its task `FAILED`: the verdict
//! stays on the collected record, and retry belongs to the caller.
//!
//! A retry attempt (attempt above 1) resets each of its threads that ended `FAILED` by a timeout, or
//! `CANCELLED_TIMED_OUT` by a cancel, to IDLE through a named retry reset in `gsd-pool`, before it runs the task
//! again. Those resets are the only edges out of those phases, and only the join retry path applies them. A retry
//! under a key already collected is deduplicated and runs no worker.

use std::collections::{BTreeMap, BTreeSet, HashSet};
use std::future::Future;
use std::ops::ControlFlow;
use std::sync::Arc;
use std::time::Duration;

use gsd_pool::thread_state_transition_table::{retry_reset, retry_reset_failed, ALL_PHASES};
use gsd_pool::{transition, ThreadPhase};
use gsd_proto::gsd::v1::{SessionState, Task, ThreadState, ThreadStateKind};
use gsd_scheduler::join_affinity_guard::{Engine, JoinAffinityGuard};
use gsd_scheduler::{
    run_matrix_join, CompletionLog, CompletionRecord, DispatchConfig, MatrixBatch, NexusJoinReport,
    NexusPlan, SchedulerError, SchedulerResult, SemaphoreManager, TaskFailure, TaskOutcome,
};
use parking_lot::Mutex;
use tokio::sync::watch;
use tokio::time::sleep;

use crate::session_create::{thread_for_task, PHASE_KEY};
use crate::session_dispatch::{admit_thread, handoff_thread, DispatchError};

/// Total cooperative wait a cancelled task has before it is force-dropped. The bound is 3 s, walked in
/// [`CANCEL_SLICE`] slices. It is fixed: `SWARM_CANCEL_GRACE_S` does not set it. That variable sets the agent cancel wait
/// (10 s by default), a separate concept.
pub const CANCEL_GRACE: Duration = Duration::from_secs(3);
/// Granularity of the cooperative wait: the window is walked in 500 ms slices.
pub const CANCEL_SLICE: Duration = Duration::from_millis(500);
/// Metadata key on a [`ThreadState`] holding the [`TerminalReason`] of a thread that ended by a cancel or timeout.
pub const TERMINAL_REASON_KEY: &str = "terminal_reason";
/// Prefix of the cancel marker key, `cancel/<correlation id>`.
pub const CANCEL_KEY_PREFIX: &str = "cancel/";
/// Code of a nexus partial-join timeout, as the nexus barrier join sets it on a straggler.
const PARTIAL_JOIN_TIMEOUT: &str = "E-TIMEOUT";

/// Result type for session join operations.
pub type JoinResult<T> = Result<T, JoinError>;

/// The stage logs to collect and the ids of the tasks forced at the window, as settled for a nexus run.
type NexusSettlement = (Vec<(JoinKey, CompletionLog)>, Vec<String>);

/// Typed refusal or failure from a session join.
#[derive(Debug, thiserror::Error)]
pub enum JoinError {
    /// Join attempts start at 1.
    #[error("join attempt must be at least 1")]
    InvalidAttempt,
    /// A thread of the join is not IDLE, so the join cannot start it as a fresh thread.
    #[error("thread {thread} is {phase}, not IDLE; a join starts only fresh threads")]
    NotIdle {
        /// Thread that is not idle.
        thread: String,
        /// Its current phase.
        phase: &'static str,
    },
    /// The nexus plan has more stages than a [`JoinKey`] stage index can hold.
    #[error("nexus plan has {0} stages, more than a u32 stage index holds")]
    TooManyStages(usize),
    /// A merged stage index is not a stage of the nexus plan.
    #[error("merged stage {0} is not a stage of the nexus plan")]
    UnknownStage(u32),
    /// A thread lookup, thread-phase change or start refused. See [`DispatchError`].
    #[error("dispatch: {0}")]
    Dispatch(#[from] DispatchError),
    /// The B5 or B6 join refused or failed.
    #[error("scheduler: {0}")]
    Scheduler(#[from] SchedulerError),
}

/// Idempotency key of one emitted stage completion: `(task id, stage id, join seq, attempt)`.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct JoinKey {
    /// Task the completion belongs to. A matrix stage keys each task. A nexus stage keys its
    /// participants by their sorted task ids, length-prefixed; see `participant_key`.
    pub task_id: String,
    /// Stage the completion belongs to.
    pub stage: u32,
    /// Join sequence number within the session, supplied by the caller.
    pub join_seq: u64,
    /// Attempt of the stage, starting at 1. A partial join is re-run as `attempt + 1`.
    pub attempt: u32,
}

/// Whether an emission was collected or dropped as a duplicate of an earlier key.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Emit {
    /// First emission under its key; the completion was stored.
    Collected,
    /// The key was already collected; nothing was stored or applied.
    Deduplicated,
}

/// The emission of one stage, with its key and outcome.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StageEmit {
    /// Key the stage was emitted under.
    pub key: JoinKey,
    /// Whether it was collected or dropped.
    pub emit: Emit,
}

/// Store of collected stage completions, keyed by [`JoinKey`]. Holds each key's log exactly once.
#[derive(Debug, Default)]
pub struct CompletionLedger {
    collected: BTreeMap<JoinKey, CompletionLog>,
}

impl CompletionLedger {
    /// Returns `true` when `key` has been collected.
    pub fn contains(&self, key: &JoinKey) -> bool {
        self.collected.contains_key(key)
    }

    /// Returns the collected log for `key`, if any.
    pub fn log(&self, key: &JoinKey) -> Option<&CompletionLog> {
        self.collected.get(key)
    }

    /// Number of collected keys.
    pub fn len(&self) -> usize {
        self.collected.len()
    }

    /// Returns `true` when no key has been collected.
    pub fn is_empty(&self) -> bool {
        self.collected.is_empty()
    }

    /// Stores `log` under `key` if the key is new. A second emission under the same key is dropped.
    #[must_use]
    pub fn emit(&mut self, key: JoinKey, log: CompletionLog) -> Emit {
        if self.collected.contains_key(&key) {
            return Emit::Deduplicated;
        }
        self.collected.insert(key, log);
        Emit::Collected
    }
}

/// Why a thread ended by a cancel window: `CANCELLED_TIMED_OUT` for `Cancelled`, `FAILED` for `TimedOut`.
/// Stored as `metadata["terminal_reason"]`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TerminalReason {
    /// The thread failed on its way out of a cancel, inside the cooperative window.
    Cancelled,
    /// The cooperative window closed while the thread was still running; it was stopped.
    TimedOut,
}

impl TerminalReason {
    /// Wire value stored in `metadata["terminal_reason"]`.
    pub const fn as_str(self) -> &'static str {
        match self {
            TerminalReason::Cancelled => "cancelled",
            TerminalReason::TimedOut => "timed_out",
        }
    }
}

/// Cooperative window a cancel runs under.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CancelTiming {
    /// Total time a running task has to stop after the marker is set. Forced-drop after it.
    pub cooperative: Duration,
}

impl Default for CancelTiming {
    fn default() -> Self {
        Self {
            cooperative: CANCEL_GRACE,
        }
    }
}

/// The cancel marker: the value written at `cancel/<corr>`.
#[derive(Debug, Clone, PartialEq)]
pub struct CancelMarker {
    /// Marker key, `cancel/<sanitized correlation id>`.
    pub key: String,
    /// Wall-clock time of the request, in seconds since the epoch. Supplied by the caller.
    pub requested_wall: f64,
    /// Human-readable reason for the request.
    pub reason: String,
    /// Cooperative window, in seconds.
    pub grace_s: f64,
}

/// Returns the marker key for `correlation_id`: `cancel/` followed by the id with every character outside
/// `[A-Za-z0-9._-]` replaced by `_`. An id that is empty or only dots is spelled with underscores, so it
/// never addresses a directory. This is the rule `shared_runtime.cancel_flag_path` applies.
pub fn cancel_marker_key(correlation_id: &str) -> String {
    let name: String = correlation_id
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-') {
                c
            } else {
                '_'
            }
        })
        .collect();
    let file = if name.chars().all(|c| c == '.') {
        if name.is_empty() {
            "_".to_string()
        } else {
            name.replace('.', "_")
        }
    } else {
        name
    };
    format!("{CANCEL_KEY_PREFIX}{file}")
}

/// Sets the cancel marker. The sender side of [`cancel_channel`].
pub struct CancelControl {
    tx: watch::Sender<bool>,
}

/// Observes the cancel marker. Cloneable; every running task holds one.
#[derive(Clone)]
pub struct CancelSignal {
    rx: watch::Receiver<bool>,
}

/// Creates a cancel control and its signal. The signal starts not cancelled.
pub fn cancel_channel() -> (CancelControl, CancelSignal) {
    let (tx, rx) = watch::channel(false);
    (CancelControl { tx }, CancelSignal { rx })
}

impl CancelControl {
    /// Sets the marker for `correlation_id` and returns the value written at its key.
    pub fn request(
        &self,
        correlation_id: &str,
        reason: &str,
        requested_wall: f64,
        timing: CancelTiming,
    ) -> CancelMarker {
        let _ = self.tx.send_replace(true);
        CancelMarker {
            key: cancel_marker_key(correlation_id),
            requested_wall,
            reason: reason.to_string(),
            grace_s: timing.cooperative.as_secs_f64(),
        }
    }
}

impl CancelSignal {
    /// Returns `true` once the marker has been set.
    pub fn is_cancelled(&self) -> bool {
        *self.rx.borrow()
    }

    /// Resolves once the marker is set. Pends forever if the control was dropped without cancelling.
    pub async fn cancelled(&self) {
        let mut rx = self.rx.clone();
        if rx.wait_for(|cancelled| *cancelled).await.is_err() {
            std::future::pending::<()>().await;
        }
    }
}

/// Session, join identity and cancel state that one join run shares.
#[derive(Clone)]
pub struct JoinContext {
    /// Session whose threads the join drives.
    pub session: Arc<Mutex<SessionState>>,
    /// Join sequence number within the session.
    pub join_seq: u64,
    /// Attempt of the join, starting at 1.
    pub attempt: u32,
    /// Cooperative window.
    pub timing: CancelTiming,
    /// Cancel marker the run observes.
    pub cancel: CancelSignal,
}

impl JoinContext {
    fn check(&self) -> JoinResult<()> {
        if self.attempt == 0 {
            return Err(JoinError::InvalidAttempt);
        }
        Ok(())
    }

    fn key(&self, task_id: &str, stage: u32) -> JoinKey {
        JoinKey {
            task_id: task_id.to_string(),
            stage,
            join_seq: self.join_seq,
            attempt: self.attempt,
        }
    }
}

/// Result of one join run.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct JoinCompletion {
    /// Emission of each stage that was collected or deduplicated. Empty when the run was cancelled
    /// before any stage merged. A task that did not run, or did not reach a terminal phase, has no
    /// entry.
    pub stages: Vec<StageEmit>,
    /// Tasks stopped when the cooperative window closed. Each ends `FAILED` (`timed_out`).
    pub forced: Vec<String>,
    /// Tasks that failed inside the cooperative window after the marker. Each ends `CANCELLED_TIMED_OUT`
    /// (`cancelled`).
    pub cancelled: Vec<String>,
    /// Tasks not started because the marker was already set. Their threads stay as they were.
    pub not_started: Vec<String>,
    /// Tasks the matrix join never dispatched, for example behind a failed dependency.
    pub undispatched: Vec<String>,
    /// Tasks whose thread could not be admitted to `RUNNING`, so they did not run. Their keys are
    /// not collected, so a retry can run them.
    pub start_failed: Vec<String>,
    /// Whether the cancel marker was set during the run.
    pub cancel_requested: bool,
}

impl JoinCompletion {
    fn deduplicated(keys: &[JoinKey]) -> Self {
        Self {
            stages: keys
                .iter()
                .map(|key| StageEmit {
                    key: key.clone(),
                    emit: Emit::Deduplicated,
                })
                .collect(),
            ..Self::default()
        }
    }
}

/// Outcome a thread ends with, before it is written to the session.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Terminal {
    Succeeded,
    Failed,
    Cancelled(TerminalReason),
}

/// Per-run sets the matrix wrapper fills in as tasks run.
#[derive(Default)]
struct RunState {
    /// Tasks whose key was already collected when the run began. They are not run.
    replayed: HashSet<String>,
    started: Mutex<HashSet<String>>,
    skipped: Mutex<HashSet<String>>,
    forced: Mutex<HashSet<String>>,
    cooperative: Mutex<HashSet<String>>,
}

/// Runs `batch` through the B5 flat matrix join and collects each task that settled.
///
/// A task whose key is already in `ledger` is not run: its worker is not called, and it reports
/// [`Emit::Deduplicated`] while the rest of the batch runs. Every other task must be bound to an IDLE
/// thread, or on a retry attempt to a thread that ended `CANCELLED_TIMED_OUT`, or `FAILED` by a timeout, which is
/// reset to IDLE first. A task that starts is admitted and handed off to `RUNNING` through the B7 helpers, and its
/// end is written as its thread's terminal phase. If the cancel marker is set before a task starts,
/// that task is not run and is listed in `not_started`. A task still running when the cooperative
/// window closes is dropped and ends `FAILED` (`timed_out`). A task that did not run,
/// whether cancelled before its start or refused at start (listed in `start_failed`), or whose
/// outcome is rate-limited, is not collected and has no entry in `stages`.
pub async fn collect_matrix_completions<W, Fut>(
    ctx: &JoinContext,
    ledger: &mut CompletionLedger,
    batch: MatrixBatch,
    config: DispatchConfig,
    semaphores: Arc<SemaphoreManager>,
    worker: W,
) -> JoinResult<JoinCompletion>
where
    W: Fn(Task, CancelSignal) -> Fut + Send + Sync + 'static,
    Fut: Future<Output = Result<(), TaskFailure>> + Send + 'static,
{
    ctx.check()?;
    let ids: Vec<String> = batch
        .tasks
        .iter()
        .map(|task| task_id_of(task).to_string())
        .collect();
    let keys: Vec<JoinKey> = ids.iter().map(|id| ctx.key(id, batch.stage)).collect();
    let tagged: Vec<(String, JoinKey)> = ids.iter().cloned().zip(keys.iter().cloned()).collect();
    let (replayed, fresh) = partition_replayed(&*ledger, tagged);
    prepare_fresh(&ctx.session, &fresh, ctx.attempt)?;

    let run = Arc::new(RunState {
        replayed,
        ..RunState::default()
    });
    let worker = Arc::new(worker);
    let session = Arc::clone(&ctx.session);
    let cancel = ctx.cancel.clone();
    let timing = ctx.timing;
    let shared = Arc::clone(&run);
    let wrapped = move |task: Task| {
        run_task(
            Arc::clone(&session),
            Arc::clone(&worker),
            task,
            cancel.clone(),
            timing,
            Arc::clone(&shared),
        )
    };
    let report = run_matrix_join(Engine::Rust, batch, config, semaphores, wrapped).await?;

    let skipped = take(&run.skipped);
    let started = take(&run.started);
    let forced = take(&run.forced);
    let cooperative = take(&run.cooperative);
    let mut by_task: BTreeMap<String, Vec<CompletionRecord>> = BTreeMap::new();
    let mut start_failed = BTreeSet::new();
    {
        let mut guard = ctx.session.lock();
        report
            .log
            .records()
            .iter()
            .try_for_each(|record| -> JoinResult<()> {
                let id = record.key.task_id.as_str();
                if run.replayed.contains(id) || skipped.contains(id) {
                    return Ok(());
                }
                if !started.contains(id) {
                    // `run_task` records a start failure without admitting the thread, so the task
                    // did not run. Report it; its key stays uncollected so a retry can run it.
                    start_failed.insert(id.to_string());
                    return Ok(());
                }
                let is_forced = forced.contains(id);
                let is_cooperative = cooperative.contains(id);
                let terminal = terminal_for(&record.outcome, is_forced, is_cooperative);
                apply_terminal_to_task(&mut guard, id, terminal)?;
                by_task
                    .entry(id.to_string())
                    .or_default()
                    .push(record.clone());
                Ok(())
            })?;
    }

    let stages = ids
        .iter()
        .zip(keys)
        .filter_map(|(id, key)| {
            let emit = if run.replayed.contains(id) {
                Emit::Deduplicated
            } else {
                let records = by_task.remove(id)?;
                ledger.emit(key.clone(), CompletionLog::from_records(records))
            };
            Some(StageEmit { key, emit })
        })
        .collect();
    Ok(JoinCompletion {
        stages,
        forced: sorted(forced),
        cancelled: sorted(cooperative),
        not_started: sorted(skipped),
        start_failed: start_failed.into_iter().collect(),
        undispatched: report.undispatched,
        cancel_requested: ctx.cancel.is_cancelled(),
    })
}

/// Runs a B6 nexus barrier join through `run` and collects each stage once per key.
///
/// `run` performs the staged fan-out and fan-in, normally by calling `run_nexus_barrier_join` with the
/// caller's transport. This keeps the Nexus endpoints out of `gsd-state`. Every thread of `plan` must be
/// bound and IDLE. All of them are started before `run` is awaited. If the cancel window closes first,
/// `run` is dropped and each started thread ends `FAILED` (`timed_out`). If any stage key is
/// already in `ledger`, the whole run is deduplicated and `run` is not called. A task named in two
/// stages is refused before any thread is written. An error after the threads start ends each thread
/// still `RUNNING` as `FAILED`, and nothing is collected.
pub async fn collect_nexus_completions<F, Fut>(
    ctx: &JoinContext,
    ledger: &mut CompletionLedger,
    plan: &NexusPlan,
    run: F,
) -> JoinResult<JoinCompletion>
where
    F: FnOnce() -> Fut,
    Fut: Future<Output = SchedulerResult<NexusJoinReport>>,
{
    ctx.check()?;
    let pin = Engine::Rust;
    let guard = JoinAffinityGuard::new(format!("join-seq-{}", ctx.join_seq), pin);
    guard
        .check_steps(
            plan.stages
                .iter()
                .flatten()
                .map(|task| plan.engines.get(task_id_of(task)).copied().unwrap_or(pin)),
        )
        .map_err(SchedulerError::from)?;
    reject_repeated_across_stages(plan)?;
    let stage_count = u32::try_from(plan.stages.len())
        .map_err(|_| JoinError::TooManyStages(plan.stages.len()))?;
    let stage_keys: Vec<JoinKey> = (0..stage_count)
        .zip(&plan.stages)
        .map(|(stage, tasks)| ctx.key(&participant_key(tasks), stage))
        .collect();
    let tagged: Vec<(String, JoinKey)> = stage_keys
        .iter()
        .map(|key| (key.task_id.clone(), key.clone()))
        .collect();
    let (replayed, _fresh) = partition_replayed(&*ledger, tagged);
    if !replayed.is_empty() {
        return Ok(JoinCompletion::deduplicated(&stage_keys));
    }

    let ids: Vec<String> = plan
        .stages
        .iter()
        .flatten()
        .map(|task| task_id_of(task).to_string())
        .collect::<BTreeSet<String>>()
        .into_iter()
        .collect();
    prepare_fresh(&ctx.session, &ids, ctx.attempt)?;
    ids.iter()
        .try_for_each(|id| start_task(&ctx.session, id))
        .inspect_err(|_| fail_running_threads(&ctx.session, &ids))?;

    let window = forced_after(ctx.cancel.clone(), ctx.timing.cooperative);
    let joined = tokio::select! {
        biased;
        result = run() => Some(result),
        () = window => None,
    };
    let (merges, forced) = match settle_nexus(&ctx.session, &stage_keys, &ids, joined) {
        Ok(settled) => settled,
        Err(error) => {
            fail_running_threads(&ctx.session, &ids);
            return Err(error);
        }
    };

    let stages = merges
        .into_iter()
        .map(|(key, log)| {
            let emit = ledger.emit(key.clone(), log);
            StageEmit { key, emit }
        })
        .collect();
    Ok(JoinCompletion {
        stages,
        forced,
        cancel_requested: ctx.cancel.is_cancelled(),
        ..JoinCompletion::default()
    })
}

/// Refuses a plan that names one task id in two stages. The first stage would end the thread, and the
/// second stage's terminal write would then fail after the first had already been written.
fn reject_repeated_across_stages(plan: &NexusPlan) -> JoinResult<()> {
    let mut first_stage: BTreeMap<&str, usize> = BTreeMap::new();
    plan.stages
        .iter()
        .enumerate()
        .flat_map(|(index, tasks)| tasks.iter().map(move |task| (index, task)))
        .try_for_each(|(index, task)| {
            let first = *first_stage.entry(task_id_of(task)).or_insert(index);
            if first != index {
                return Err(JoinError::Scheduler(SchedulerError::Other(format!(
                    "a task id appears in stage {first} and again in stage {index}"
                ))));
            }
            Ok(())
        })
}

/// Resolves every stage key and writes the terminal phase of each thread of a nexus run. Returns the
/// stage logs to collect and the tasks forced at the window. Stage keys are resolved before the first
/// thread is written.
fn settle_nexus(
    session: &Mutex<SessionState>,
    stage_keys: &[JoinKey],
    ids: &[String],
    joined: Option<SchedulerResult<NexusJoinReport>>,
) -> JoinResult<NexusSettlement> {
    let Some(result) = joined else {
        let mut guard = session.lock();
        ids.iter().try_for_each(|id| {
            apply_terminal_to_task(
                &mut guard,
                id,
                Terminal::Cancelled(TerminalReason::TimedOut),
            )
        })?;
        return Ok((Vec::new(), ids.to_vec()));
    };
    let merges = result?
        .stages
        .into_iter()
        .map(|merge| stage_key(stage_keys, merge.stage).map(|key| (key, merge.log)))
        .collect::<JoinResult<Vec<_>>>()?;
    let mut guard = session.lock();
    merges
        .iter()
        .flat_map(|(_, log)| log.records())
        .try_for_each(|record| {
            let terminal = nexus_terminal_for(&record.outcome);
            apply_terminal_to_task(&mut guard, &record.key.task_id, terminal)
        })?;
    Ok((merges, Vec::new()))
}

/// Ends each thread of `ids` that is still RUNNING as FAILED. Threads in any other phase are left as
/// they are, so a run that errors after its threads start leaves none of them RUNNING.
fn fail_running_threads(session: &Mutex<SessionState>, ids: &[String]) {
    let mut guard = session.lock();
    ids.iter().for_each(|id| {
        let Some(thread_id) = thread_for_task(&guard, id) else {
            return;
        };
        let running = guard
            .threads
            .get(&thread_id)
            .is_some_and(|thread| matches!(phase_of(thread, &thread_id), Ok(ThreadPhase::Running)));
        if running {
            apply_terminal(&mut guard, &thread_id, Terminal::Failed).expect(
                "thread id is a key of the session's threads map and the lock is held across the \
                 RUNNING check and this write, so RUNNING -> FAILED cannot be refused",
            );
        }
    });
}

/// Runs one matrix task under the cancel window and returns its result to the matrix join.
async fn run_task<W, Fut>(
    session: Arc<Mutex<SessionState>>,
    worker: Arc<W>,
    task: Task,
    cancel: CancelSignal,
    timing: CancelTiming,
    run: Arc<RunState>,
) -> Result<(), TaskFailure>
where
    W: Fn(Task, CancelSignal) -> Fut + Send + Sync,
    Fut: Future<Output = Result<(), TaskFailure>> + Send,
{
    let id = task_id_of(&task).to_string();
    if run.replayed.contains(&id) {
        return Ok(());
    }
    if cancel.is_cancelled() {
        run.skipped.lock().insert(id);
        return Ok(());
    }
    start_task(&session, &id).map_err(|error| TaskFailure::Exception(error.to_string()))?;
    run.started.lock().insert(id.clone());

    let window = forced_after(cancel.clone(), timing.cooperative);
    tokio::select! {
        biased;
        result = (*worker)(task, cancel.clone()) => {
            if result.is_err() && cancel.is_cancelled() {
                run.cooperative.lock().insert(id);
            }
            result
        }
        () = window => {
            run.forced.lock().insert(id);
            Err(TaskFailure::Exception(format!(
                "stopped when the cancel window of {:?} closed",
                timing.cooperative
            )))
        }
    }
}

/// Resolves once the marker is set and the cooperative window has elapsed after it. The window is walked
/// in [`CANCEL_SLICE`] slices and never runs past `cooperative`.
async fn forced_after(cancel: CancelSignal, cooperative: Duration) {
    cancel.cancelled().await;
    gsd_continuum::drive(cooperative, |remaining| async move {
        if remaining.is_zero() {
            return ControlFlow::Break(());
        }
        let slice = CANCEL_SLICE.min(remaining);
        sleep(slice).await;
        ControlFlow::Continue(remaining - slice)
    })
    .await;
}

/// Splits one join run's tagged keys into replays and fresh tags: the single dedup-before-refusal path.
///
/// A key already in `ledger` is a replay: it runs no worker and reports [`Emit::Deduplicated`],
/// even on a retry attempt and even when its thread has since left IDLE. Only the fresh remainder
/// reaches [`prepare_fresh`], so a retried-but-collected key never becomes [`JoinError::NotIdle`].
/// Both facts are preserved: the replayed tags (dedup fact) are returned for `Deduplicated`
/// emission, and the fresh tags still face the not-idle refusal (not-idle fact: thread + phase)
/// in `prepare_fresh`. Both join paths split here before any thread is checked or reset.
fn partition_replayed(
    ledger: &CompletionLedger,
    tagged: Vec<(String, JoinKey)>,
) -> (HashSet<String>, Vec<String>) {
    let mut replayed = HashSet::new();
    let mut fresh = Vec::new();
    tagged.into_iter().for_each(|(tag, key)| {
        if ledger.contains(&key) {
            replayed.insert(tag);
        } else {
            fresh.push(tag);
        }
    });
    (replayed, fresh)
}

/// Refuses unless every task in `ids` is bound to a thread that is IDLE. On a retry attempt (`attempt` above 1),
/// a thread that ended `CANCELLED_TIMED_OUT`, or `FAILED` by a timeout, is first returned to IDLE through its
/// retry reset. Every thread is checked before any is reset, so a refusal changes nothing.
/// Keys already collected never reach this check: both join paths split replays out first in
/// [`partition_replayed`], so a retried-but-collected key is deduplicated, not refused.
fn prepare_fresh(session: &Mutex<SessionState>, ids: &[String], attempt: u32) -> JoinResult<()> {
    let mut guard = session.lock();
    let mut resets = Vec::new();
    ids.iter().try_for_each(|id| -> JoinResult<()> {
        let thread_id =
            thread_for_task(&guard, id).ok_or_else(|| DispatchError::Unbound(id.clone()))?;
        let thread = guard
            .threads
            .get(&thread_id)
            .ok_or_else(|| DispatchError::UnknownThread(thread_id.clone()))?;
        let phase = phase_of(thread, &thread_id)?;
        match phase {
            ThreadPhase::Idle => {}
            ThreadPhase::CancelledTimedOut if attempt > 1 => resets.push(thread_id),
            ThreadPhase::Failed if attempt > 1 && ended_by_timeout(thread) => {
                resets.push(thread_id);
            }
            _ => {
                return Err(JoinError::NotIdle {
                    thread: thread_id,
                    phase: phase.as_str(),
                });
            }
        }
        Ok(())
    })?;
    resets
        .iter()
        .try_for_each(|thread_id| reset_for_retry(&mut guard, thread_id))
}

/// Returns a thread that ended `CANCELLED_TIMED_OUT`, or `FAILED` by a timeout, to IDLE through its retry reset,
/// and drops its terminal reason. Called only by [`prepare_fresh`] on a retry attempt.
fn reset_for_retry(state: &mut SessionState, thread_id: &str) -> JoinResult<()> {
    let thread = state
        .threads
        .get_mut(thread_id)
        .ok_or_else(|| DispatchError::UnknownThread(thread_id.to_string()))?;
    let from = phase_of(thread, thread_id)?;
    let next = if from == ThreadPhase::Failed {
        retry_reset_failed(from)
    } else {
        retry_reset(from)
    }
    .map_err(DispatchError::from)?;
    thread
        .metadata
        .insert(PHASE_KEY.to_string(), next.as_str().to_string());
    thread.metadata.remove(TERMINAL_REASON_KEY);
    thread.state = ThreadStateKind::Idle as i32;
    Ok(())
}

/// Admits and hands off the thread serving `task_id`, as the B7 dispatch wrapper does.
fn start_task(session: &Mutex<SessionState>, task_id: &str) -> JoinResult<()> {
    let mut guard = session.lock();
    let thread_id = thread_for_task(&guard, task_id)
        .ok_or_else(|| DispatchError::Unbound(task_id.to_string()))?;
    let phase = {
        let thread = guard
            .threads
            .get(&thread_id)
            .ok_or_else(|| DispatchError::UnknownThread(thread_id.clone()))?;
        phase_of(thread, &thread_id)?
    };
    if phase == ThreadPhase::Idle {
        admit_thread(&mut guard, &thread_id)?;
    }
    handoff_thread(&mut guard, &thread_id)?;
    Ok(())
}

/// Returns the thread's phase, read from its [`PHASE_KEY`] metadata.
pub(crate) fn phase_of(
    thread: &ThreadState,
    thread_id: &str,
) -> Result<ThreadPhase, DispatchError> {
    let raw = thread.metadata.get(PHASE_KEY).map_or("", String::as_str);
    ALL_PHASES
        .into_iter()
        .find(|phase| phase.as_str() == raw)
        .ok_or_else(|| DispatchError::UnknownPhase {
            thread: thread_id.to_string(),
            value: raw.to_string(),
        })
}

/// Whether the thread ended by a join timeout, which is recorded as `terminal_reason` `timed_out`.
fn ended_by_timeout(thread: &ThreadState) -> bool {
    thread.metadata.get(TERMINAL_REASON_KEY).map(String::as_str)
        == Some(TerminalReason::TimedOut.as_str())
}

/// Writes `terminal` to thread `thread_id` through the B1 transition table, and sets its proto state and
/// `terminal_reason` when it is a cancel. A timeout ends `FAILED`; a cancel ends `CANCELLED_TIMED_OUT`.
pub(crate) fn apply_terminal(
    state: &mut SessionState,
    thread_id: &str,
    terminal: Terminal,
) -> JoinResult<()> {
    let thread = state
        .threads
        .get_mut(thread_id)
        .ok_or_else(|| DispatchError::UnknownThread(thread_id.to_string()))?;
    let from = phase_of(thread, thread_id)?;
    let (to, kind) = match terminal {
        Terminal::Succeeded => (ThreadPhase::Succeeded, ThreadStateKind::Completed),
        Terminal::Failed => (ThreadPhase::Failed, ThreadStateKind::Failed),
        Terminal::Cancelled(TerminalReason::TimedOut) => {
            (ThreadPhase::Failed, ThreadStateKind::Failed)
        }
        Terminal::Cancelled(TerminalReason::Cancelled) => {
            (ThreadPhase::CancelledTimedOut, ThreadStateKind::Terminated)
        }
    };
    let next = transition(from, to).map_err(DispatchError::from)?;
    thread
        .metadata
        .insert(PHASE_KEY.to_string(), next.as_str().to_string());
    if let Terminal::Cancelled(reason) = terminal {
        thread
            .metadata
            .insert(TERMINAL_REASON_KEY.to_string(), reason.as_str().to_string());
    }
    thread.state = kind as i32;
    Ok(())
}

/// Writes `terminal` to the thread that serves task `task_id`, resolved through the task's binding.
fn apply_terminal_to_task(
    state: &mut SessionState,
    task_id: &str,
    terminal: Terminal,
) -> JoinResult<()> {
    let thread_id = thread_for_task(state, task_id)
        .ok_or_else(|| DispatchError::Unbound(task_id.to_string()))?;
    apply_terminal(state, &thread_id, terminal)
}

/// Maps a completion outcome to its terminal phase. A rate-limited task ends `FAILED`, like a failed one; its verdict
/// stays on the record.
///
/// An `E-TIMEOUT` failure ends `FAILED` with reason `timed_out`, as a matrix task stopped at the window
/// does. That code is set only by the nexus barrier join on a straggler — matrix worker failures carry
/// `E-INTERNAL` — so folding the old `nexus_terminal_for` arm in here changes no reachable matrix case:
/// a matrix timeout always arrives through `forced`/`cooperative`, which still win over the outcome code.
fn terminal_for(outcome: &TaskOutcome, forced: bool, cooperative: bool) -> Terminal {
    if forced {
        return Terminal::Cancelled(TerminalReason::TimedOut);
    }
    if cooperative {
        return Terminal::Cancelled(TerminalReason::Cancelled);
    }
    match outcome {
        TaskOutcome::Completed => Terminal::Succeeded,
        TaskOutcome::Failed { code, .. } if *code == PARTIAL_JOIN_TIMEOUT => {
            Terminal::Cancelled(TerminalReason::TimedOut)
        }
        TaskOutcome::Failed { .. } | TaskOutcome::RateLimited { .. } => Terminal::Failed,
    }
}

/// Maps a nexus record to its terminal by delegating to [`terminal_for`]: a nexus run has no cancel
/// window of its own, so both flags are false and an `E-TIMEOUT` straggler takes the shared timeout arm.
fn nexus_terminal_for(outcome: &TaskOutcome) -> Terminal {
    terminal_for(outcome, false, false)
}

fn task_id_of(task: &Task) -> &str {
    task.id.as_ref().map_or("", |id| id.value.as_str())
}

/// Identity of a nexus stage's participants: their task ids, sorted and length-prefixed, so two
/// stages share a key only when they hold the same ids.
fn participant_key(tasks: &[Task]) -> String {
    let ids: BTreeSet<&str> = tasks.iter().map(task_id_of).collect();
    ids.into_iter()
        .map(|id| format!("{}:{id}", id.len()))
        .collect()
}

/// Returns the key of `stage` from `stage_keys`, which holds one key per plan stage in stage order.
fn stage_key(stage_keys: &[JoinKey], stage: u32) -> JoinResult<JoinKey> {
    usize::try_from(stage)
        .ok()
        .and_then(|index| stage_keys.get(index))
        .cloned()
        .ok_or(JoinError::UnknownStage(stage))
}

fn take(set: &Mutex<HashSet<String>>) -> HashSet<String> {
    std::mem::take(&mut *set.lock())
}

fn sorted(set: HashSet<String>) -> Vec<String> {
    let mut values: Vec<String> = set.into_iter().collect();
    values.sort();
    values
}

#[cfg(test)]
pub(crate) mod test_fixtures {
    //! Session fixtures shared by the join and teardown tests.

    use gsd_governor::{Governor, GovernorConfig};
    use gsd_proto::gsd::v1::{
        Budget, BudgetRequest, CapabilityManifest, ChatThreadId, SessionId, SessionState,
        SubagentType, Task, TaskId, WorkflowDef,
    };

    use crate::session_create::{bind_thread, create_session, ThreadBinding};

    /// Agent type every fixture task and thread uses.
    pub(crate) const AGENT: &str = "w";

    /// Builds a task `id` of the fixture agent type.
    pub(crate) fn task(id: &str) -> Task {
        Task {
            id: Some(TaskId {
                value: id.to_string(),
            }),
            subagent_type: Some(SubagentType {
                value: AGENT.to_string(),
            }),
            ..Default::default()
        }
    }

    /// Creates session `s1` over the tasks named in `pairs` and binds each `(thread, task)` pair, each
    /// reserving `tokens` from the governor.
    pub(crate) async fn bound_state(
        pairs: &[(&str, &str)],
        tokens: i64,
    ) -> Result<SessionState, Box<dyn std::error::Error>> {
        bound_state_with(&Governor::new(GovernorConfig::default()), pairs, tokens).await
    }

    /// As [`bound_state`], but reserves through `governor`, so the caller can settle the same reservations.
    pub(crate) async fn bound_state_with(
        governor: &Governor,
        pairs: &[(&str, &str)],
        tokens: i64,
    ) -> Result<SessionState, Box<dyn std::error::Error>> {
        let workflow = WorkflowDef {
            name: "wf".to_string(),
            tasks: pairs.iter().map(|(_, task_id)| task(task_id)).collect(),
            budgets: Some(Budget {
                max_tokens: 10_000,
                max_wall_time_ms: 60_000,
                max_tool_calls: 100,
                max_cost_usd: 10.0,
            }),
            ..Default::default()
        };
        let mut state = create_session(
            SessionId {
                value: "s1".to_string(),
            },
            workflow,
        )?;
        for (thread, task_id) in pairs {
            bind_thread(
                &mut state,
                governor,
                ThreadBinding {
                    thread_id: ChatThreadId {
                        value: thread.to_string(),
                    },
                    task_id: TaskId {
                        value: task_id.to_string(),
                    },
                    manifest: CapabilityManifest {
                        subagent_type: Some(SubagentType {
                            value: AGENT.to_string(),
                        }),
                        ..Default::default()
                    },
                    reservation: BudgetRequest {
                        tokens,
                        ..Default::default()
                    },
                },
            )
            .await?;
        }
        Ok(state)
    }
}

#[cfg(test)]
mod tests {
    use super::test_fixtures::{bound_state, task, AGENT};
    use super::*;
    use gsd_scheduler::{CompletionKey, JoinTerminal, Provenance, StageMerge, VerdictEnvelope};
    use std::collections::{BTreeMap, HashMap};
    use std::future::Ready;
    use std::sync::atomic::{AtomicUsize, Ordering};

    type TestResult = Result<(), Box<dyn std::error::Error>>;

    fn semaphores() -> Arc<SemaphoreManager> {
        Arc::new(SemaphoreManager::new())
    }

    fn shared(state: SessionState) -> Arc<Mutex<SessionState>> {
        Arc::new(Mutex::new(state))
    }

    fn context(
        session: &Arc<Mutex<SessionState>>,
        join_seq: u64,
        timing: CancelTiming,
        cancel: CancelSignal,
    ) -> JoinContext {
        JoinContext {
            session: Arc::clone(session),
            join_seq,
            attempt: 1,
            timing,
            cancel,
        }
    }

    fn phase(
        session: &Arc<Mutex<SessionState>>,
        thread: &str,
    ) -> Result<ThreadPhase, Box<dyn std::error::Error>> {
        let guard = session.lock();
        let state = guard
            .threads
            .get(thread)
            .ok_or("thread missing from session")?;
        Ok(phase_of(state, thread)?)
    }

    fn metadata_of(session: &Arc<Mutex<SessionState>>, thread: &str) -> HashMap<String, String> {
        let guard = session.lock();
        guard
            .threads
            .get(thread)
            .expect("thread missing from session")
            .metadata
            .clone()
    }

    #[test]
    #[should_panic(expected = "thread missing from session")]
    fn metadata_of_a_missing_thread_panics() {
        let session = shared(SessionState::default());
        metadata_of(&session, "absent");
    }

    fn state_kind(session: &Arc<Mutex<SessionState>>, thread: &str) -> i32 {
        let guard = session.lock();
        guard.threads.get(thread).map_or(-1, |state| state.state)
    }

    fn batch(stage: u32, ids: &[&str]) -> MatrixBatch {
        MatrixBatch {
            stage,
            tasks: ids.iter().map(|id| task(id)).collect(),
            attempts: HashMap::new(),
            engines: HashMap::new(),
        }
    }

    /// Worker that counts its calls and succeeds at once.
    fn counting(
        calls: Arc<AtomicUsize>,
    ) -> impl Fn(Task, CancelSignal) -> Ready<Result<(), TaskFailure>> + Send + Sync + 'static {
        move |_task: Task, _cancel: CancelSignal| {
            calls.fetch_add(1, Ordering::SeqCst);
            std::future::ready(Ok(()))
        }
    }

    fn stage_report(stage: u32, records: Vec<(&str, TaskOutcome)>) -> NexusJoinReport {
        let records = records
            .into_iter()
            .map(|(id, outcome)| CompletionRecord {
                key: CompletionKey {
                    stage,
                    depth: 0,
                    creation: 0,
                    task_id: id.to_string(),
                },
                provenance: Provenance {
                    producer: AGENT.to_string(),
                    attempt: 1,
                    verdict: VerdictEnvelope::from_outcome(&outcome),
                },
                outcome,
            })
            .collect();
        NexusJoinReport {
            stages: vec![StageMerge {
                stage,
                log: CompletionLog::from_records(records),
                outputs: BTreeMap::new(),
            }],
            partial_timeouts: Vec::new(),
            failed: Vec::new(),
            terminal: JoinTerminal::PartialSuccess,
        }
    }

    #[test]
    fn cancel_marker_key_sanitizes_like_the_runner() {
        assert_eq!(cancel_marker_key("run/1 x"), "cancel/run_1_x");
        assert_eq!(cancel_marker_key("a.b-c_d"), "cancel/a.b-c_d");
        assert_eq!(cancel_marker_key(".."), "cancel/__");
        assert_eq!(cancel_marker_key(""), "cancel/_");
    }

    #[test]
    fn default_timing_is_three_seconds_in_half_second_slices() {
        let timing = CancelTiming::default();
        assert_eq!(timing.cooperative, Duration::from_secs(3));
        assert_eq!(CANCEL_SLICE, Duration::from_millis(500));
    }

    #[test]
    fn ledger_drops_a_second_emission_under_the_same_key() {
        let mut ledger = CompletionLedger::default();
        let key = JoinKey {
            task_id: "t1".to_string(),
            stage: 0,
            join_seq: 1,
            attempt: 1,
        };
        let first = CompletionLog::from_records(Vec::new());
        assert_eq!(ledger.emit(key.clone(), first.clone()), Emit::Collected);
        let late = CompletionRecord {
            key: CompletionKey {
                stage: 0,
                depth: 0,
                creation: 0,
                task_id: "late".to_string(),
            },
            provenance: Provenance {
                producer: AGENT.to_string(),
                attempt: 1,
                verdict: VerdictEnvelope::from_outcome(&TaskOutcome::Completed),
            },
            outcome: TaskOutcome::Completed,
        };
        assert_eq!(
            ledger.emit(key.clone(), CompletionLog::from_records(vec![late])),
            Emit::Deduplicated
        );
        assert_eq!(ledger.len(), 1);
        assert_eq!(ledger.log(&key), Some(&first));
        // Another task at the same stage and join seq is a different key and is collected.
        let other_task = JoinKey {
            task_id: "t2".to_string(),
            ..key.clone()
        };
        assert_eq!(ledger.emit(other_task, first.clone()), Emit::Collected);
        // A different attempt is a different key and is collected.
        let retry = JoinKey { attempt: 2, ..key };
        assert_eq!(ledger.emit(retry, first), Emit::Collected);
        assert_eq!(ledger.len(), 3);
    }

    #[test]
    fn participant_key_is_order_free_and_unambiguous() {
        let ids = |names: &[&str]| names.iter().map(|name| task(name)).collect::<Vec<Task>>();
        assert_eq!(
            participant_key(&ids(&["t2", "t1"])),
            participant_key(&ids(&["t1", "t2"]))
        );
        assert_ne!(
            participant_key(&ids(&["ab", "c"])),
            participant_key(&ids(&["a", "bc"]))
        );
    }

    #[tokio::test]
    async fn completion_is_collected_once_and_duplicates_are_dropped() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1"), ("th2", "t2")], 1).await?);
        let (_control, signal) = cancel_channel();
        let ctx = context(&session, 1, CancelTiming::default(), signal);
        let mut ledger = CompletionLedger::default();
        let calls = Arc::new(AtomicUsize::new(0));

        let first = collect_matrix_completions(
            &ctx,
            &mut ledger,
            batch(0, &["t1", "t2"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;
        assert_eq!(
            first.stages,
            vec![
                StageEmit {
                    key: JoinKey {
                        task_id: "t1".to_string(),
                        stage: 0,
                        join_seq: 1,
                        attempt: 1,
                    },
                    emit: Emit::Collected,
                },
                StageEmit {
                    key: JoinKey {
                        task_id: "t2".to_string(),
                        stage: 0,
                        join_seq: 1,
                        attempt: 1,
                    },
                    emit: Emit::Collected,
                },
            ]
        );
        assert_eq!(calls.load(Ordering::SeqCst), 2);
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Succeeded);
        assert_eq!(phase(&session, "th2")?, ThreadPhase::Succeeded);

        // Re-emitting the same (task, stage, join seq, attempt) keys neither reruns nor reapplies.
        let second = collect_matrix_completions(
            &ctx,
            &mut ledger,
            batch(0, &["t1", "t2"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;
        assert_eq!(second.stages.len(), 2);
        for stage in &second.stages {
            assert_eq!(stage.emit, Emit::Deduplicated);
        }
        assert_eq!(calls.load(Ordering::SeqCst), 2);
        assert_eq!(ledger.len(), 2);
        Ok(())
    }

    #[tokio::test(start_paused = true)]
    async fn cancel_past_the_cooperative_window_ends_failed_timed_out() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1")], 1).await?);
        let (control, signal) = cancel_channel();
        let timing = CancelTiming {
            cooperative: Duration::from_millis(30),
        };
        let ctx = context(&session, 7, timing, signal);
        let mut ledger = CompletionLedger::default();
        let never =
            |_task: Task, _cancel: CancelSignal| std::future::pending::<Result<(), TaskFailure>>();
        let request = async {
            sleep(Duration::from_millis(10)).await;
            control.request("corr-1", "test", 0.0, timing)
        };

        let (joined, marker) = tokio::join!(
            collect_matrix_completions(
                &ctx,
                &mut ledger,
                batch(0, &["t1"]),
                DispatchConfig::default(),
                semaphores(),
                never,
            ),
            request
        );
        let completion = joined?;

        assert_eq!(marker.key, "cancel/corr-1");
        assert_eq!(completion.forced, vec!["t1".to_string()]);
        assert!(completion.cancel_requested);
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Failed);
        assert_eq!(
            metadata_of(&session, "th1")
                .get(TERMINAL_REASON_KEY)
                .map(String::as_str),
            Some("timed_out")
        );
        assert_eq!(state_kind(&session, "th1"), ThreadStateKind::Failed as i32);
        Ok(())
    }

    #[tokio::test(start_paused = true)]
    async fn worker_that_stops_inside_the_window_ends_cancelled_with_reason() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1")], 1).await?);
        let (control, signal) = cancel_channel();
        let timing = CancelTiming {
            cooperative: Duration::from_secs(3),
        };
        let ctx = context(&session, 2, timing, signal);
        let mut ledger = CompletionLedger::default();
        let cooperative = |_task: Task, cancel: CancelSignal| async move {
            cancel.cancelled().await;
            Err::<(), TaskFailure>(TaskFailure::Exception("stopped at cancel".to_string()))
        };
        let request = async {
            sleep(Duration::from_millis(10)).await;
            control.request("corr-2", "test", 0.0, timing)
        };

        let (joined, _marker) = tokio::join!(
            collect_matrix_completions(
                &ctx,
                &mut ledger,
                batch(0, &["t1"]),
                DispatchConfig::default(),
                semaphores(),
                cooperative,
            ),
            request
        );
        let completion = joined?;

        assert_eq!(completion.cancelled, vec!["t1".to_string()]);
        assert!(completion.forced.is_empty());
        assert_eq!(phase(&session, "th1")?, ThreadPhase::CancelledTimedOut);
        assert_eq!(
            metadata_of(&session, "th1")
                .get(TERMINAL_REASON_KEY)
                .map(String::as_str),
            Some("cancelled")
        );
        Ok(())
    }

    #[tokio::test]
    async fn task_not_started_after_cancel_is_left_untouched() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1")], 1).await?);
        let (control, signal) = cancel_channel();
        let timing = CancelTiming::default();
        let _marker = control.request("corr-3", "test", 0.0, timing);
        let ctx = context(&session, 3, timing, signal);
        let mut ledger = CompletionLedger::default();
        let calls = Arc::new(AtomicUsize::new(0));

        let completion = collect_matrix_completions(
            &ctx,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;

        assert_eq!(calls.load(Ordering::SeqCst), 0);
        assert_eq!(completion.not_started, vec!["t1".to_string()]);
        assert!(completion.stages.is_empty());
        assert!(ledger.is_empty());
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Idle);
        Ok(())
    }

    #[tokio::test(start_paused = true)]
    async fn cancelled_join_retried_under_the_same_key_applies_its_completion_once() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1")], 1).await?);
        let (control, signal) = cancel_channel();
        let timing = CancelTiming {
            cooperative: Duration::from_secs(3),
        };
        let ctx = context(&session, 20, timing, signal);
        let mut ledger = CompletionLedger::default();
        let calls = Arc::new(AtomicUsize::new(0));
        let entered = Arc::clone(&calls);
        // Each run counts itself, then stops with a failure once the cancel marker is set.
        let cooperative = move |_task: Task, cancel: CancelSignal| {
            entered.fetch_add(1, Ordering::SeqCst);
            async move {
                cancel.cancelled().await;
                Err::<(), TaskFailure>(TaskFailure::Exception("stopped at cancel".to_string()))
            }
        };
        let request = async {
            sleep(Duration::from_millis(10)).await;
            control.request("corr-20", "test", 0.0, timing)
        };

        let (joined, _marker) = tokio::join!(
            collect_matrix_completions(
                &ctx,
                &mut ledger,
                batch(0, &["t1"]),
                DispatchConfig::default(),
                semaphores(),
                cooperative,
            ),
            request
        );
        let cancelled = joined?;
        let key = JoinKey {
            task_id: "t1".to_string(),
            stage: 0,
            join_seq: 20,
            attempt: 1,
        };
        assert_eq!(cancelled.cancelled, vec!["t1".to_string()]);
        assert_eq!(
            cancelled.stages,
            vec![StageEmit {
                key: key.clone(),
                emit: Emit::Collected,
            }]
        );
        assert_eq!(phase(&session, "th1")?, ThreadPhase::CancelledTimedOut);

        // Retry under the same (stage, join seq, attempt) with an uncancelled signal.
        let (_fresh_control, fresh) = cancel_channel();
        let retry_ctx = context(&session, 20, timing, fresh);
        let retry = collect_matrix_completions(
            &retry_ctx,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;

        assert_eq!(
            retry.stages,
            vec![StageEmit {
                key: key.clone(),
                emit: Emit::Deduplicated,
            }]
        );
        assert_eq!(
            calls.load(Ordering::SeqCst),
            1,
            "the retry must not run the worker"
        );
        assert_eq!(ledger.len(), 1);
        assert_eq!(ledger.log(&key).map(|log| log.records().len()), Some(1));
        assert_eq!(phase(&session, "th1")?, ThreadPhase::CancelledTimedOut);
        assert_eq!(
            metadata_of(&session, "th1")
                .get(TERMINAL_REASON_KEY)
                .map(String::as_str),
            Some("cancelled")
        );
        Ok(())
    }

    #[tokio::test(start_paused = true)]
    async fn timed_out_join_retried_under_the_same_key_applies_its_completion_once() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1")], 1).await?);
        let (control, signal) = cancel_channel();
        let timing = CancelTiming {
            cooperative: Duration::from_millis(30),
        };
        let ctx = context(&session, 21, timing, signal);
        let mut ledger = CompletionLedger::default();
        let calls = Arc::new(AtomicUsize::new(0));
        let entered = Arc::clone(&calls);
        // The first run never stops on its own, so the cooperative window forces it.
        let never = move |_task: Task, _cancel: CancelSignal| {
            entered.fetch_add(1, Ordering::SeqCst);
            std::future::pending::<Result<(), TaskFailure>>()
        };
        let request = async {
            sleep(Duration::from_millis(10)).await;
            control.request("corr-21", "test", 0.0, timing)
        };

        let (joined, _marker) = tokio::join!(
            collect_matrix_completions(
                &ctx,
                &mut ledger,
                batch(0, &["t1"]),
                DispatchConfig::default(),
                semaphores(),
                never,
            ),
            request
        );
        let timed_out = joined?;
        let key = JoinKey {
            task_id: "t1".to_string(),
            stage: 0,
            join_seq: 21,
            attempt: 1,
        };
        assert_eq!(timed_out.forced, vec!["t1".to_string()]);
        assert_eq!(
            timed_out.stages,
            vec![StageEmit {
                key: key.clone(),
                emit: Emit::Collected,
            }]
        );
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Failed);

        // Retry under the same (stage, join seq, attempt) with an uncancelled signal.
        let (_fresh_control, fresh) = cancel_channel();
        let retry_ctx = context(&session, 21, timing, fresh);
        let retry = collect_matrix_completions(
            &retry_ctx,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;

        assert_eq!(
            retry.stages,
            vec![StageEmit {
                key: key.clone(),
                emit: Emit::Deduplicated,
            }]
        );
        assert_eq!(
            calls.load(Ordering::SeqCst),
            1,
            "the retry must not run the worker"
        );
        assert_eq!(ledger.len(), 1);
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Failed);
        assert_eq!(
            metadata_of(&session, "th1")
                .get(TERMINAL_REASON_KEY)
                .map(String::as_str),
            Some("timed_out")
        );
        Ok(())
    }

    #[tokio::test(start_paused = true)]
    async fn cancelled_attempt_is_reset_and_retried_once_per_key() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1")], 1).await?);
        let (control, signal) = cancel_channel();
        let timing = CancelTiming {
            cooperative: Duration::from_secs(3),
        };
        let ctx = context(&session, 22, timing, signal);
        let mut ledger = CompletionLedger::default();
        let calls = Arc::new(AtomicUsize::new(0));
        let entered = Arc::clone(&calls);
        // Attempt 1 counts itself, then stops with a failure once the cancel marker is set.
        let cooperative = move |_task: Task, cancel: CancelSignal| {
            entered.fetch_add(1, Ordering::SeqCst);
            async move {
                cancel.cancelled().await;
                Err::<(), TaskFailure>(TaskFailure::Exception("stopped at cancel".to_string()))
            }
        };
        let request = async {
            sleep(Duration::from_millis(10)).await;
            control.request("corr-22", "test", 0.0, timing)
        };

        let (joined, _marker) = tokio::join!(
            collect_matrix_completions(
                &ctx,
                &mut ledger,
                batch(0, &["t1"]),
                DispatchConfig::default(),
                semaphores(),
                cooperative,
            ),
            request
        );
        let cancelled = joined?;
        let attempt_1 = JoinKey {
            task_id: "t1".to_string(),
            stage: 0,
            join_seq: 22,
            attempt: 1,
        };
        let attempt_2 = JoinKey {
            attempt: 2,
            ..attempt_1.clone()
        };
        assert_eq!(cancelled.cancelled, vec!["t1".to_string()]);
        assert_eq!(
            cancelled.stages,
            vec![StageEmit {
                key: attempt_1.clone(),
                emit: Emit::Collected,
            }]
        );
        assert_eq!(phase(&session, "th1")?, ThreadPhase::CancelledTimedOut);

        // Retry at attempt 2 on a fresh signal. The retry path returns the cancelled thread to IDLE
        // through the retry reset, then runs the task once under the attempt-2 key.
        let (_fresh_control, fresh) = cancel_channel();
        let retry_ctx = JoinContext {
            attempt: 2,
            ..context(&session, 22, timing, fresh.clone())
        };
        let retried = collect_matrix_completions(
            &retry_ctx,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;
        assert_eq!(
            retried.stages,
            vec![StageEmit {
                key: attempt_2.clone(),
                emit: Emit::Collected,
            }]
        );
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Succeeded);
        assert!(!metadata_of(&session, "th1").contains_key(TERMINAL_REASON_KEY));

        // Replays of both attempts are deduplicated: no worker runs and the thread is unchanged.
        let replay_2 = JoinContext {
            attempt: 2,
            ..context(&session, 22, timing, fresh.clone())
        };
        let replayed_2 = collect_matrix_completions(
            &replay_2,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;
        assert_eq!(
            replayed_2.stages,
            vec![StageEmit {
                key: attempt_2.clone(),
                emit: Emit::Deduplicated,
            }]
        );
        let replay_1 = JoinContext {
            attempt: 1,
            ..context(&session, 22, timing, fresh)
        };
        let replayed_1 = collect_matrix_completions(
            &replay_1,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;
        assert_eq!(
            replayed_1.stages,
            vec![StageEmit {
                key: attempt_1.clone(),
                emit: Emit::Deduplicated,
            }]
        );

        assert_eq!(
            calls.load(Ordering::SeqCst),
            2,
            "one worker run per attempt; replays run none"
        );
        assert_eq!(ledger.len(), 2);
        assert_eq!(
            ledger.log(&attempt_1).map(|log| log.records().len()),
            Some(1)
        );
        assert_eq!(
            ledger.log(&attempt_2).map(|log| log.records().len()),
            Some(1)
        );
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Succeeded);
        Ok(())
    }

    #[tokio::test(start_paused = true)]
    async fn cancelled_thread_is_refused_by_a_join_that_is_not_a_retry() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1")], 1).await?);
        let (control, signal) = cancel_channel();
        let timing = CancelTiming {
            cooperative: Duration::from_secs(3),
        };
        let ctx = context(&session, 23, timing, signal);
        let mut ledger = CompletionLedger::default();
        let cooperative = |_task: Task, cancel: CancelSignal| async move {
            cancel.cancelled().await;
            Err::<(), TaskFailure>(TaskFailure::Exception("stopped at cancel".to_string()))
        };
        let request = async {
            sleep(Duration::from_millis(10)).await;
            control.request("corr-23", "test", 0.0, timing)
        };

        let (joined, _marker) = tokio::join!(
            collect_matrix_completions(
                &ctx,
                &mut ledger,
                batch(0, &["t1"]),
                DispatchConfig::default(),
                semaphores(),
                cooperative,
            ),
            request
        );
        assert_eq!(joined?.cancelled, vec!["t1".to_string()]);
        assert_eq!(phase(&session, "th1")?, ThreadPhase::CancelledTimedOut);

        // A join at a new join seq is not a retry, so the cancelled thread is refused and left as it is.
        let (_next_control, next) = cancel_channel();
        let next_ctx = context(&session, 24, timing, next);
        let calls = Arc::new(AtomicUsize::new(0));
        let refused = collect_matrix_completions(
            &next_ctx,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await;
        match refused {
            Err(JoinError::NotIdle {
                thread,
                phase: found,
            }) => {
                assert_eq!(thread, "th1");
                assert_eq!(found, "CANCELLED_TIMED_OUT");
            }
            other => return Err(format!("expected NotIdle, got {other:?}").into()),
        }
        assert_eq!(calls.load(Ordering::SeqCst), 0);
        assert_eq!(ledger.len(), 1);
        assert_eq!(phase(&session, "th1")?, ThreadPhase::CancelledTimedOut);
        Ok(())
    }

    #[tokio::test(start_paused = true)]
    async fn timed_out_attempt_is_reset_and_retried_once_per_key() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1")], 1).await?);
        let (control, signal) = cancel_channel();
        let timing = CancelTiming {
            cooperative: Duration::from_millis(30),
        };
        let ctx = context(&session, 25, timing, signal);
        let mut ledger = CompletionLedger::default();
        let calls = Arc::new(AtomicUsize::new(0));
        let entered = Arc::clone(&calls);
        // Attempt 1 never stops on its own, so the cooperative window forces it: the thread ends FAILED (timed_out).
        let never = move |_task: Task, _cancel: CancelSignal| {
            entered.fetch_add(1, Ordering::SeqCst);
            std::future::pending::<Result<(), TaskFailure>>()
        };
        let request = async {
            sleep(Duration::from_millis(10)).await;
            control.request("corr-25", "test", 0.0, timing)
        };

        let (joined, _marker) = tokio::join!(
            collect_matrix_completions(
                &ctx,
                &mut ledger,
                batch(0, &["t1"]),
                DispatchConfig::default(),
                semaphores(),
                never,
            ),
            request
        );
        let timed_out = joined?;
        let attempt_1 = JoinKey {
            task_id: "t1".to_string(),
            stage: 0,
            join_seq: 25,
            attempt: 1,
        };
        let attempt_2 = JoinKey {
            attempt: 2,
            ..attempt_1.clone()
        };
        assert_eq!(timed_out.forced, vec!["t1".to_string()]);
        assert_eq!(
            timed_out.stages,
            vec![StageEmit {
                key: attempt_1.clone(),
                emit: Emit::Collected,
            }]
        );
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Failed);
        assert_eq!(
            metadata_of(&session, "th1")
                .get(TERMINAL_REASON_KEY)
                .map(String::as_str),
            Some("timed_out")
        );

        // Retry at attempt 2 on a fresh signal. The retry path resets the timed-out thread to IDLE, then runs
        // the task once under the attempt-2 key.
        let (_fresh_control, fresh) = cancel_channel();
        let retry_ctx = JoinContext {
            attempt: 2,
            ..context(&session, 25, timing, fresh.clone())
        };
        let retried = collect_matrix_completions(
            &retry_ctx,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;
        assert_eq!(
            retried.stages,
            vec![StageEmit {
                key: attempt_2.clone(),
                emit: Emit::Collected,
            }]
        );
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Succeeded);
        assert!(!metadata_of(&session, "th1").contains_key(TERMINAL_REASON_KEY));

        // Replays of both attempts are deduplicated: no worker runs and the thread is unchanged.
        let replay_2 = JoinContext {
            attempt: 2,
            ..context(&session, 25, timing, fresh.clone())
        };
        let replayed_2 = collect_matrix_completions(
            &replay_2,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;
        assert_eq!(
            replayed_2.stages,
            vec![StageEmit {
                key: attempt_2.clone(),
                emit: Emit::Deduplicated,
            }]
        );
        let replay_1 = JoinContext {
            attempt: 1,
            ..context(&session, 25, timing, fresh)
        };
        let replayed_1 = collect_matrix_completions(
            &replay_1,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;
        assert_eq!(
            replayed_1.stages,
            vec![StageEmit {
                key: attempt_1.clone(),
                emit: Emit::Deduplicated,
            }]
        );

        assert_eq!(
            calls.load(Ordering::SeqCst),
            2,
            "one worker run per attempt; replays run none"
        );
        assert_eq!(ledger.len(), 2);
        assert_eq!(
            ledger.log(&attempt_1).map(|log| log.records().len()),
            Some(1)
        );
        assert_eq!(
            ledger.log(&attempt_2).map(|log| log.records().len()),
            Some(1)
        );
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Succeeded);
        Ok(())
    }

    #[tokio::test]
    async fn failed_thread_without_a_timeout_is_refused_by_a_retry() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1")], 1).await?);
        let (_control, signal) = cancel_channel();
        let ctx = context(&session, 26, CancelTiming::default(), signal);
        let mut ledger = CompletionLedger::default();
        let calls = Arc::new(AtomicUsize::new(0));
        // Attempt 1 fails outright with no cancel, so the thread ends FAILED with no terminal reason.
        let failing = |_task: Task, _cancel: CancelSignal| {
            std::future::ready(Err::<(), TaskFailure>(TaskFailure::Exception(
                "boom".to_string(),
            )))
        };
        let first = collect_matrix_completions(
            &ctx,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            failing,
        )
        .await?;
        assert_eq!(first.stages.len(), 1);
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Failed);
        assert!(!metadata_of(&session, "th1").contains_key(TERMINAL_REASON_KEY));

        // A retry at attempt 2 must not reset it: the thread did not end by a timeout.
        let (_fresh_control, fresh) = cancel_channel();
        let retry_ctx = JoinContext {
            attempt: 2,
            ..context(&session, 26, CancelTiming::default(), fresh)
        };
        let refused = collect_matrix_completions(
            &retry_ctx,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await;
        match refused {
            Err(JoinError::NotIdle {
                thread,
                phase: found,
            }) => {
                assert_eq!(thread, "th1");
                assert_eq!(found, "FAILED");
            }
            other => return Err(format!("expected NotIdle, got {other:?}").into()),
        }
        assert_eq!(calls.load(Ordering::SeqCst), 0);
        assert_eq!(ledger.len(), 1);
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Failed);
        Ok(())
    }

    #[tokio::test]
    async fn nexus_completion_applies_outcomes_and_dedups_the_rerun() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1"), ("th2", "t2")], 1).await?);
        let (_control, signal) = cancel_channel();
        let ctx = context(&session, 4, CancelTiming::default(), signal);
        let mut ledger = CompletionLedger::default();
        let plan = NexusPlan {
            join_id: "j".to_string(),
            stages: vec![vec![task("t1"), task("t2")]],
            engines: HashMap::new(),
        };
        let calls = Arc::new(AtomicUsize::new(0));
        let report = || {
            stage_report(
                0,
                vec![
                    ("t1", TaskOutcome::Completed),
                    (
                        "t2",
                        TaskOutcome::Failed {
                            code: "E-TIMEOUT",
                            message: "partial-join timeout".to_string(),
                        },
                    ),
                ],
            )
        };

        let counter = Arc::clone(&calls);
        let first = collect_nexus_completions(&ctx, &mut ledger, &plan, || {
            counter.fetch_add(1, Ordering::SeqCst);
            std::future::ready(Ok::<NexusJoinReport, SchedulerError>(report()))
        })
        .await?;
        assert_eq!(first.stages[0].emit, Emit::Collected);
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Succeeded);
        // A nexus straggler ends FAILED (timed_out), so a retry attempt can reset it.
        assert_eq!(phase(&session, "th2")?, ThreadPhase::Failed);
        assert_eq!(
            metadata_of(&session, "th2")
                .get(TERMINAL_REASON_KEY)
                .map(String::as_str),
            Some("timed_out")
        );

        let counter = Arc::clone(&calls);
        let second = collect_nexus_completions(&ctx, &mut ledger, &plan, || {
            counter.fetch_add(1, Ordering::SeqCst);
            std::future::ready(Ok::<NexusJoinReport, SchedulerError>(report()))
        })
        .await?;
        assert_eq!(second.stages[0].emit, Emit::Deduplicated);
        assert_eq!(calls.load(Ordering::SeqCst), 1);
        Ok(())
    }

    #[tokio::test(start_paused = true)]
    async fn nexus_cancel_past_the_window_stops_every_started_thread() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1"), ("th2", "t2")], 1).await?);
        let (control, signal) = cancel_channel();
        let timing = CancelTiming {
            cooperative: Duration::from_millis(30),
        };
        let ctx = context(&session, 5, timing, signal);
        let mut ledger = CompletionLedger::default();
        let plan = NexusPlan {
            join_id: "j".to_string(),
            stages: vec![vec![task("t1")], vec![task("t2")]],
            engines: HashMap::new(),
        };
        let request = async {
            sleep(Duration::from_millis(10)).await;
            control.request("corr-4", "test", 0.0, timing)
        };

        let (joined, _marker) = tokio::join!(
            collect_nexus_completions(&ctx, &mut ledger, &plan, || {
                std::future::pending::<SchedulerResult<NexusJoinReport>>()
            }),
            request
        );
        let completion = joined?;

        assert_eq!(completion.forced, vec!["t1".to_string(), "t2".to_string()]);
        assert!(completion.stages.is_empty());
        assert!(ledger.is_empty());
        for thread in ["th1", "th2"] {
            assert_eq!(phase(&session, thread)?, ThreadPhase::Failed);
            assert_eq!(
                metadata_of(&session, thread)
                    .get(TERMINAL_REASON_KEY)
                    .map(String::as_str),
                Some("timed_out")
            );
        }
        Ok(())
    }

    #[tokio::test]
    async fn not_run_task_is_not_collected_so_a_replay_runs_it() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1")], 1).await?);
        let (control, signal) = cancel_channel();
        let timing = CancelTiming::default();
        let _marker = control.request("corr-5", "test", 0.0, timing);
        let ctx = context(&session, 9, timing, signal);
        let mut ledger = CompletionLedger::default();
        let calls = Arc::new(AtomicUsize::new(0));

        let cancelled = collect_matrix_completions(
            &ctx,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;
        assert_eq!(cancelled.not_started, vec!["t1".to_string()]);
        assert!(cancelled.stages.is_empty());
        assert!(ledger.is_empty());

        let (_fresh_control, fresh) = cancel_channel();
        let replay_ctx = context(&session, 9, timing, fresh);
        let replay = collect_matrix_completions(
            &replay_ctx,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;
        assert_eq!(calls.load(Ordering::SeqCst), 1);
        assert_eq!(replay.stages[0].emit, Emit::Collected);
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Succeeded);
        Ok(())
    }

    #[tokio::test]
    async fn replayed_task_is_not_rerun_while_a_new_task_runs() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1"), ("th2", "t2")], 1).await?);
        let (_control, signal) = cancel_channel();
        let ctx = context(&session, 8, CancelTiming::default(), signal);
        let mut ledger = CompletionLedger::default();
        let calls = Arc::new(AtomicUsize::new(0));

        collect_matrix_completions(
            &ctx,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;
        assert_eq!(calls.load(Ordering::SeqCst), 1);

        let second = collect_matrix_completions(
            &ctx,
            &mut ledger,
            batch(0, &["t1", "t2"]),
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;
        assert_eq!(calls.load(Ordering::SeqCst), 2);
        assert_eq!(second.stages.len(), 2);
        assert_eq!(second.stages[0].emit, Emit::Deduplicated);
        assert_eq!(second.stages[1].emit, Emit::Collected);
        assert_eq!(second.stages[1].key.task_id, "t2");
        assert_eq!(ledger.len(), 2);
        assert_eq!(phase(&session, "th2")?, ThreadPhase::Succeeded);
        Ok(())
    }

    #[tokio::test]
    async fn rate_limited_outcome_fails_the_thread_and_collects_its_key() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1")], 1).await?);
        let (_control, signal) = cancel_channel();
        let ctx = context(&session, 10, CancelTiming::default(), signal);
        let mut ledger = CompletionLedger::default();
        let limited = |_task: Task, _cancel: CancelSignal| {
            std::future::ready(Err::<(), TaskFailure>(TaskFailure::RateLimited {
                retry_after: None,
            }))
        };

        let completion = collect_matrix_completions(
            &ctx,
            &mut ledger,
            batch(0, &["t1"]),
            DispatchConfig::default(),
            semaphores(),
            limited,
        )
        .await?;

        // A rate-limited task ends FAILED. Its verdict stays on the record, so its key is collected.
        assert_eq!(completion.stages.len(), 1);
        assert_eq!(completion.stages[0].key.task_id, "t1");
        assert_eq!(completion.stages[0].emit, Emit::Collected);
        assert_eq!(ledger.len(), 1);
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Failed);
        Ok(())
    }

    #[tokio::test]
    async fn nexus_error_after_start_leaves_no_thread_running() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1"), ("th2", "t2")], 1).await?);
        let (_control, signal) = cancel_channel();
        let ctx = context(&session, 11, CancelTiming::default(), signal);
        let mut ledger = CompletionLedger::default();
        let plan = NexusPlan {
            join_id: String::new(),
            stages: vec![vec![task("t1"), task("t2")]],
            engines: HashMap::new(),
        };

        let refused = collect_nexus_completions(&ctx, &mut ledger, &plan, || {
            std::future::ready(Err::<NexusJoinReport, SchedulerError>(
                SchedulerError::Other("nexus join id must be non-empty".to_string()),
            ))
        })
        .await;

        assert!(matches!(
            refused,
            Err(JoinError::Scheduler(SchedulerError::Other(_)))
        ));
        assert!(ledger.is_empty());
        for thread in ["th1", "th2"] {
            assert_ne!(phase(&session, thread)?, ThreadPhase::Running);
        }
        Ok(())
    }

    #[tokio::test]
    async fn task_repeated_across_nexus_stages_is_refused_before_any_write() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1")], 1).await?);
        let (_control, signal) = cancel_channel();
        let ctx = context(&session, 12, CancelTiming::default(), signal);
        let mut ledger = CompletionLedger::default();
        let plan = NexusPlan {
            join_id: "j".to_string(),
            stages: vec![vec![task("t1")], vec![task("t1")]],
            engines: HashMap::new(),
        };
        let calls = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&calls);

        let refused = collect_nexus_completions(&ctx, &mut ledger, &plan, || {
            counter.fetch_add(1, Ordering::SeqCst);
            std::future::ready(Ok::<NexusJoinReport, SchedulerError>(stage_report(
                0,
                Vec::new(),
            )))
        })
        .await;

        assert!(matches!(
            refused,
            Err(JoinError::Scheduler(SchedulerError::Other(_)))
        ));
        assert_eq!(calls.load(Ordering::SeqCst), 0);
        assert!(ledger.is_empty());
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Idle);
        Ok(())
    }

    #[tokio::test]
    async fn matrix_step_on_another_engine_is_refused_before_any_write() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1")], 1).await?);
        let (_control, signal) = cancel_channel();
        let ctx = context(&session, 14, CancelTiming::default(), signal);
        let mut ledger = CompletionLedger::default();
        let mut mixed = batch(0, &["t1"]);
        mixed.engines = HashMap::from([("t1".to_string(), Engine::Python)]);
        let calls = Arc::new(AtomicUsize::new(0));

        let refused = collect_matrix_completions(
            &ctx,
            &mut ledger,
            mixed,
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await;

        let Err(JoinError::Scheduler(SchedulerError::Other(message))) = &refused else {
            return Err(format!("expected an E-CONTRACT refusal, got {refused:?}").into());
        };
        assert!(message.contains("E-CONTRACT"), "{message}");
        assert_eq!(calls.load(Ordering::SeqCst), 0);
        assert!(ledger.is_empty());
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Idle);
        Ok(())
    }

    #[tokio::test]
    async fn nexus_step_on_another_engine_is_refused_before_any_write() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1")], 1).await?);
        let (_control, signal) = cancel_channel();
        let ctx = context(&session, 13, CancelTiming::default(), signal);
        let mut ledger = CompletionLedger::default();
        let plan = NexusPlan {
            join_id: "j".to_string(),
            stages: vec![vec![task("t1")]],
            engines: HashMap::from([("t1".to_string(), Engine::Python)]),
        };
        let calls = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&calls);

        let refused = collect_nexus_completions(&ctx, &mut ledger, &plan, || {
            counter.fetch_add(1, Ordering::SeqCst);
            std::future::ready(Ok::<NexusJoinReport, SchedulerError>(stage_report(
                0,
                Vec::new(),
            )))
        })
        .await;

        let Err(JoinError::Scheduler(SchedulerError::Other(message))) = &refused else {
            return Err(format!("expected an E-CONTRACT refusal, got {refused:?}").into());
        };
        assert!(message.contains("E-CONTRACT"), "{message}");
        assert_eq!(calls.load(Ordering::SeqCst), 0);
        assert!(ledger.is_empty());
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Idle);
        Ok(())
    }

    #[tokio::test]
    async fn matrix_declarations_matching_the_pin_are_collected() -> TestResult {
        let session = shared(bound_state(&[("th1", "t1")], 1).await?);
        let (_control, signal) = cancel_channel();
        let ctx = context(&session, 15, CancelTiming::default(), signal);
        let mut ledger = CompletionLedger::default();
        let mut declared = batch(0, &["t1"]);
        declared.engines = HashMap::from([("t1".to_string(), Engine::Rust)]);
        let calls = Arc::new(AtomicUsize::new(0));

        let done = collect_matrix_completions(
            &ctx,
            &mut ledger,
            declared,
            DispatchConfig::default(),
            semaphores(),
            counting(Arc::clone(&calls)),
        )
        .await?;
        assert_eq!(done.not_started, Vec::<String>::new());
        assert_eq!(calls.load(Ordering::SeqCst), 1);
        assert_eq!(phase(&session, "th1")?, ThreadPhase::Succeeded);
        Ok(())
    }

    #[test]
    fn replayed_keys_split_out_before_the_not_idle_check() {
        let mut ledger = CompletionLedger::default();
        let collected_key = JoinKey {
            task_id: "t1".to_string(),
            stage: 0,
            join_seq: 7,
            attempt: 2,
        };
        assert_eq!(
            ledger.emit(
                collected_key.clone(),
                CompletionLog::from_records(Vec::new())
            ),
            Emit::Collected
        );
        let fresh_key = JoinKey {
            task_id: "t2".to_string(),
            ..collected_key.clone()
        };
        let (replayed, fresh) = partition_replayed(
            &ledger,
            vec![
                ("t1".to_string(), collected_key),
                ("t2".to_string(), fresh_key),
            ],
        );
        assert_eq!(replayed, HashSet::from(["t1".to_string()]));
        assert_eq!(fresh, vec!["t2".to_string()]);
    }

    #[test]
    fn merged_terminal_mapping_keeps_the_straggler_arm_and_flag_precedence() {
        let straggler = TaskOutcome::Failed {
            code: "E-TIMEOUT",
            message: "partial-join timeout".to_string(),
        };
        // The nexus straggler arm survived the merge: it ends FAILED with reason `timed_out`,
        // exactly like a matrix task stopped at the window.
        assert_eq!(
            terminal_for(&straggler, false, false),
            Terminal::Cancelled(TerminalReason::TimedOut)
        );
        assert_eq!(
            nexus_terminal_for(&straggler),
            terminal_for(&straggler, false, false)
        );
        // The cancel-window flags still win over the outcome code.
        assert_eq!(
            terminal_for(&straggler, true, false),
            Terminal::Cancelled(TerminalReason::TimedOut)
        );
        assert_eq!(
            terminal_for(&straggler, false, true),
            Terminal::Cancelled(TerminalReason::Cancelled)
        );
        // Every other outcome maps as before.
        assert_eq!(
            terminal_for(&TaskOutcome::Completed, false, false),
            Terminal::Succeeded
        );
        assert_eq!(
            terminal_for(
                &TaskOutcome::Failed {
                    code: "E-INTERNAL",
                    message: "boom".to_string(),
                },
                false,
                false
            ),
            Terminal::Failed
        );
        assert_eq!(
            terminal_for(
                &TaskOutcome::RateLimited { retry_after: None },
                false,
                false
            ),
            Terminal::Failed
        );
    }

    #[test]
    fn every_terminal_this_module_writes_is_legal_from_running() {
        for to in [
            ThreadPhase::Succeeded,
            ThreadPhase::Failed,
            ThreadPhase::CancelledTimedOut,
        ] {
            assert!(gsd_pool::is_legal_transition(ThreadPhase::Running, to));
        }
    }
}
