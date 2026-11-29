//! The node-phase runner of the execution engine: one node's attempts with
//! the typed per-attempt timeout, the bounded cooperative backoff, and the
//! cancel handling around them.
//!
//! Split verbatim out of `execution.rs` (which stays the re-export facade);
//! the only change is the visibility widening to `pub(super)` so the
//! graph-phase driver ([`super::graph`]) can call it.

use std::time::{Duration, Instant};

use gsd_proto::gsd::v1::Task;

use super::context::{ClassifiedError, ExecutionCtx, NodeExecutor};
use super::graph::Runner;
use super::report::{NodeResult, NodeStatus};
use super::retry::{backoff_delay, retry_allowed};

// Retry helper used by the node task: runs one node with bounded
// exp-backoff + jitter. The per-attempt `tokio::time::timeout` is the
// *node* timeout; the *tool* timeout is handed to the executor via the
// context, and the *graph* timeout is owned by the runner loop.
pub(super) async fn run_node<E: NodeExecutor>(
    runner: &Runner,
    task: &Task,
    executor: &E,
) -> NodeResult {
    let config = &runner.config;
    let node_id = task
        .id
        .as_ref()
        .map(|i| i.value.clone())
        .unwrap_or_default();
    let subagent = task
        .subagent_type
        .as_ref()
        .map(|s| s.value.clone())
        .unwrap_or_else(|| "default".to_string());
    let retries_allowed = config.max_attempts.saturating_sub(1);
    // Root + node: stable across every attempt of this node.
    let idempotency_key = format!("{}/{}", runner.graph_id, node_id);
    let mut attempts = 0u32;
    let mut last_err: Option<ClassifiedError> = None;
    let node_started = Instant::now();
    // Total deadline for this node's attempts plus backoff sleeps: retries
    // never outlive it, no matter what max_attempts says.
    let retry_deadline = node_started + config.retry_budget;

    loop {
        if runner.token.is_cancelled() {
            break;
        }
        let budget_left = retry_deadline.saturating_duration_since(Instant::now());
        if budget_left.is_zero() {
            break;
        }
        attempts += 1;
        {
            let mut map = runner.attempts.lock().expect("attempts mutex");
            map.insert(node_id.clone(), attempts);
        }
        // Effective attempt budget: node timeout capped by what the total
        // retry deadline still has left.
        let attempt_timeout = config.node_timeout.min(budget_left);
        let budget_capped = budget_left < config.node_timeout;
        let ctx = ExecutionCtx {
            correlation_id: runner.correlation_id.clone(),
            graph_id: runner.graph_id.clone(),
            node_id: node_id.clone(),
            subagent: subagent.clone(),
            idempotency_key: idempotency_key.clone(),
            node_timeout: attempt_timeout,
            tool_timeout: config.tool_timeout,
            token: runner.token.clone(),
        };
        tracing::info!(
            correlation_id = %ctx.correlation_id,
            graph_id = %ctx.graph_id,
            node_id = %ctx.node_id,
            subagent = %ctx.subagent,
            attempt = attempts,
            "scheduler: launching node"
        );
        let attempt_future = tokio::time::timeout(attempt_timeout, executor.execute(ctx));
        let outcome = match attempt_future.await {
            Ok(result) => result,
            Err(_elapsed) => Err(ClassifiedError::classified(
                "E-TIMEOUT",
                false,
                if budget_capped {
                    format!("node {node_id} exceeded its total retry budget")
                } else {
                    format!("node {node_id} exceeded its node timeout")
                },
            )),
        };
        match outcome {
            Ok(_output) => {
                return NodeResult {
                    node_id,
                    subagent,
                    status: NodeStatus::Succeeded,
                    attempts,
                    duration: node_started.elapsed(),
                    error_code: None,
                    message: None,
                };
            }
            Err(err) => {
                tracing::warn!(
                    correlation_id = %runner.correlation_id,
                    graph_id = %runner.graph_id,
                    node_id = %node_id,
                    subagent = %subagent,
                    attempt = attempts,
                    error = %err,
                    "scheduler: node attempt failed"
                );
                last_err = Some(err);
                if !retry_allowed(
                    last_err.as_ref().expect("last_err set above"),
                    &config.retryable_codes,
                ) || attempts > retries_allowed
                {
                    break;
                }
                let delay = backoff_delay(
                    config.base_delay,
                    config.max_delay,
                    config.jitter_fraction,
                    attempts,
                    &node_id,
                );
                // A backoff that would cross the total retry deadline is
                // not slept: the node fails with its last error instead.
                if Instant::now() + delay >= retry_deadline {
                    break;
                }
                // Cooperative sleep: sleep `delay` in small slices, bailing
                // early when the token is cancelled (never sleep through it).
                let mut remaining = delay;
                loop {
                    if runner.token.is_cancelled() || remaining.is_zero() {
                        break;
                    }
                    let step = remaining.min(Duration::from_millis(10));
                    tokio::time::sleep(step).await;
                    remaining = remaining.saturating_sub(step);
                }
                if runner.token.is_cancelled() {
                    break;
                }
            }
        }
    }

    let duration = node_started.elapsed();
    if runner.token.is_cancelled() && attempts == 0 {
        return NodeResult {
            node_id,
            subagent,
            status: NodeStatus::Cancelled,
            attempts,
            duration,
            error_code: None,
            message: Some("cancelled before first attempt".to_string()),
        };
    }
    let err = last_err.unwrap_or_else(|| ClassifiedError::unclassified("cancelled"));
    NodeResult {
        node_id,
        subagent,
        status: if runner.token.is_cancelled() {
            NodeStatus::Cancelled
        } else {
            NodeStatus::Failed
        },
        attempts,
        duration,
        error_code: err.code.clone(),
        message: Some(err.message.clone()),
    }
}
