//! Run context and the executor contract of the execution engine: the cancellation token, the
//! per-attempt context handed to executors, the classified failure, the executor output and the
//! [`NodeExecutor`] trait.
//!
//! Split verbatim out of `execution.rs` (which stays the re-export facade); the public paths are
//! unchanged.

use std::future::Future;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

/// Cooperative cancellation token shared by the whole graph run.
///
/// Executors receive it in [`ExecutionCtx`] and are expected to poll
/// [`CancellationToken::is_cancelled`] between awaits (or race their work
/// against it); the runner also stops launching new nodes once cancelled.
#[derive(Debug, Clone, Default)]
pub struct CancellationToken {
    cancelled: Arc<AtomicBool>,
}

impl CancellationToken {
    /// Creates a token that is not cancelled.
    pub fn new() -> Self {
        Self::default()
    }

    /// Marks the token cancelled. Idempotent.
    pub fn cancel(&self) {
        self.cancelled.store(true, Ordering::SeqCst);
    }

    /// Returns whether the token has been cancelled.
    pub fn is_cancelled(&self) -> bool {
        self.cancelled.load(Ordering::SeqCst)
    }
}

/// Inputs handed to the seed node's executor.
#[derive(Debug, Clone)]
pub struct ExecutionCtx {
    /// Correlation id carried across every log line of this run.
    pub correlation_id: String,
    /// Graph this node belongs to.
    pub graph_id: String,
    /// Node being executed.
    pub node_id: String,
    /// Subagent the node is routed to (`Task.subagent_type`).
    pub subagent: String,
    /// Deduplication key for this node: `{graph_id}/{node_id}` (root + node).
    /// Identical on every attempt of the node, so the executor (or an
    /// idempotency store) can deduplicate retries of the same node while
    /// never confusing two nodes of one graph.
    pub idempotency_key: String,
    /// Remaining budget for this single node attempt; the executor (or the
    /// runner's `tokio::time::timeout`) must honour it. This is the
    /// *effective* attempt budget: the configured node timeout capped by
    /// whatever of the node's total retry budget remains.
    pub node_timeout: Duration,
    /// Budget for a single tool call inside the node; distinct from the
    /// node budget — a long node may need several tool calls.
    pub tool_timeout: Duration,
    /// Cooperative cancellation for the whole run.
    pub token: CancellationToken,
}

/// Failure returned by an executor, classified so the runner can decide
/// whether a retry is ever allowed.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ClassifiedError {
    /// Machine code, e.g. `"E-DEP"`, or `None` when unclassified.
    /// Unclassified failures are never retried.
    pub code: Option<String>,
    /// Whether re-running this node is safe. Retries require this to be
    /// `true`; the runner never retries a non-idempotent node.
    pub idempotent: bool,
    /// Human-readable detail, recorded verbatim in the report provenance.
    pub message: String,
}

impl ClassifiedError {
    /// Unclassified, non-idempotent failure: never retried.
    pub fn unclassified(message: impl Into<String>) -> Self {
        Self {
            code: None,
            idempotent: false,
            message: message.into(),
        }
    }

    /// Classified failure with an explicit idempotency statement.
    pub fn classified(
        code: impl Into<String>,
        idempotent: bool,
        message: impl Into<String>,
    ) -> Self {
        Self {
            code: Some(code.into()),
            idempotent,
            message: message.into(),
        }
    }
}

impl std::fmt::Display for ClassifiedError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match &self.code {
            Some(code) => write!(f, "{code}: {}", self.message),
            None => write!(f, "unclassified: {}", self.message),
        }
    }
}

impl std::error::Error for ClassifiedError {}

/// Successful output of one node.
#[derive(Debug, Clone, Default)]
pub struct NodeOutput {
    /// Opaque payload the executor produced; the runner never interprets it.
    pub payload: String,
}

/// Runs one node. Implementations must honour `ctx.node_timeout` /
/// `ctx.tool_timeout` and observe `ctx.token`; the runner additionally
/// enforces the node timeout around each attempt.
pub trait NodeExecutor: Send + Sync {
    /// Executes one attempt of `ctx.node_id`.
    fn execute<'a>(
        &'a self,
        ctx: ExecutionCtx,
    ) -> impl Future<Output = Result<NodeOutput, ClassifiedError>> + Send + 'a;
}
