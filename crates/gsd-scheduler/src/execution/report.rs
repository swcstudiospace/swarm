//! Per-node outcomes and the deterministic run report of the execution engine.
//!
//! Split verbatim out of `execution.rs` (which stays the re-export facade); the public paths are
//! unchanged.

use std::time::Duration;

/// How one node ended. `Skipped` means it never started because an ancestor
/// failed (or the run was cancelled / hit the graph deadline).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NodeStatus {
    Succeeded,
    Failed,
    Skipped,
    Cancelled,
}

/// Provenance for one node in an [`ExecutionReport`].
#[derive(Debug, Clone)]
pub struct NodeResult {
    /// Node id.
    pub node_id: String,
    /// Subagent the node was routed to.
    pub subagent: String,
    /// How the node ended.
    pub status: NodeStatus,
    /// Attempts actually made (1 == no retry happened).
    pub attempts: u32,
    /// Wall time spent inside this node's attempts plus backoff sleeps.
    pub duration: Duration,
    /// Error code of the final failure, if any (`None` == unclassified).
    pub error_code: Option<String>,
    /// Final failure message (or the skip reason), if any.
    pub message: Option<String>,
}

/// Deterministic, dependency-ordered outcome of one graph run.
#[derive(Debug, Clone)]
pub struct ExecutionReport {
    /// Graph that ran.
    pub graph_id: String,
    /// Correlation id of the run.
    pub correlation_id: String,
    /// One entry per node, ordered by dependency (topological) order with
    /// ties broken by node id — never by completion order.
    pub nodes: Vec<NodeResult>,
    /// Highest number of simultaneously running nodes observed.
    pub max_observed_concurrency: usize,
}

impl ExecutionReport {
    /// Succeeded node ids, in report order.
    pub fn succeeded(&self) -> Vec<&str> {
        self.nodes
            .iter()
            .filter(|n| n.status == NodeStatus::Succeeded)
            .map(|n| n.node_id.as_str())
            .collect()
    }

    /// Failed node ids, in report order.
    pub fn failed(&self) -> Vec<&str> {
        self.nodes
            .iter()
            .filter(|n| n.status == NodeStatus::Failed)
            .map(|n| n.node_id.as_str())
            .collect()
    }

    /// Skipped node ids, in report order.
    pub fn skipped(&self) -> Vec<&str> {
        self.nodes
            .iter()
            .filter(|n| n.status == NodeStatus::Skipped)
            .map(|n| n.node_id.as_str())
            .collect()
    }

    /// Cancelled node ids, in report order (root cancel stopped them
    /// before they could finish).
    pub fn cancelled(&self) -> Vec<&str> {
        self.nodes
            .iter()
            .filter(|n| n.status == NodeStatus::Cancelled)
            .map(|n| n.node_id.as_str())
            .collect()
    }

    /// Nodes that hit a typed attempt or retry-budget timeout, in report
    /// order: failed nodes whose final error code is `E-TIMEOUT`.
    pub fn timed_out(&self) -> Vec<&str> {
        self.nodes
            .iter()
            .filter(|n| {
                n.status == NodeStatus::Failed && n.error_code.as_deref() == Some("E-TIMEOUT")
            })
            .map(|n| n.node_id.as_str())
            .collect()
    }

    /// Whether every node succeeded. A partial report (any failed,
    /// skipped or cancelled node) is never a full success: callers must
    /// read the per-node lists, never assume the run completed.
    pub fn is_full_success(&self) -> bool {
        self.nodes.iter().all(|n| n.status == NodeStatus::Succeeded)
    }

    /// Nodes that did not succeed: the targeted failed-subgraph, ready for
    /// [`crate::scheduler::Scheduler::retry_failed_subgraph`].
    pub fn failed_subgraph(&self) -> Vec<String> {
        self.nodes
            .iter()
            .filter(|n| n.status != NodeStatus::Succeeded)
            .map(|n| n.node_id.clone())
            .collect()
    }
}
