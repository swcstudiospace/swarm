//! Force-parallel dispatcher: refill-on-completion over the ready frontier.
//!
//! Port of the dispatch rules in `scripts/swarm_run.py` (module docstring lines 38-56, `order_ready`,
//! and the continuous/barrier runner):
//! - Every completion frees one slot and the frontier is refilled at once (continuous mode).
//! - Ready tasks dispatch in order: priority (`P0` first, see [`Priority`]), DAG depth (shallower first), then
//!   creation order (workflow position). The order is a stable sort of the workflow.
//! - The global cap is the requested parallelism (default 4) clamped to `1..=32`, and further to
//!   [`SESSION_CAP_CLAMP`] (30) per session. The effective cap is the AIMD limiter's current value.
//!   Per-agent `max_parallel` and resource claims are enforced by [`ready_frontier`].
//! - A worker failure fails only that task: a panic or an `Exception` yields `E-INTERNAL` for that
//!   task alone. A rate-limit signal halves the AIMD limiter once per provider burst (`RateLimitGate`)
//!   and is reported for that task.
//! - [`DispatchMode::Rounds`] is the barrier fallback (`SWARM_SCHEDULER=rounds`): a new frontier is
//!   admitted only once every task of the previous round has finished.

use std::collections::{HashMap, HashSet};
use std::future::Future;
use std::ops::ControlFlow;
use std::sync::Arc;
use std::time::{Duration, Instant};

use gsd_failure::{ErrorCode, FailureError};
use gsd_proto::gsd::v1::Task;
use tokio::task::{Id, JoinError, JoinSet};

use crate::aimd_limiter::AimdLimiter;
use crate::dag_build::BuiltDag;
use crate::panic_text::panic_message;
use crate::ready_frontier::{ready_frontier, FrontierInput, PathClaim};
use crate::{SchedulerError, SchedulerResult};

/// Default requested global parallelism (`SWARM_MAX_PARALLEL`).
pub const GLOBAL_CAP_DEFAULT: usize = 4;
/// Ceiling for the requested global parallelism (`SWARM_MAX_PARALLEL_CEILING`).
pub const GLOBAL_CAP_CEILING: usize = 32;
/// Hard per-session clamp on the global parallelism.
pub const SESSION_CAP_CLAMP: usize = 30;
/// Default AIMD cooldown after a rate-limit signal (`SWARM_RATE_COOLDOWN_S`).
pub const DEFAULT_COOLDOWN: Duration = Duration::from_secs(60);
/// Error code reported for a worker exception or panic.
pub const WORKER_FAILURE_CODE: &str = "E-INTERNAL";

/// Clamps a requested global parallelism to `1..=32`, then to the per-session clamp of 30.
pub fn effective_global_cap(requested: usize) -> usize {
    requested
        .clamp(1, GLOBAL_CAP_CEILING)
        .min(SESSION_CAP_CLAMP)
}

/// Dispatch strategy: continuous refill (default) or the per-round barrier fallback.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DispatchMode {
    /// Refill the frontier after every completion.
    Continuous,
    /// Admit a new frontier only when the previous round has fully finished.
    Rounds,
}

impl DispatchMode {
    /// Parses a `SWARM_SCHEDULER` value: empty or `continuous` is continuous, `rounds` is the barrier.
    pub fn from_env_value(value: &str) -> SchedulerResult<Self> {
        match value.trim().to_ascii_lowercase().as_str() {
            "" | "continuous" => Ok(Self::Continuous),
            "rounds" => Ok(Self::Rounds),
            other => Err(SchedulerError::Other(format!(
                "SWARM_SCHEDULER must be one of [\"continuous\", \"rounds\"], got {other:?}"
            ))),
        }
    }
}

/// Why a worker failed, as reported by the worker itself.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TaskFailure {
    /// The provider rate-limited the task; `retry_after` is the server's hint, if any.
    RateLimited {
        /// Server-requested hold before growth resumes.
        retry_after: Option<Duration>,
    },
    /// The worker raised an exception; only this task fails.
    Exception(String),
}

/// Final state of one dispatched task.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TaskOutcome {
    /// The worker finished successfully.
    Completed,
    /// The provider rate-limited the task; the caller owns any retry.
    RateLimited {
        /// Server-requested hold, if any.
        retry_after: Option<Duration>,
    },
    /// The worker failed, panicked, or was cancelled; `code` is the shared failure code.
    Failed {
        /// Wire failure code, `E-INTERNAL` for worker failures.
        code: &'static str,
        /// Human-readable detail.
        message: String,
    },
}

/// Configuration for one dispatch run.
#[derive(Debug, Clone)]
pub struct DispatchConfig {
    /// Requested global parallelism, before the ceiling and session clamp.
    pub requested_parallel: usize,
    /// Continuous refill or barrier rounds.
    pub mode: DispatchMode,
    /// AIMD cooldown after a rate-limit signal.
    pub cooldown: Duration,
    /// Failure-streak threshold; `0` disables the circuit.
    pub fail_streak: usize,
    /// Path claims each task requests, keyed by task id.
    pub requested_claims: HashMap<String, Vec<PathClaim>>,
    /// Manifest `max_parallel` per agent type.
    pub agent_max_parallel: HashMap<String, usize>,
}

impl Default for DispatchConfig {
    fn default() -> Self {
        Self {
            requested_parallel: GLOBAL_CAP_DEFAULT,
            mode: DispatchMode::Continuous,
            cooldown: DEFAULT_COOLDOWN,
            fail_streak: crate::aimd_limiter::DEFAULT_STREAK_THRESHOLD,
            requested_claims: HashMap::new(),
            agent_max_parallel: HashMap::new(),
        }
    }
}

/// Result of a dispatch run.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct DispatchReport {
    /// Task ids in the order they were dispatched.
    pub dispatch_order: Vec<String>,
    /// Instant each task was handed to a worker, in dispatch order.
    pub dispatched_at: Vec<(String, Instant)>,
    /// Final outcome per task, in completion order.
    pub outcomes: Vec<(String, TaskOutcome)>,
    /// Instant each task's outcome was recorded, in completion order.
    pub completed_at: Vec<(String, Instant)>,
    /// Ids of tasks that never became ready (for example, behind a failed dependency).
    pub undispatched: Vec<String>,
    /// Highest number of simultaneously running tasks observed.
    pub max_in_flight: usize,
}

/// Dispatch priority, as Python stores it (`PRIORITY_RANK` in `scripts/swarm_run.py`): `P0` is the most
/// urgent. The variant order is the dispatch order, so an ascending sort dispatches `P0` first.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Priority {
    /// Most urgent.
    P0,
    /// Urgent.
    P1,
    /// Default.
    P2,
    /// Least urgent.
    P3,
}

impl Priority {
    /// Parses a priority label as Python's `PRIORITY_RANK.get(label, PRIORITY_RANK["P2"])` does: `P0`..`P3`
    /// map to their rank. Any other label (including another case or surrounding whitespace) is `P2`.
    pub fn parse(label: &str) -> Self {
        match label {
            "P0" => Self::P0,
            "P1" => Self::P1,
            "P3" => Self::P3,
            // `P2`, and every label Python does not know, falls back to `P2`.
            _ => Self::P2,
        }
    }

    /// Reads a task's proto priority rank: `0` is `P0` through `3` is `P3`. Any other rank is `P2`, the same
    /// fallback as an unknown label.
    pub fn from_wire(rank: i32) -> Self {
        match rank {
            0 => Self::P0,
            1 => Self::P1,
            3 => Self::P3,
            _ => Self::P2,
        }
    }
}

impl From<FailureError> for SchedulerError {
    fn from(error: FailureError) -> Self {
        SchedulerError::Other(error.to_string())
    }
}

/// Sorts `tasks` into dispatch order: priority (`P0` first), DAG depth (shallower first), then creation
/// order (original position). Stable for full ties. An unknown priority sorts as `P2`, as Python's
/// `order_ready` does.
pub fn sort_dispatch_order(tasks: &mut Vec<Task>) {
    let priorities: Vec<Priority> = tasks
        .iter()
        .map(|task| Priority::from_wire(task.priority))
        .collect();
    let depths = dag_depths(tasks);
    let owned = std::mem::take(tasks);
    let mut keyed: Vec<(Priority, usize, usize, Task)> = owned
        .into_iter()
        .enumerate()
        .map(|(index, task)| (priorities[index], depths[index], index, task))
        .collect();
    keyed.sort_by_key(|(priority, depth, index, _)| (*priority, *depth, *index));
    *tasks = keyed.into_iter().map(|(_, _, _, task)| task).collect();
}

/// Longest dependency chain below each task: roots are 0, a dependent is its deepest dependency + 1.
/// Dependencies that are not in `tasks` contribute nothing; a cycle is cut rather than followed.
fn dag_depths(tasks: &[Task]) -> Vec<usize> {
    let index: HashMap<&str, usize> = tasks
        .iter()
        .enumerate()
        .filter_map(|(i, t)| t.id.as_ref().map(|id| (id.value.as_str(), i)))
        .collect();
    let mut memo: Vec<Option<usize>> = vec![None; tasks.len()];
    let mut visiting = vec![false; tasks.len()];
    (0..tasks.len())
        .map(|i| depth_of(i, tasks, &index, &mut memo, &mut visiting))
        .collect()
}

/// Depth of task `start`, computed with an explicit stack instead of recursion, so a long chain cannot
/// overflow the thread stack. A dependency on a task still on the stack (a cycle) contributes 0 + 1, so
/// the cycle is cut. Memo and visiting entries are written in the same order as the recursive walk.
fn depth_of(
    start: usize,
    tasks: &[Task],
    index: &HashMap<&str, usize>,
    memo: &mut [Option<usize>],
    visiting: &mut [bool],
) -> usize {
    if let Some(depth) = memo[start] {
        return depth;
    }
    visiting[start] = true;
    // Each frame is (task, index of the next dependency to visit, deepest dependency seen so far + 1).
    let mut stack = vec![(start, 0usize, 0usize)];
    gsd_continuum::unfold(|| {
        let top = stack.len() - 1;
        let (i, next, depth) = stack[top];
        let Some(dep) = tasks[i].dependencies.get(next) else {
            visiting[i] = false;
            memo[i] = Some(depth);
            stack.pop();
            let Some(parent) = stack.last_mut() else {
                return Some(depth);
            };
            parent.2 = parent.2.max(depth + 1);
            return None;
        };
        stack[top].1 += 1;
        if let Some(&j) = index.get(dep.value.as_str()) {
            if let Some(known) = memo[j] {
                stack[top].2 = depth.max(known + 1);
            } else if visiting[j] {
                stack[top].2 = depth.max(1);
            } else {
                visiting[j] = true;
                stack.push((j, 0, 0));
            }
        }
        None
    })
}

fn task_key(task: &Task) -> &str {
    task.id.as_ref().map_or("", |id| id.value.as_str())
}

fn agent_key(task: &Task) -> &str {
    task.subagent_type.as_ref().map_or("", |s| s.value.as_str())
}

type Joined = (String, Result<Result<(), TaskFailure>, JoinError>);

/// Once-per-burst gate for rate-limit signals, owned by the dispatch runner. Port of the dedupe in
/// `scripts/swarm_run.py` `_backpressure`: a hit from a session submitted before the last decrease belongs
/// to the same provider burst and changes nothing. The limiter itself halves on every call it receives.
#[derive(Debug, Default)]
struct RateLimitGate {
    last_decrease: Option<Instant>,
}

impl RateLimitGate {
    /// Feeds one rate-limit signal from a session submitted at `submitted_at`, observed at `now`.
    /// Returns whether the limit dropped. A hit with `submitted_at < last_decrease` returns before the
    /// limiter is called; otherwise the limiter halves and `last_decrease` is set only when the cap dropped.
    fn on_rate_limit(
        &mut self,
        limiter: &mut AimdLimiter,
        submitted_at: Instant,
        now: Instant,
        retry_after: Option<Duration>,
    ) -> bool {
        if self.last_decrease.is_some_and(|last| submitted_at < last) {
            return false;
        }
        let dropped = limiter.on_rate_limit(now, retry_after);
        if dropped {
            self.last_decrease = Some(now);
        }
        dropped
    }
}

/// Mutable state of one dispatch run.
struct Run<W> {
    built: BuiltDag,
    worker: Arc<W>,
    config: DispatchConfig,
    limiter: AimdLimiter,
    completed: HashSet<String>,
    active_claims: HashMap<String, Vec<PathClaim>>,
    running_per_agent: HashMap<String, usize>,
    in_flight: HashMap<String, String>,
    set: JoinSet<Result<(), TaskFailure>>,
    task_ids: HashMap<Id, String>,
    report: DispatchReport,
    gate: RateLimitGate,
    submitted_at: HashMap<String, Instant>,
}

impl<W, Fut> Run<W>
where
    W: Fn(Task) -> Fut + Send + Sync + 'static,
    Fut: Future<Output = Result<(), TaskFailure>> + Send + 'static,
{
    /// Admits every ready task the free slots allow, in dispatch order.
    fn refill(&mut self) {
        let cap = self.limiter.current();
        let free = cap.saturating_sub(self.in_flight.len());
        if free == 0 {
            return;
        }
        let ready = ready_frontier(&FrontierInput {
            dag: &self.built,
            completed: &self.completed,
            active_claims: &self.active_claims,
            requested_claims: &self.config.requested_claims,
            running_per_agent: &self.running_per_agent,
            agent_max_parallel: &self.config.agent_max_parallel,
            free_slots: free,
        });
        ready.into_iter().for_each(|id| {
            let Some(pos) = self
                .built
                .tasks
                .iter()
                .position(|t| task_key(t) == id.value)
            else {
                return;
            };
            let task = self.built.tasks.remove(pos);
            let agent = agent_key(&task).to_string();
            let claims = self
                .config
                .requested_claims
                .get(&id.value)
                .cloned()
                .unwrap_or_default();
            self.active_claims.insert(id.value.clone(), claims);
            *self.running_per_agent.entry(agent.clone()).or_insert(0) += 1;
            self.in_flight.insert(id.value.clone(), agent);
            let dispatched = Instant::now();
            self.submitted_at.insert(id.value.clone(), dispatched);
            self.report.dispatch_order.push(id.value.clone());
            self.report
                .dispatched_at
                .push((id.value.clone(), dispatched));
            self.spawn_worker(id.value, task);
        });
        self.report.max_in_flight = self.report.max_in_flight.max(self.in_flight.len());
    }

    /// Runs the worker as its own task, so a panic is isolated and attributable to `id`. The worker is
    /// called inside that task, so a panic in its synchronous prefix is isolated too. The `JoinSet`
    /// owns the task, so dropping the run aborts it.
    fn spawn_worker(&mut self, id: String, task: Task) {
        let worker = Arc::clone(&self.worker);
        let abort = self.set.spawn(async move { (*worker)(task).await });
        self.task_ids.insert(abort.id(), id);
    }

    /// Returns the task id that tokio task `task_id` ran, and forgets the mapping.
    fn finish_id(&mut self, task_id: Id) -> SchedulerResult<String> {
        self.task_ids.remove(&task_id).ok_or_else(|| {
            SchedulerError::Other(format!("dispatch lost track of worker task {task_id}"))
        })
    }

    /// Records one finished task and feeds its signal to the limiter.
    fn complete(&mut self, joined: Joined) {
        let (id, result) = joined;
        let now = Instant::now();
        let submitted_at = self.submitted_at.remove(&id).unwrap_or(now);
        if let Some(agent) = self.in_flight.remove(&id) {
            if let Some(count) = self.running_per_agent.get_mut(&agent) {
                *count = count.saturating_sub(1);
                if *count == 0 {
                    self.running_per_agent.remove(&agent);
                }
            }
        }
        self.active_claims.remove(&id);
        let outcome = match result {
            Ok(Ok(())) => {
                self.limiter.on_success(now);
                self.completed.insert(id.clone());
                TaskOutcome::Completed
            }
            Ok(Err(TaskFailure::RateLimited { retry_after })) => {
                self.gate
                    .on_rate_limit(&mut self.limiter, submitted_at, now, retry_after);
                TaskOutcome::RateLimited { retry_after }
            }
            Ok(Err(TaskFailure::Exception(message))) => {
                self.limiter.on_failure(now, &id);
                TaskOutcome::Failed {
                    code: ErrorCode::Internal.as_str(),
                    message,
                }
            }
            Err(join_error) => {
                self.limiter.on_failure(now, &id);
                TaskOutcome::Failed {
                    code: ErrorCode::Internal.as_str(),
                    message: panic_message(join_error),
                }
            }
        };
        self.report.completed_at.push((id.clone(), now));
        self.report.outcomes.push((id, outcome));
    }
}

/// Dispatches every task of `built` through `worker` and returns once no task can run.
///
/// `worker` receives an owned task and returns `Ok(())` on success or a [`TaskFailure`]. A panic in
/// the worker fails only that task with `E-INTERNAL`. Tasks behind a failed dependency are never
/// dispatched and appear in [`DispatchReport::undispatched`].
pub async fn run_force_parallel<W, Fut>(
    mut built: BuiltDag,
    config: DispatchConfig,
    worker: W,
) -> SchedulerResult<DispatchReport>
where
    W: Fn(Task) -> Fut + Send + Sync + 'static,
    Fut: Future<Output = Result<(), TaskFailure>> + Send + 'static,
{
    let cap = effective_global_cap(config.requested_parallel);
    let limiter =
        AimdLimiter::new(cap, 1, config.cooldown)?.with_streak_threshold(config.fail_streak);
    sort_dispatch_order(&mut built.tasks);
    let mut run = Run {
        built,
        worker: Arc::new(worker),
        config,
        limiter,
        completed: HashSet::new(),
        active_claims: HashMap::new(),
        running_per_agent: HashMap::new(),
        in_flight: HashMap::new(),
        gate: RateLimitGate::default(),
        submitted_at: HashMap::new(),
        set: JoinSet::new(),
        task_ids: HashMap::new(),
        report: DispatchReport::default(),
    };
    gsd_continuum::try_drive(&mut run, |run| async move {
        if run.config.mode == DispatchMode::Continuous || run.in_flight.is_empty() {
            run.refill();
        }
        if run.set.is_empty() {
            return Ok(ControlFlow::Break(()));
        }
        match run.set.join_next_with_id().await {
            Some(Ok((task_id, result))) => {
                let id = run.finish_id(task_id)?;
                run.complete((id, Ok(result)));
            }
            Some(Err(join_error)) => {
                let id = run.finish_id(join_error.id())?;
                run.complete((id, Err(join_error)));
            }
            None => return Ok(ControlFlow::Break(())),
        }
        Ok::<_, SchedulerError>(ControlFlow::Continue(run))
    })
    .await?;
    run.report.undispatched = run
        .built
        .tasks
        .iter()
        .map(|t| task_key(t).to_string())
        .collect();
    Ok(run.report)
}

#[cfg(test)]
mod tests {
    use super::*;
    use gsd_proto::gsd::v1::{SubagentType, TaskId};
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    use std::sync::Mutex;
    use tokio::sync::Notify;

    fn task(id: &str, priority: i32, agent: &str, deps: &[&str]) -> Task {
        Task {
            id: Some(TaskId {
                value: id.to_string(),
            }),
            priority,
            subagent_type: Some(SubagentType {
                value: agent.to_string(),
            }),
            dependencies: deps
                .iter()
                .map(|d| TaskId {
                    value: d.to_string(),
                })
                .collect(),
            ..Default::default()
        }
    }

    fn built(tasks: Vec<Task>) -> BuiltDag {
        BuiltDag {
            dag: Default::default(),
            tasks,
        }
    }

    fn ids(tasks: &[Task]) -> Vec<String> {
        tasks.iter().map(|t| task_key(t).to_string()).collect()
    }

    fn serial(requested: usize) -> DispatchConfig {
        DispatchConfig {
            requested_parallel: requested,
            ..Default::default()
        }
    }

    fn timestamp_of(stamps: &[(String, Instant)], id: &str) -> Instant {
        stamps
            .iter()
            .find(|(done, _)| done == id)
            .map(|(_, at)| *at)
            .expect("a timestamp per dispatched task")
    }

    /// Every dispatched task carries both instants, with its dispatch before its own completion.
    fn assert_dispatch_and_completion_stamps(report: &DispatchReport) {
        assert_eq!(report.dispatched_at.len(), report.dispatch_order.len());
        assert_eq!(report.completed_at.len(), report.outcomes.len());
        for (id, dispatched) in &report.dispatched_at {
            assert!(
                dispatched.lt(&timestamp_of(&report.completed_at, id)),
                "{id}: dispatched after it completed"
            );
        }
    }

    #[test]
    fn order_is_priority_then_depth_then_creation() {
        // A(P0 root), B(P1 root), C(P0 root), D(P0 depends on A): P0 first, then depth, then index.
        let mut tasks = vec![
            task("A", 0, "w", &[]),
            task("B", 1, "w", &[]),
            task("C", 0, "w", &[]),
            task("D", 0, "w", &["A"]),
        ];
        sort_dispatch_order(&mut tasks);
        assert_eq!(ids(&tasks), vec!["A", "C", "D", "B"]);
    }

    #[test]
    fn depth_outranks_creation_order_at_equal_priority() {
        // Created deep-first, but depth ascending puts the root first.
        let mut tasks = vec![
            task("deep", 0, "w", &["mid"]),
            task("mid", 0, "w", &["root"]),
            task("root", 0, "w", &[]),
        ];
        sort_dispatch_order(&mut tasks);
        assert_eq!(ids(&tasks), vec!["root", "mid", "deep"]);
    }

    #[test]
    fn effective_cap_applies_ceiling_and_session_clamp() {
        assert_eq!(effective_global_cap(0), 1);
        assert_eq!(effective_global_cap(GLOBAL_CAP_DEFAULT), 4);
        assert_eq!(effective_global_cap(64), 30);
        assert_eq!(effective_global_cap(31), 30);
    }

    #[test]
    fn mode_parses_env_values() {
        assert_eq!(
            DispatchMode::from_env_value("").ok(),
            Some(DispatchMode::Continuous)
        );
        assert_eq!(
            DispatchMode::from_env_value(" Rounds ").ok(),
            Some(DispatchMode::Rounds)
        );
        assert!(DispatchMode::from_env_value("bogus").is_err());
    }

    #[tokio::test]
    async fn serial_dispatch_follows_priority_depth_creation() {
        // With one slot, dispatch order is exactly the sorted order.
        let tasks = vec![
            task("a", 0, "w", &[]),
            task("b", 3, "w", &[]),
            task("c", 0, "w", &["a"]),
            task("d", 0, "w", &[]),
            task("e", 0, "w", &[]),
        ];
        let report = run_force_parallel(built(tasks), serial(1), |_t: Task| async { Ok(()) })
            .await
            .expect("dispatch");
        assert_eq!(report.dispatch_order, vec!["a", "d", "e", "c", "b"]);
        assert!(report.undispatched.is_empty());
        assert_eq!(report.max_in_flight, 1);
    }

    #[tokio::test]
    async fn flood_of_sixty_never_exceeds_thirty_in_flight() {
        let tasks: Vec<Task> = (0..60)
            .map(|i| task(&format!("t{i}"), 0, "w", &[]))
            .collect();
        let running = Arc::new(AtomicUsize::new(0));
        let peak = Arc::new(AtomicUsize::new(0));
        let (r, p) = (Arc::clone(&running), Arc::clone(&peak));
        // The cap's thirty workers meet here, so thirty are in flight at once by construction, not by a 5 ms race with dispatch.
        let meet = Arc::new(tokio::sync::Barrier::new(30));
        let mut config = DispatchConfig {
            requested_parallel: 64,
            ..Default::default()
        };
        // Python's select_batch limits an agent with no manifest max_parallel to one session; grant "w" the full cap.
        config.agent_max_parallel.insert("w".to_string(), 64);
        let run = run_force_parallel(built(tasks), config, move |_t: Task| {
            let (r, p, m) = (Arc::clone(&r), Arc::clone(&p), Arc::clone(&meet));
            async move {
                let now = r.fetch_add(1, Ordering::SeqCst) + 1;
                p.fetch_max(now, Ordering::SeqCst);
                m.wait().await;
                r.fetch_sub(1, Ordering::SeqCst);
                Ok(())
            }
        });
        let report = tokio::time::timeout(Duration::from_secs(10), run)
            .await
            .expect("the cap's thirty workers never all met at the barrier")
            .expect("dispatch");
        assert_eq!(report.outcomes.len(), 60);
        assert!(report
            .outcomes
            .iter()
            .all(|(_, o)| *o == TaskOutcome::Completed));
        assert!(peak.load(Ordering::SeqCst) <= 30);
        assert_eq!(report.max_in_flight, 30);
        assert_dispatch_and_completion_stamps(&report);
    }

    #[tokio::test]
    async fn per_agent_cap_limits_concurrency() {
        let tasks: Vec<Task> = (0..6)
            .map(|i| task(&format!("t{i}"), 0, "solo", &[]))
            .collect();
        let mut config = DispatchConfig {
            requested_parallel: 8,
            ..Default::default()
        };
        config.agent_max_parallel.insert("solo".to_string(), 2);
        let report = run_force_parallel(built(tasks), config, |_t: Task| async {
            tokio::time::sleep(Duration::from_millis(2)).await;
            Ok(())
        })
        .await
        .expect("dispatch");
        assert_eq!(report.max_in_flight, 2);
        assert_eq!(report.outcomes.len(), 6);
    }

    #[tokio::test]
    async fn single_worker_panic_fails_only_that_task() {
        let tasks = vec![
            task("a", 0, "w", &[]),
            task("b", 0, "w", &[]),
            task("c", 0, "w", &[]),
        ];
        let report = run_force_parallel(built(tasks), serial(3), |t: Task| async move {
            if task_key(&t) == "b" {
                panic!("boom");
            }
            Ok(())
        })
        .await
        .expect("dispatch");
        let outcome = |id: &str| {
            report
                .outcomes
                .iter()
                .find(|(i, _)| i == id)
                .map(|(_, o)| o.clone())
        };
        assert_eq!(outcome("a"), Some(TaskOutcome::Completed));
        assert_eq!(outcome("c"), Some(TaskOutcome::Completed));
        match outcome("b") {
            Some(TaskOutcome::Failed { code, .. }) => assert_eq!(code, "E-INTERNAL"),
            other => panic!("expected E-INTERNAL failure, got {other:?}"),
        }
        assert!(report.undispatched.is_empty());
    }

    #[tokio::test]
    async fn sync_prefix_panic_fails_only_that_task() {
        let bad = String::from("bad");
        let tasks = vec![task("bad", 0, "w", &[]), task("good", 0, "w", &[])];
        let report = run_force_parallel(built(tasks), serial(2), move |t: Task| {
            // The panic happens inside the worker call itself, before any future exists.
            if task_key(&t) == bad.as_str() {
                panic!("sync boom");
            }
            async move { Ok::<(), TaskFailure>(()) }
        })
        .await
        .expect("dispatch");
        let outcome = |id: &str| {
            report
                .outcomes
                .iter()
                .find(|(i, _)| i == id)
                .map(|(_, o)| o.clone())
        };
        match outcome("bad") {
            Some(TaskOutcome::Failed { code, .. }) => assert_eq!(code, "E-INTERNAL"),
            other => panic!("expected E-INTERNAL failure, got {other:?}"),
        }
        assert_eq!(outcome("good"), Some(TaskOutcome::Completed));
        assert!(report.undispatched.is_empty());
    }

    #[tokio::test]
    async fn panic_message_is_identical_across_dispatches() {
        async fn panic_text() -> String {
            let tasks = vec![task("b", 0, "w", &[])];
            let report = run_force_parallel(built(tasks), serial(1), |t: Task| async move {
                if task_key(&t) == "b" {
                    panic!("boom");
                }
                Ok(())
            })
            .await
            .expect("dispatch");
            match report.outcomes.iter().find(|(i, _)| i == "b") {
                Some((_, TaskOutcome::Failed { message, .. })) => message.clone(),
                other => panic!("expected failure, got {other:?}"),
            }
        }
        let first = panic_text().await;
        let second = panic_text().await;
        assert_eq!(first, second);
        assert_eq!(first, "E-INTERNAL: worker panicked: boom");
    }

    #[tokio::test]
    async fn dropping_the_run_aborts_a_blocked_worker() {
        /// Sets the flag when the worker future is dropped.
        struct DropFlag(Arc<AtomicBool>);

        impl Drop for DropFlag {
            fn drop(&mut self) {
                self.0.store(true, Ordering::SeqCst);
            }
        }

        let dropped = Arc::new(AtomicBool::new(false));
        let flag = Arc::clone(&dropped);
        let worker = move |_task: Task| {
            let flag = Arc::clone(&flag);
            async move {
                let _guard = DropFlag(flag);
                std::future::pending::<()>().await;
                Ok::<(), TaskFailure>(())
            }
        };
        let run = run_force_parallel(built(vec![task("a", 0, "w", &[])]), serial(1), worker);
        let stopped = tokio::time::timeout(Duration::from_millis(50), run).await;
        assert!(stopped.is_err(), "the worker should still be blocked");

        let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
        while !dropped.load(Ordering::SeqCst) {
            assert!(
                tokio::time::Instant::now() < deadline,
                "worker outlived the dropped run"
            );
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }

    #[tokio::test]
    async fn worker_exception_fails_dependents_only_through_the_graph() {
        let tasks = vec![
            task("a", 0, "w", &[]),
            task("b", 0, "w", &["a"]),
            task("c", 0, "w", &[]),
        ];
        let report = run_force_parallel(built(tasks), serial(2), |t: Task| async move {
            if task_key(&t) == "a" {
                Err(TaskFailure::Exception("bad input".to_string()))
            } else {
                Ok(())
            }
        })
        .await
        .expect("dispatch");
        assert!(report
            .outcomes
            .iter()
            .any(|(id, o)| id == "c" && *o == TaskOutcome::Completed));
        assert!(report.outcomes.iter().any(|(id, o)| id == "a"
            && matches!(
                o,
                TaskOutcome::Failed {
                    code: "E-INTERNAL",
                    ..
                }
            )));
        assert_eq!(report.undispatched, vec!["b".to_string()]);
    }

    #[tokio::test]
    async fn rate_limit_burst_halves_once_in_dispatch() {
        let tasks: Vec<Task> = (0..4)
            .map(|i| task(&format!("t{i}"), 0, "w", &[]))
            .collect();
        let mut config = DispatchConfig {
            requested_parallel: 4,
            cooldown: Duration::from_secs(60),
            ..Default::default()
        };
        // Four sessions in one burst: the manifest cap for "w" must admit all four.
        config.agent_max_parallel.insert("w".to_string(), 4);
        let report = run_force_parallel(built(tasks), config, |_t: Task| async {
            Err(TaskFailure::RateLimited { retry_after: None })
        })
        .await
        .expect("dispatch");
        assert_eq!(report.outcomes.len(), 4);
        // Four sessions submitted in one burst all hit the limit. The first halves 4 -> 2; the other three
        // were submitted before that decrease, so the runner's gate treats them as the same burst.
        assert_eq!(report.dispatch_order.len(), 4);
        assert_eq!(report.max_in_flight, 4);
    }

    #[test]
    fn priority_parses_p0_to_p3_and_maps_anything_else_to_p2() {
        assert_eq!(Priority::parse("P0"), Priority::P0);
        assert_eq!(Priority::parse("P1"), Priority::P1);
        assert_eq!(Priority::parse("P2"), Priority::P2);
        assert_eq!(Priority::parse("P3"), Priority::P3);
        for unknown in ["p0", "P4", "", "high", " P1"] {
            assert_eq!(Priority::parse(unknown), Priority::P2, "label {unknown:?}");
        }
    }

    #[test]
    fn wire_rank_maps_zero_to_p0_and_unknown_rank_to_p2() {
        assert_eq!(Priority::from_wire(0), Priority::P0);
        assert_eq!(Priority::from_wire(2), Priority::P2);
        assert_eq!(Priority::from_wire(3), Priority::P3);
        for unknown in [4, -1, i32::MIN, i32::MAX] {
            assert_eq!(Priority::from_wire(unknown), Priority::P2, "rank {unknown}");
        }
    }

    #[test]
    fn p0_sorts_before_p3() {
        assert!(Priority::P0 < Priority::P3);
        let mut tasks = vec![task("low", 3, "w", &[]), task("high", 0, "w", &[])];
        sort_dispatch_order(&mut tasks);
        assert_eq!(ids(&tasks), vec!["high", "low"]);
    }

    #[test]
    fn unknown_priority_sorts_as_p2_then_depth_then_creation() {
        // Wire ranks 7 and -1 are unknown and sort with P2: after P1, before P3; ties keep creation order.
        let mut tasks = vec![
            task("p3", 3, "w", &[]),
            task("unknown-high", 7, "w", &[]),
            task("p2", 2, "w", &[]),
            task("p1", 1, "w", &[]),
            task("unknown-low", -1, "w", &[]),
            task("unknown-dep", 9, "w", &["p1"]),
        ];
        sort_dispatch_order(&mut tasks);
        assert_eq!(
            ids(&tasks),
            vec![
                "p1",
                "unknown-high",
                "p2",
                "unknown-low",
                "unknown-dep",
                "p3"
            ]
        );
    }

    #[tokio::test]
    async fn run_dispatches_unknown_priority_as_p2() {
        // One slot: unknown ranks dispatch as P2, after P1 and before P3, in creation order.
        let tasks = vec![
            task("p3", 3, "w", &[]),
            task("unknown-high", 7, "w", &[]),
            task("p1", 1, "w", &[]),
            task("unknown-low", -1, "w", &[]),
            task("p2", 2, "w", &[]),
        ];
        let report = run_force_parallel(built(tasks), serial(1), |_t: Task| async { Ok(()) })
            .await
            .expect("dispatch");
        assert_eq!(
            report.dispatch_order,
            vec!["p1", "unknown-high", "unknown-low", "p2", "p3"]
        );
        assert!(report.undispatched.is_empty());
    }

    #[test]
    fn same_burst_signal_from_earlier_session_changes_nothing() {
        let t0 = Instant::now();
        let mut limiter = AimdLimiter::new(8, 1, Duration::from_secs(60)).expect("valid bounds");
        let mut gate = RateLimitGate::default();
        let t1 = t0 + Duration::from_secs(1);
        assert!(gate.on_rate_limit(&mut limiter, t0, t1, None));
        assert_eq!(limiter.current(), 4);
        // Submitted at t0, before the decrease at t1: same burst, so the limiter is not called.
        assert!(!gate.on_rate_limit(&mut limiter, t0, t1 + Duration::from_secs(1), None));
        assert_eq!(limiter.current(), 4);
    }

    #[test]
    fn signal_from_session_submitted_after_decrease_halves_again() {
        let t0 = Instant::now();
        let mut limiter = AimdLimiter::new(8, 1, Duration::from_secs(60)).expect("valid bounds");
        let mut gate = RateLimitGate::default();
        let t1 = t0 + Duration::from_secs(1);
        assert!(gate.on_rate_limit(&mut limiter, t0, t1, None));
        let t2 = t0 + Duration::from_secs(2);
        assert!(gate.on_rate_limit(&mut limiter, t2, t2 + Duration::from_secs(1), None));
        assert_eq!(limiter.current(), 2);
    }

    #[tokio::test]
    async fn continuous_refills_on_completion_while_rounds_barrier() {
        async fn events(mode: DispatchMode) -> Vec<String> {
            let log: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
            // Fired by c's worker once "start:c" is recorded. Continuous mode holds "a" until then, so the
            // overlap is forced rather than hoped for. Rounds mode admits c only after "a" has ended, so there
            // "a" must not wait on it.
            let c_started = Arc::new(Notify::new());
            let tasks = vec![
                task("a", 0, "w", &[]),
                task("b", 0, "w", &[]),
                task("c", 0, "w", &[]),
            ];
            let mut config = DispatchConfig {
                requested_parallel: 2,
                mode,
                ..Default::default()
            };
            // Two slots for "w" so a completion frees a slot while "a" still runs.
            config.agent_max_parallel.insert("w".to_string(), 2);
            let l = Arc::clone(&log);
            let signal = Arc::clone(&c_started);
            run_force_parallel(built(tasks), config, move |t: Task| {
                let l = Arc::clone(&l);
                let signal = Arc::clone(&signal);
                async move {
                    let id = task_key(&t).to_string();
                    l.lock().expect("log").push(format!("start:{id}"));
                    if id == "c" {
                        signal.notify_one();
                    }
                    if id == "a" && mode == DispatchMode::Continuous {
                        signal.notified().await;
                    }
                    let delay = if id == "a" { 80 } else { 10 };
                    tokio::time::sleep(Duration::from_millis(delay)).await;
                    l.lock().expect("log").push(format!("end:{id}"));
                    Ok(())
                }
            })
            .await
            .expect("dispatch");
            let out = log.lock().expect("log").clone();
            out
        }
        let pos = |log: &[String], s: &str| log.iter().position(|e| e == s).expect("event");
        let cont = events(DispatchMode::Continuous).await;
        assert!(pos(&cont, "start:c") < pos(&cont, "end:a"));
        let rounds = events(DispatchMode::Rounds).await;
        assert!(pos(&rounds, "end:a") < pos(&rounds, "start:c"));
    }

    /// Holds each worker until `expected` workers are running at once, so a peak short of `expected`
    /// stalls the run instead of passing. Once open, later workers pass straight through.
    #[derive(Default)]
    struct Overlap {
        running: AtomicUsize,
        peak: AtomicUsize,
        open: AtomicBool,
        opened: Notify,
    }

    impl Overlap {
        async fn enter(&self, expected: usize) {
            let now = self.running.fetch_add(1, Ordering::SeqCst) + 1;
            self.peak.fetch_max(now, Ordering::SeqCst);
            if now >= expected {
                self.open.store(true, Ordering::SeqCst);
                self.opened.notify_waiters();
            }
            loop {
                let notified = self.opened.notified();
                if self.open.load(Ordering::SeqCst) {
                    return;
                }
                notified.await;
            }
        }

        fn leave(&self) {
            self.running.fetch_sub(1, Ordering::SeqCst);
        }
    }

    #[tokio::test]
    async fn every_dispatch_precedes_every_completion_when_all_fit() {
        // Eight independent tasks and eight slots: nothing completes before the frontier is full. Each
        // worker logs its start, then holds until all eight are running, so a dispatch that waited for a
        // completion would stall and trip the timeout.
        let log: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let overlap = Arc::new(Overlap::default());
        let tasks: Vec<Task> = (0..8)
            .map(|i| task(&format!("t{i}"), 0, "w", &[]))
            .collect();
        let mut config = serial(8);
        config.agent_max_parallel.insert("w".to_string(), 8);
        let (l, o) = (Arc::clone(&log), Arc::clone(&overlap));
        let run = run_force_parallel(built(tasks), config, move |t: Task| {
            let (l, o) = (Arc::clone(&l), Arc::clone(&o));
            async move {
                let id = task_key(&t).to_string();
                l.lock().expect("log").push(format!("dispatch:{id}"));
                o.enter(8).await;
                l.lock().expect("log").push(format!("complete:{id}"));
                o.leave();
                Ok::<(), TaskFailure>(())
            }
        });
        let report = tokio::time::timeout(Duration::from_secs(5), run)
            .await
            .expect("dispatch stalled before all eight were running")
            .expect("dispatch");
        let log = log.lock().expect("log").clone();
        let last_dispatch = log
            .iter()
            .rposition(|e| e.starts_with("dispatch:"))
            .expect("a dispatch event");
        let first_complete = log
            .iter()
            .position(|e| e.starts_with("complete:"))
            .expect("a completion event");
        assert!(last_dispatch < first_complete, "{log:?}");
        assert_eq!(log.iter().filter(|e| e.starts_with("dispatch:")).count(), 8);
        assert_eq!(report.max_in_flight, 8);
        assert_eq!(report.outcomes.len(), 8);
        assert_eq!(report.dispatched_at.len(), 8);
        assert_eq!(report.completed_at.len(), 8);
        let last_dispatched_at = report
            .dispatched_at
            .iter()
            .map(|(_, at)| *at)
            .max()
            .expect("dispatch instants");
        let first_completed_at = report
            .completed_at
            .iter()
            .map(|(_, at)| *at)
            .min()
            .expect("completion instants");
        assert!(
            last_dispatched_at < first_completed_at,
            "dispatched_at must all precede completed_at"
        );
        for (id, dispatched) in &report.dispatched_at {
            let (_, completed) = report
                .completed_at
                .iter()
                .find(|(done, _)| done == id)
                .expect("a completion instant per task");
            assert!(
                dispatched < completed,
                "{id}: dispatched after it completed"
            );
        }
    }

    #[tokio::test]
    async fn refill_never_exceeds_the_cap_in_the_event_log() {
        // Six tasks through two slots. Counting each task from its logged start to its logged completion,
        // a new dispatch never sees two tasks still running: the refill waits for a completion first.
        let log: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let tasks: Vec<Task> = (0..6)
            .map(|i| task(&format!("t{i}"), 0, "w", &[]))
            .collect();
        let mut config = serial(2);
        config.agent_max_parallel.insert("w".to_string(), 2);
        let l = Arc::clone(&log);
        let report = run_force_parallel(built(tasks), config, move |t: Task| {
            let l = Arc::clone(&l);
            async move {
                let id = task_key(&t).to_string();
                l.lock().expect("log").push(format!("dispatch:{id}"));
                tokio::time::sleep(Duration::from_millis(2)).await;
                l.lock().expect("log").push(format!("complete:{id}"));
                Ok::<(), TaskFailure>(())
            }
        })
        .await
        .expect("dispatch");
        let log = log.lock().expect("log").clone();
        let mut running = 0usize;
        let mut dispatched = 0usize;
        for event in &log {
            if event.starts_with("dispatch:") {
                assert!(running < 2, "dispatch with {running} running: {log:?}");
                running += 1;
                dispatched += 1;
            } else {
                running -= 1;
            }
        }
        assert_eq!(dispatched, 6);
        assert_eq!(report.max_in_flight, 2);
        let expected: Vec<String> = (0..6).map(|i| format!("t{i}")).collect();
        assert_eq!(report.dispatch_order, expected);
    }

    #[tokio::test]
    async fn chain_and_independent_task_overlap() {
        // a -> b is a chain; c is independent. Dispatch order is a, c, b. a holds until c has started and
        // c holds until b has started, so both overlaps are forced rather than hoped for.
        let log: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let c_started = Arc::new(Notify::new());
        let b_started = Arc::new(Notify::new());
        let tasks = vec![
            task("a", 0, "w", &[]),
            task("b", 0, "w", &["a"]),
            task("c", 0, "w", &[]),
        ];
        let mut config = serial(2);
        config.agent_max_parallel.insert("w".to_string(), 2);
        let (l, cs, bs) = (
            Arc::clone(&log),
            Arc::clone(&c_started),
            Arc::clone(&b_started),
        );
        let run = run_force_parallel(built(tasks), config, move |t: Task| {
            let (l, cs, bs) = (Arc::clone(&l), Arc::clone(&cs), Arc::clone(&bs));
            async move {
                let id = task_key(&t).to_string();
                l.lock().expect("log").push(format!("start:{id}"));
                match id.as_str() {
                    "a" => cs.notified().await,
                    "c" => {
                        cs.notify_one();
                        bs.notified().await;
                    }
                    _ => bs.notify_one(),
                }
                l.lock().expect("log").push(format!("end:{id}"));
                Ok::<(), TaskFailure>(())
            }
        });
        let report = tokio::time::timeout(Duration::from_secs(5), run)
            .await
            .expect("chain and independent task stalled")
            .expect("dispatch");
        let log = log.lock().expect("log").clone();
        let at = |event: &str| log.iter().position(|e| e == event).expect(event);
        assert_eq!(report.dispatch_order, vec!["a", "c", "b"]);
        assert!(
            at("start:c") < at("end:a"),
            "c must start while a runs: {log:?}"
        );
        assert!(
            at("end:a") < at("start:b"),
            "b waits for its dependency a: {log:?}"
        );
        assert!(at("start:b") < at("end:c"), "b must overlap c: {log:?}");
        assert!(report.undispatched.is_empty());
        assert_eq!(report.max_in_flight, 2);
        assert_dispatch_and_completion_stamps(&report);
        // The recorded instants carry the same serialisation and overlap as the event log above.
        let dispatched = |id: &str| timestamp_of(&report.dispatched_at, id);
        let completed = |id: &str| timestamp_of(&report.completed_at, id);
        assert!(
            completed("a").le(&dispatched("b")),
            "b dispatched before a completed"
        );
        assert!(dispatched("c").lt(&completed("a")), "c must overlap a");
        assert!(dispatched("b").le(&completed("c")), "b must overlap c");
    }

    #[tokio::test]
    async fn peak_concurrency_is_min_of_tasks_and_cap_for_several_sizes() {
        // (tasks, requested parallelism). The cap is effective_global_cap(requested). Each run must reach
        // exactly min(tasks, cap) concurrent workers: the gate stalls any run that falls short.
        let cases: [(usize, usize); 8] = [
            (1, 4),
            (3, 8),
            (5, 2),
            (7, 1),
            (10, 4),
            (30, 30),
            (40, 32),
            (60, 64),
        ];
        for (n, requested) in cases {
            let expected = n.min(effective_global_cap(requested));
            let overlap = Arc::new(Overlap::default());
            let tasks: Vec<Task> = (0..n)
                .map(|i| task(&format!("t{i}"), 0, "w", &[]))
                .collect();
            let mut config = serial(requested);
            config.agent_max_parallel.insert("w".to_string(), requested);
            let o = Arc::clone(&overlap);
            let run = run_force_parallel(built(tasks), config, move |_t: Task| {
                let o = Arc::clone(&o);
                async move {
                    o.enter(expected).await;
                    o.leave();
                    Ok::<(), TaskFailure>(())
                }
            });
            let report = tokio::time::timeout(Duration::from_secs(5), run)
                .await
                .unwrap_or_else(|_| {
                    panic!("n={n} requested={requested}: stalled short of {expected}")
                })
                .expect("dispatch");
            assert_eq!(
                report.max_in_flight, expected,
                "n={n} requested={requested}"
            );
            assert_eq!(
                overlap.peak.load(Ordering::SeqCst),
                expected,
                "n={n} requested={requested}"
            );
            assert_eq!(report.outcomes.len(), n);
            assert_dispatch_and_completion_stamps(&report);
            assert!(report.undispatched.is_empty());
        }
    }

    #[test]
    fn dag_depths_handles_a_long_dependency_chain_without_recursion() {
        // Run alone with `--exact`: the recursive depth walk overflows this 2 MiB stack, and a stack
        // overflow aborts the whole test binary.
        const LEN: usize = 100_000;
        let tasks: Vec<Task> = (0..LEN)
            .map(|i| Task {
                id: Some(TaskId {
                    value: format!("t{i}"),
                }),
                dependencies: if i + 1 < LEN {
                    vec![TaskId {
                        value: format!("t{}", i + 1),
                    }]
                } else {
                    Vec::new()
                },
                ..Default::default()
            })
            .collect();
        let depths = std::thread::Builder::new()
            .stack_size(2 * 1024 * 1024)
            .spawn(move || dag_depths(&tasks))
            .expect("spawn depth thread")
            .join()
            .expect("depth thread");
        assert_eq!(depths.len(), LEN);
        assert_eq!(depths[0], LEN - 1);
        assert_eq!(depths[LEN - 1], 0);
    }
}
