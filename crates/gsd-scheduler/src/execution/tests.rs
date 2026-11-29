//! Tests of the execution engine. The bodies are the inline `mod tests` of
//! `execution.rs` moved verbatim (dedented one level) when the engine was
//! split by phase into sibling modules; only the import block changed, to
//! name [`super`]'s re-exports and the sibling modules directly.

use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use gsd_proto::gsd::v1::{SubagentType, Task, TaskId};

use super::retry::backoff_delay;
use super::{
    run_graph, CancellationToken, ClassifiedError, ExecutionCtx, NodeExecutor, NodeOutput,
    NodeStatus, Runner,
};

fn task(id: &str, deps: &[&str], subagent: &str) -> Task {
    Task {
        id: Some(TaskId {
            value: id.to_string(),
        }),
        subagent_type: Some(SubagentType {
            value: subagent.to_string(),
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

struct ScriptExecutor {
    fail_ids: HashMap<String, ClassifiedError>,
    fast_fail_assign_count: Mutex<HashMap<String, usize>>,
}

impl NodeExecutor for ScriptExecutor {
    async fn execute(&self, ctx: ExecutionCtx) -> Result<NodeOutput, ClassifiedError> {
        if ctx.token.is_cancelled() {
            let _ = ctx;
            return Err(ClassifiedError::unclassified("cancelled"));
        }
        {
            let mut counts = self.fast_fail_assign_count.lock().expect("mutex");
            let count = counts.entry(ctx.node_id.clone()).or_insert(0);
            *count += 1;
        }
        if let Some(err) = self.fail_ids.get(&ctx.node_id) {
            return Err(err.clone());
        }
        Ok(NodeOutput {
            payload: ctx.node_id,
        })
    }
}

fn test_config() -> crate::scheduler::SchedulerConfig {
    crate::scheduler::SchedulerConfig {
        feature_enabled: true,
        base_delay: Duration::from_millis(1),
        max_delay: Duration::from_millis(5),
        ..Default::default()
    }
}

#[tokio::test]
async fn unclassified_failure_is_never_retried() {
    let config = test_config();
    let scheduler = crate::scheduler::Scheduler::new(config);
    let graph = scheduler
        .validate(vec![task("a", &[], "s1")])
        .expect("valid");
    let executor = Arc::new(ScriptExecutor {
        fail_ids: HashMap::from([("a".to_string(), ClassifiedError::unclassified("boom"))]),
        fast_fail_assign_count: Mutex::new(HashMap::new()),
    });
    let report = scheduler
        .run(&graph, executor.clone(), CancellationToken::new(), "corr-1")
        .await
        .expect("runs");
    assert_eq!(report.failed(), vec!["a"]);
    assert_eq!(
        report.nodes[0].attempts, 1,
        "unclassified: exactly one attempt"
    );
}

#[tokio::test]
async fn classified_idempotent_allowlisted_failure_retries_then_succeeds() {
    // Flaky executor: fails once with a retryable classified error,
    // succeeds on the second attempt.
    struct Flaky {
        calls: Mutex<HashMap<String, usize>>,
    }
    impl NodeExecutor for Flaky {
        async fn execute(&self, ctx: ExecutionCtx) -> Result<NodeOutput, ClassifiedError> {
            let mut calls = self.calls.lock().expect("mutex");
            let count = calls.entry(ctx.node_id.clone()).or_insert(0);
            *count += 1;
            if *count == 1 {
                Err(ClassifiedError::classified("E-DEP", true, "try again"))
            } else {
                Ok(NodeOutput {
                    payload: ctx.node_id.clone(),
                })
            }
        }
    }
    let config = crate::scheduler::SchedulerConfig {
        retryable_codes: vec!["E-DEP".to_string()],
        ..test_config()
    };
    let scheduler = crate::scheduler::Scheduler::new(config);
    let graph = scheduler
        .validate(vec![task("a", &[], "s1")])
        .expect("valid");
    let report = scheduler
        .run(
            &graph,
            Arc::new(Flaky {
                calls: Mutex::new(HashMap::new()),
            }),
            CancellationToken::new(),
            "corr-2",
        )
        .await
        .expect("runs");
    assert_eq!(report.succeeded(), vec!["a"]);
    assert_eq!(report.nodes[0].attempts, 2);
}

#[tokio::test]
async fn backoff_is_bounded_and_increases() {
    let first = backoff_delay(
        Duration::from_millis(100),
        Duration::from_secs(5),
        0.0,
        1,
        "node-x",
    );
    let second = backoff_delay(
        Duration::from_millis(100),
        Duration::from_secs(5),
        0.0,
        2,
        "node-x",
    );
    assert_eq!(first, Duration::from_millis(100));
    assert_eq!(second, Duration::from_millis(200));
    // Even with jitter it never exceeds max_delay * (1 + fraction).
    let jittered = backoff_delay(
        Duration::from_secs(10),
        Duration::from_secs(60),
        0.5,
        30,
        "node-x",
    );
    assert!(jittered <= Duration::from_secs(90));
}

#[tokio::test]
async fn partial_failure_preserves_disjoint_branch_and_names_blocked() {
    let config = test_config();
    let scheduler = crate::scheduler::Scheduler::new(config);
    // a -> b (fails), c (independent, succeeds)
    let graph = scheduler
        .validate(vec![
            task("a", &[], "s1"),
            task("b", &["a"], "s1"),
            task("c", &[], "s1"),
        ])
        .expect("valid");
    let executor = Arc::new(ScriptExecutor {
        fail_ids: HashMap::from([("a".to_string(), ClassifiedError::unclassified("a exploded"))]),
        fast_fail_assign_count: Mutex::new(HashMap::new()),
    });
    let report = scheduler
        .run(&graph, executor, CancellationToken::new(), "corr-3")
        .await
        .expect("runs");
    assert_eq!(report.failed(), vec!["a"]);
    assert_eq!(report.skipped(), vec!["b"], "dependent is named as skipped");
    assert_eq!(report.succeeded(), vec!["c"], "disjoint branch preserved");
    // Deterministic join order: topological, ties by id.
    let ids: Vec<&str> = report.nodes.iter().map(|n| n.node_id.as_str()).collect();
    assert_eq!(ids, vec!["a", "b", "c"]);
}

/// Cooperative cancel mid-flight: the running node ends `Cancelled`,
/// its dependent (never eligible) is named `Cancelled` with zero
/// attempts, and the already-finished disjoint node stays `Succeeded`.
#[tokio::test]
async fn cancellation_mid_flight_aborts_running_and_names_unstarted() {
    struct SlowExecutor {
        started: Arc<AtomicBool>,
        calls: Mutex<HashMap<String, usize>>,
    }
    impl NodeExecutor for SlowExecutor {
        async fn execute(&self, ctx: ExecutionCtx) -> Result<NodeOutput, ClassifiedError> {
            {
                let mut calls = self.calls.lock().expect("mutex");
                *calls.entry(ctx.node_id.clone()).or_insert(0) += 1;
            }
            if ctx.node_id == "a" {
                // Long-running node: polls the cooperative token, so
                // cancellation is observed mid-flight.
                self.started.store(true, Ordering::SeqCst);
                loop {
                    if ctx.token.is_cancelled() {
                        return Err(ClassifiedError::unclassified("cancelled while running"));
                    }
                    tokio::time::sleep(Duration::from_millis(5)).await;
                }
            }
            Ok(NodeOutput {
                payload: ctx.node_id.clone(),
            })
        }
    }
    let config = crate::scheduler::SchedulerConfig {
        node_timeout: Duration::from_secs(30),
        ..test_config()
    };
    let scheduler = crate::scheduler::Scheduler::new(config);
    let graph = scheduler
        .validate(vec![
            task("a", &[], "s1"),
            task("b", &["a"], "s1"),
            task("c", &[], "s1"),
        ])
        .expect("valid");
    let token = CancellationToken::new();
    let started = Arc::new(AtomicBool::new(false));
    let executor = Arc::new(SlowExecutor {
        started: Arc::clone(&started),
        calls: Mutex::new(HashMap::new()),
    });
    let run_token = token.clone();
    let running = tokio::spawn(async move {
        scheduler
            .run(&graph, executor, run_token, "corr-cancel-mid")
            .await
    });
    // Wait (bounded) for node `a` to be in flight, then cancel.
    for _ in 0..200 {
        if started.load(Ordering::SeqCst) {
            break;
        }
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
    assert!(
        started.load(Ordering::SeqCst),
        "node a must be in flight before cancelling"
    );
    token.cancel();
    let report = running
        .await
        .expect("run task")
        .expect("report even when cancelled");
    let status = |id: &str| {
        report
            .nodes
            .iter()
            .find(|n| n.node_id == id)
            .map(|n| n.status)
    };
    assert_eq!(status("a"), Some(NodeStatus::Cancelled));
    assert_eq!(status("b"), Some(NodeStatus::Cancelled));
    let b = report
        .nodes
        .iter()
        .find(|n| n.node_id == "b")
        .expect("b named");
    assert_eq!(b.attempts, 0, "dependent never launched after cancel");
    assert_eq!(status("c"), Some(NodeStatus::Succeeded));
}

/// Partial failure, then a targeted retry at the runner level
/// (`pre_succeeded` + `only`): only the failed subgraph re-executes;
/// the completed branch's executor is never called again.
#[tokio::test]
async fn partial_failure_targeted_retry_reruns_only_failed_subgraph() {
    struct OkExecutor {
        calls: Mutex<HashMap<String, usize>>,
    }
    impl NodeExecutor for OkExecutor {
        async fn execute(&self, ctx: ExecutionCtx) -> Result<NodeOutput, ClassifiedError> {
            let mut calls = self.calls.lock().expect("mutex");
            *calls.entry(ctx.node_id.clone()).or_insert(0) += 1;
            Ok(NodeOutput {
                payload: ctx.node_id.clone(),
            })
        }
    }
    let config = test_config();
    let scheduler = crate::scheduler::Scheduler::new(config);
    let graph = scheduler
        .validate(vec![
            task("a", &[], "s1"),
            task("b", &["a"], "s1"),
            task("c", &[], "s1"),
        ])
        .expect("valid");
    let first = Arc::new(ScriptExecutor {
        fail_ids: HashMap::from([("a".to_string(), ClassifiedError::unclassified("a exploded"))]),
        fast_fail_assign_count: Mutex::new(HashMap::new()),
    });
    let report = scheduler
        .run(&graph, first, CancellationToken::new(), "corr-retry-1")
        .await
        .expect("runs");
    assert_eq!(report.failed(), vec!["a"]);
    assert_eq!(report.skipped(), vec!["b"]);
    assert_eq!(report.succeeded(), vec!["c"]);

    let runner = Runner::new(
        scheduler.config().clone(),
        "graph-retry".to_string(),
        "corr-retry-2".to_string(),
        CancellationToken::new(),
    );
    let retry_executor = Arc::new(OkExecutor {
        calls: Mutex::new(HashMap::new()),
    });
    let pre_succeeded: HashSet<String> = ["c".to_string()].into_iter().collect();
    let only: HashSet<String> = ["a".to_string(), "b".to_string()].into_iter().collect();
    let retry_report = run_graph(
        &runner,
        &graph,
        Arc::clone(&retry_executor),
        &pre_succeeded,
        Some(&only),
    )
    .await
    .expect("retry runs");
    assert_eq!(retry_report.succeeded(), vec!["a", "b"]);
    let calls = retry_executor.calls.lock().expect("mutex");
    assert_eq!(calls.get("c"), None, "completed branch must not re-execute");
    assert_eq!(calls.get("a"), Some(&1));
    assert_eq!(calls.get("b"), Some(&1));
}

/// Retry-then-fail: a classified, idempotent, allow-listed failure is
/// retried up to `max_attempts` and then fails; the dependent is
/// skipped (never run without its inputs) and the partial report is
/// never a full success.
#[tokio::test]
async fn retry_then_fail_exhausts_attempts_and_skips_dependent() {
    let config = crate::scheduler::SchedulerConfig {
        retryable_codes: vec!["E-DEP".to_string()],
        max_attempts: 3,
        ..test_config()
    };
    let scheduler = crate::scheduler::Scheduler::new(config);
    let graph = scheduler
        .validate(vec![task("a", &[], "s1"), task("b", &["a"], "s1")])
        .expect("valid");
    let executor = Arc::new(ScriptExecutor {
        fail_ids: HashMap::from([(
            "a".to_string(),
            ClassifiedError::classified("E-DEP", true, "still down"),
        )]),
        fast_fail_assign_count: Mutex::new(HashMap::new()),
    });
    let report = scheduler
        .run(
            &graph,
            executor,
            CancellationToken::new(),
            "corr-retry-fail",
        )
        .await
        .expect("runs");
    assert_eq!(report.failed(), vec!["a"]);
    assert_eq!(report.skipped(), vec!["b"]);
    assert!(report.cancelled().is_empty());
    assert!(!report.is_full_success(), "partial is not full success");
    let a = report
        .nodes
        .iter()
        .find(|n| n.node_id == "a")
        .expect("a named");
    assert_eq!(a.attempts, 3, "bounded retries: max_attempts total");
    assert_eq!(a.error_code.as_deref(), Some("E-DEP"));
    let b = report
        .nodes
        .iter()
        .find(|n| n.node_id == "b")
        .expect("b named");
    assert_eq!(b.attempts, 0, "dependent never ran without inputs");
}

/// The total retry deadline caps retries below `max_attempts`: a
/// backoff that would cross the deadline is never slept.
#[tokio::test]
async fn retry_budget_caps_retries_below_max_attempts() {
    let config = crate::scheduler::SchedulerConfig {
        retryable_codes: vec!["E-DEP".to_string()],
        max_attempts: 10,
        // First retry would sleep 50 ms, which alone crosses the
        // 30 ms total budget, so no retry happens at all.
        retry_budget: Duration::from_millis(30),
        base_delay: Duration::from_millis(50),
        max_delay: Duration::from_millis(50),
        jitter_fraction: 0.0,
        ..test_config()
    };
    let scheduler = crate::scheduler::Scheduler::new(config);
    let graph = scheduler
        .validate(vec![task("a", &[], "s1")])
        .expect("valid");
    let executor = Arc::new(ScriptExecutor {
        fail_ids: HashMap::from([(
            "a".to_string(),
            ClassifiedError::classified("E-DEP", true, "still down"),
        )]),
        fast_fail_assign_count: Mutex::new(HashMap::new()),
    });
    let report = scheduler
        .run(
            &graph,
            executor,
            CancellationToken::new(),
            "corr-retry-budget",
        )
        .await
        .expect("runs");
    assert_eq!(report.failed(), vec!["a"]);
    assert_eq!(
        report.nodes[0].attempts, 1,
        "total deadline, not attempt count, bounded the retries"
    );
}

/// Timeout-cancel: a hanging executor that ignores the token is cut
/// off by the typed per-attempt timeout (E-TIMEOUT) — no zombie.
#[tokio::test]
async fn node_timeout_aborts_hanging_executor_without_zombie() {
    struct HangingExecutor;
    impl NodeExecutor for HangingExecutor {
        async fn execute(&self, _ctx: ExecutionCtx) -> Result<NodeOutput, ClassifiedError> {
            tokio::time::sleep(Duration::from_secs(30)).await;
            Ok(NodeOutput {
                payload: "never".to_string(),
            })
        }
    }
    let config = crate::scheduler::SchedulerConfig {
        node_timeout: Duration::from_millis(30),
        tool_timeout: Duration::from_millis(10),
        ..test_config()
    };
    let scheduler = crate::scheduler::Scheduler::new(config);
    let graph = scheduler
        .validate(vec![task("a", &[], "s1"), task("b", &["a"], "s1")])
        .expect("valid");
    let started_at = Instant::now();
    let report = scheduler
        .run(
            &graph,
            Arc::new(HangingExecutor),
            CancellationToken::new(),
            "corr-timeout",
        )
        .await
        .expect("runs");
    assert!(
        started_at.elapsed() < Duration::from_secs(5),
        "run returned instead of waiting for the hanging node"
    );
    assert_eq!(report.failed(), vec!["a"]);
    assert_eq!(report.timed_out(), vec!["a"]);
    assert_eq!(report.skipped(), vec!["b"]);
    assert!(!report.is_full_success());
    assert_eq!(
        report.nodes[0].error_code.as_deref(),
        Some("E-TIMEOUT"),
        "typed timeout, distinct from cancel and failure"
    );
}

/// Mid-graph root cancel aborts a running node that ignores the token:
/// it is reported Cancelled with the attempts it made (no orphan with
/// dropped provenance), the queue is never launched, and an already
/// finished disjoint node stays Succeeded.
#[tokio::test]
async fn mid_graph_cancel_aborts_token_ignoring_node_with_provenance() {
    struct IgnoringExecutor {
        started: Arc<AtomicBool>,
        finished_c: Arc<AtomicBool>,
    }
    impl NodeExecutor for IgnoringExecutor {
        async fn execute(&self, ctx: ExecutionCtx) -> Result<NodeOutput, ClassifiedError> {
            if ctx.node_id == "a" {
                self.started.store(true, Ordering::SeqCst);
                // Ignores ctx.token entirely: only the runner's abort
                // can stop this.
                tokio::time::sleep(Duration::from_secs(30)).await;
            }
            if ctx.node_id == "c" {
                self.finished_c.store(true, Ordering::SeqCst);
            }
            Ok(NodeOutput {
                payload: ctx.node_id.clone(),
            })
        }
    }
    let config = crate::scheduler::SchedulerConfig {
        node_timeout: Duration::from_secs(30),
        ..test_config()
    };
    let scheduler = crate::scheduler::Scheduler::new(config);
    let graph = scheduler
        .validate(vec![
            task("a", &[], "s1"),
            task("b", &["a"], "s1"),
            task("c", &[], "s1"),
        ])
        .expect("valid");
    let token = CancellationToken::new();
    let started = Arc::new(AtomicBool::new(false));
    let finished_c = Arc::new(AtomicBool::new(false));
    let executor = Arc::new(IgnoringExecutor {
        started: Arc::clone(&started),
        finished_c: Arc::clone(&finished_c),
    });
    let run_token = token.clone();
    let running = tokio::spawn(async move {
        scheduler
            .run(&graph, executor, run_token, "corr-cancel-ignoring")
            .await
    });
    for _ in 0..200 {
        if started.load(Ordering::SeqCst) && finished_c.load(Ordering::SeqCst) {
            break;
        }
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
    assert!(started.load(Ordering::SeqCst), "a must be in flight");
    assert!(finished_c.load(Ordering::SeqCst), "c must be done");
    token.cancel();
    let started_at = Instant::now();
    let report = running
        .await
        .expect("run task")
        .expect("report even when cancelled");
    assert!(
        started_at.elapsed() < Duration::from_secs(5),
        "abort returned without waiting 30 s"
    );
    let status = |id: &str| {
        report
            .nodes
            .iter()
            .find(|n| n.node_id == id)
            .map(|n| (n.status, n.attempts))
    };
    assert_eq!(status("a"), Some((NodeStatus::Cancelled, 1)));
    assert_eq!(status("b"), Some((NodeStatus::Cancelled, 0)));
    assert_eq!(status("c"), Some((NodeStatus::Succeeded, 1)));
    assert_eq!(report.cancelled(), vec!["a", "b"]);
    assert!(!report.is_full_success());
}

/// The idempotency key is root + node and identical across attempts,
/// so a deduplicating executor sees one key per node, never one per
/// attempt.
#[tokio::test]
async fn idempotency_key_is_root_plus_node_and_stable_across_attempts() {
    struct KeyRecordingFlaky {
        keys: Mutex<Vec<String>>,
        calls: Mutex<HashMap<String, usize>>,
    }
    impl NodeExecutor for KeyRecordingFlaky {
        async fn execute(&self, ctx: ExecutionCtx) -> Result<NodeOutput, ClassifiedError> {
            self.keys
                .lock()
                .expect("mutex")
                .push(ctx.idempotency_key.clone());
            let mut calls = self.calls.lock().expect("mutex");
            let count = calls.entry(ctx.node_id.clone()).or_insert(0);
            *count += 1;
            if *count < 3 {
                Err(ClassifiedError::classified("E-DEP", true, "flaky"))
            } else {
                Ok(NodeOutput {
                    payload: ctx.node_id.clone(),
                })
            }
        }
    }
    let config = crate::scheduler::SchedulerConfig {
        retryable_codes: vec!["E-DEP".to_string()],
        ..test_config()
    };
    let scheduler = crate::scheduler::Scheduler::new(config);
    let graph = scheduler
        .validate(vec![task("a", &[], "s1")])
        .expect("valid");
    let executor = Arc::new(KeyRecordingFlaky {
        keys: Mutex::new(Vec::new()),
        calls: Mutex::new(HashMap::new()),
    });
    let report = scheduler
        .run(
            &graph,
            Arc::clone(&executor),
            CancellationToken::new(),
            "corr-idem",
        )
        .await
        .expect("runs");
    assert!(report.is_full_success());
    assert_eq!(report.nodes[0].attempts, 3);
    let keys = executor.keys.lock().expect("mutex");
    assert_eq!(keys.len(), 3);
    assert!(
        keys.iter().all(|key| key == "graph/a"),
        "root+node key stable across attempts, got {keys:?}"
    );
}

#[tokio::test]
async fn clean_run_is_a_full_success() {
    let config = test_config();
    let scheduler = crate::scheduler::Scheduler::new(config);
    let graph = scheduler
        .validate(vec![task("a", &[], "s1"), task("b", &["a"], "s1")])
        .expect("valid");
    let executor = Arc::new(ScriptExecutor {
        fail_ids: HashMap::new(),
        fast_fail_assign_count: Mutex::new(HashMap::new()),
    });
    let report = scheduler
        .run(&graph, executor, CancellationToken::new(), "corr-clean")
        .await
        .expect("runs");
    assert!(report.is_full_success());
    assert!(report.cancelled().is_empty());
    assert!(report.timed_out().is_empty());
    assert_eq!(report.succeeded(), vec!["a", "b"]);
}
