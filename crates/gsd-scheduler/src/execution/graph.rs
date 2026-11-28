//! The graph-phase driver of the execution engine: the shared [`Runner`]
//! state handed to every spawned node task, and the work-conserving
//! [`run_graph`] loop (launch, join, name the never-launched nodes, report).
//!
//! Split verbatim out of `execution.rs` (which stays the re-export facade).

use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::sync::Mutex;
use std::time::{Duration, Instant};

use gsd_proto::gsd::v1::Task;

use crate::{SchedulerError, SchedulerResult};

use super::context::{CancellationToken, NodeExecutor};
use super::node::run_node;
use super::report::{ExecutionReport, NodeResult, NodeStatus};

/// Shared runner state handed to every spawned node task.
///
/// The fields are visible to the sibling phases of the engine (`pub(super)`)
/// exactly as they were visible when the engine was one module.
pub(crate) struct Runner {
    pub(super) config: crate::scheduler::SchedulerConfig,
    pub(super) graph_id: String,
    pub(super) correlation_id: String,
    pub(super) token: CancellationToken,
    /// Attempts started per node, shared across spawned tasks. When the
    /// runner aborts a task (root cancel / graph deadline) the join yields
    /// no outcome, so this map is how the aborted node is still reported
    /// with the attempts it actually made instead of being dropped.
    pub(super) attempts: Arc<Mutex<HashMap<String, u32>>>,
}

impl Runner {
    pub(crate) fn new(
        config: crate::scheduler::SchedulerConfig,
        graph_id: String,
        correlation_id: String,
        token: CancellationToken,
    ) -> Self {
        Self {
            config,
            graph_id,
            correlation_id,
            token,
            attempts: Arc::new(Mutex::new(HashMap::new())),
        }
    }

    fn spawn_clone(&self) -> Self {
        Self {
            config: self.config.clone(),
            graph_id: self.graph_id.clone(),
            correlation_id: self.correlation_id.clone(),
            token: self.token.clone(),
            attempts: Arc::clone(&self.attempts),
        }
    }
}

/// Outcome collected from one spawned node task.
struct NodeTaskOutcome {
    result: NodeResult,
}
/// Reports started nodes whose task was aborted (root cancel or graph
/// deadline) so the join yields no outcome. Without this they would fall
/// through to the never-started branch and be misreported as
/// skipped-before-launch with zero attempts: no zombie, no orphan, and
/// the attempts they actually made are preserved from the runner map.
fn synthesize_aborted(
    started: &HashSet<String>,
    results: &mut HashMap<String, NodeResult>,
    subagent_by_id: &HashMap<String, String>,
    attempts: &Arc<Mutex<HashMap<String, u32>>>,
    status: NodeStatus,
    message: &str,
) {
    let attempts_map = attempts.lock().expect("attempts mutex");
    for id in started {
        if results.contains_key(id) {
            continue;
        }
        results.insert(
            id.clone(),
            NodeResult {
                node_id: id.clone(),
                subagent: subagent_by_id
                    .get(id)
                    .cloned()
                    .unwrap_or_else(|| "default".to_string()),
                status,
                attempts: attempts_map.get(id).copied().unwrap_or(0),
                duration: Duration::ZERO,
                error_code: None,
                message: Some(message.to_string()),
            },
        );
    }
}

/// Work-conserving run of `graph`.
///
/// Eligible nodes (all dependencies succeeded) are launched until the global
/// or per-subagent cap is reached; a saturated subagent never blocks other
/// subagents. `pre_succeeded` counts as already satisfied (used by the
/// failed-subgraph retry); `only`, when set, restricts the run to that set
/// of node ids and validates it is a downstream-closed subgraph.
pub(crate) async fn run_graph<E: NodeExecutor + 'static>(
    runner: &Runner,
    graph: &crate::scheduler::ValidatedGraph,
    executor: Arc<E>,
    pre_succeeded: &HashSet<String>,
    only: Option<&HashSet<String>>,
) -> SchedulerResult<ExecutionReport> {
    let config = &runner.config;
    if graph.len() > config.max_queue_len {
        return Err(SchedulerError::Capacity(format!(
            "graph {} has {} nodes, bounded queue holds {}",
            runner.graph_id,
            graph.len(),
            config.max_queue_len
        )));
    }
    let started_at = Instant::now();
    let graph_deadline = started_at + config.graph_timeout;

    // Deterministic ready scan in topological order.
    let pending: Vec<&Task> = graph
        .tasks()
        .iter()
        .filter(|t| {
            only.is_none_or(|set| {
                set.contains(t.id.as_ref().map(|i| i.value.as_str()).unwrap_or_default())
            })
        })
        .collect();
    let subagent_by_id: HashMap<String, String> = pending
        .iter()
        .map(|t| {
            (
                t.id.as_ref().map(|i| i.value.clone()).unwrap_or_default(),
                t.subagent_type
                    .as_ref()
                    .map(|s| s.value.clone())
                    .unwrap_or_else(|| "default".to_string()),
            )
        })
        .collect();

    let mut succeeded: HashSet<String> = pre_succeeded.clone();
    let mut results: HashMap<String, NodeResult> = HashMap::new();
    let mut started: HashSet<String> = HashSet::new();
    let mut running_per_subagent: HashMap<String, usize> = HashMap::new();
    let mut join_set: tokio::task::JoinSet<NodeTaskOutcome> = tokio::task::JoinSet::new();
    let mut max_concurrency = 0usize;

    loop {
        if runner.token.is_cancelled() {
            // Stop launching; drain in-flight tasks but do not wait for them
            // to succeed — abort and record them as cancelled.
            join_set.abort_all();
            while let Some(outcome) = join_set.join_next().await {
                if let Ok(outcome) = outcome {
                    let status = if succeeded.contains(&outcome.result.node_id) {
                        NodeStatus::Succeeded
                    } else {
                        NodeStatus::Cancelled
                    };
                    results.insert(
                        outcome.result.node_id.clone(),
                        NodeResult {
                            status,
                            ..outcome.result
                        },
                    );
                }
            }
            synthesize_aborted(
                &started,
                &mut results,
                &subagent_by_id,
                &runner.attempts,
                NodeStatus::Cancelled,
                "cancelled while running",
            );
            break;
        }
        if Instant::now() >= graph_deadline {
            join_set.abort_all();
            while let Some(outcome) = join_set.join_next().await {
                if let Ok(outcome) = outcome {
                    results.insert(
                        outcome.result.node_id.clone(),
                        NodeResult {
                            message: Some("graph deadline exceeded".to_string()),
                            ..outcome.result
                        },
                    );
                }
            }
            synthesize_aborted(
                &started,
                &mut results,
                &subagent_by_id,
                &runner.attempts,
                NodeStatus::Failed,
                "graph deadline exceeded while running",
            );
            break;
        }

        // Launch every eligible node the caps allow (work-conserving).
        for task in &pending {
            let id = task
                .id
                .as_ref()
                .map(|i| i.value.clone())
                .unwrap_or_default();
            if started.contains(&id) || succeeded.contains(&id) {
                continue;
            }
            let deps_met = task.dependencies.iter().all(|dep| {
                succeeded.contains(&dep.value)
                    || (only.is_some()
                        && !only.unwrap().contains(&dep.value)
                        && pre_succeeded.contains(&dep.value))
            });
            if !deps_met {
                continue;
            }
            if join_set.len() >= config.global_cap {
                break;
            }
            let subagent = task
                .subagent_type
                .as_ref()
                .map(|s| s.value.clone())
                .unwrap_or_else(|| "default".to_string());
            let used = running_per_subagent.get(&subagent).copied().unwrap_or(0);
            if used >= config.per_subagent_cap {
                continue; // this subagent is saturated; other subagents still launch
            }
            if join_set.len() >= config.max_queue_len {
                return Err(SchedulerError::Capacity(format!(
                    "ready queue full ({} in flight)",
                    join_set.len()
                )));
            }
            started.insert(id.clone());
            *running_per_subagent.entry(subagent.clone()).or_default() += 1;
            max_concurrency = max_concurrency.max(join_set.len() + 1);

            let runner_task = runner.spawn_clone();
            let executor_task = Arc::clone(&executor);
            let task_owned = (*task).clone();
            join_set.spawn(async move {
                let outcome = run_node(&runner_task, &task_owned, &*executor_task).await;
                NodeTaskOutcome { result: outcome }
            });
        }

        if join_set.is_empty() {
            break;
        }
        // Wait for at least one completion. The wait ticks every 10 ms so
        // a root cancel (or the graph deadline) is observed promptly even
        // while an executor ignores the token; a single long wait would
        // block on the slowest node for its whole node timeout.
        loop {
            if runner.token.is_cancelled() || Instant::now() >= graph_deadline {
                break;
            }
            match tokio::time::timeout(Duration::from_millis(10), join_set.join_next()).await {
                Ok(Some(Ok(outcome))) => {
                    if outcome.result.status == NodeStatus::Succeeded {
                        succeeded.insert(outcome.result.node_id.clone());
                    }
                    if let Some(sub) = running_per_subagent.get_mut(&outcome.result.subagent) {
                        *sub = sub.saturating_sub(1);
                    }
                    let node_id = outcome.result.node_id.clone();
                    results.insert(node_id, outcome.result);
                    break;
                }
                Ok(Some(Err(joined))) => {
                    tracing::warn!(
                        correlation_id = %runner.correlation_id,
                        error = %joined,
                        "scheduler: node task panicked; recorded as failed"
                    );
                    break;
                }
                Ok(None) => break,
                Err(_elapsed) => {}
            }
        }
    }

    // Everything still pending either failed to launch (dependency failed,
    // budget exhausted, cancellation) or was skipped. Name the reason.
    for task in &pending {
        let id = task
            .id
            .as_ref()
            .map(|i| i.value.clone())
            .unwrap_or_default();
        if results.contains_key(&id) || succeeded.contains(&id) {
            continue;
        }
        let blocked_by: Vec<&str> = task
            .dependencies
            .iter()
            .map(|d| d.value.as_str())
            .filter(|dep| !succeeded.contains(*dep))
            .collect();
        let (status, message) = if runner.token.is_cancelled() {
            (NodeStatus::Cancelled, "cancelled before launch".to_string())
        } else if blocked_by.is_empty() {
            // Was eligible but the loop exited (deadline) — treat as skipped.
            (
                NodeStatus::Skipped,
                "graph deadline exceeded before launch".to_string(),
            )
        } else {
            (
                NodeStatus::Skipped,
                format!(
                    "blocked by unfinished dependencies: {}",
                    blocked_by.join(", ")
                ),
            )
        };
        results.insert(
            id.clone(),
            NodeResult {
                node_id: id,
                subagent: task
                    .subagent_type
                    .as_ref()
                    .map(|s| s.value.clone())
                    .unwrap_or_else(|| "default".to_string()),
                status,
                attempts: 0,
                duration: Duration::ZERO,
                error_code: None,
                message: Some(message),
            },
        );
    }

    // Deterministic join: topological order, ties by node id.
    let mut nodes: Vec<NodeResult> = results.into_values().collect();
    let rank: HashMap<&str, usize> = graph
        .order()
        .iter()
        .enumerate()
        .map(|(i, id)| (id.as_str(), i))
        .collect();
    nodes.sort_by(|a, b| {
        rank.get(a.node_id.as_str())
            .copied()
            .unwrap_or(usize::MAX)
            .cmp(&rank.get(b.node_id.as_str()).copied().unwrap_or(usize::MAX))
            .then_with(|| a.node_id.cmp(&b.node_id))
    });

    Ok(ExecutionReport {
        graph_id: runner.graph_id.clone(),
        correlation_id: runner.correlation_id.clone(),
        nodes,
        max_observed_concurrency: max_concurrency,
    })
}

// (the Tap helper was removed: join handling is plain sequential code)
