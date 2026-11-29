//! Execution engine for the new validated-graph scheduling policy.
//!
//! Consumes [`crate::scheduler::ValidatedGraph`] (local adapter over the
//! existing `gsd_proto::gsd::v1::Task` / `TaskDag` public types; this crate
//! adds no dependency on `gsd-sched-core` or `gsd-python`) and runs it
//! work-conserving: a node starts as soon as every dependency succeeded and
//! a global + per-subagent slot is free.
//!
//! Reliability rules (Graph Engineering decisions):
//! * at-least-once: retries only for classified, idempotent,
//!   allow-listed failures; unclassified (or non-idempotent) failure => no retry.
//!   Retries also stop at the node's total retry deadline (`retry_budget`),
//!   which covers attempts and backoff sleeps; each attempt carries the
//!   node idempotency key (`{graph_id}/{node_id}`).
//! * per-node, per-tool and whole-graph timeouts are distinct; none of them
//!   is a retry budget.
//! * partial success: a failed branch blocks only its dependents; disjoint
//!   branches keep running and the report names everything.
//!
//! The legacy `MatrixScheduler` path is untouched; callers fall back to it
//! while the new policy is disabled (see [`crate::scheduler::Scheduler`]).
//!
//! # Module layout
//!
//! This file is the re-export facade of the engine; every path that worked
//! before the split keeps working. The engine is split by the phases of one
//! graph run, verbatim, into sibling modules:
//! * [`context`]: the run context and the executor contract (cancellation
//!   token, per-attempt [`ExecutionCtx`], [`ClassifiedError`],
//!   [`NodeOutput`], [`NodeExecutor`]);
//! * [`report`]: per-node outcomes and the deterministic run report
//!   ([`NodeStatus`], [`NodeResult`], [`ExecutionReport`]);
//! * [`retry`]: the bounded-backoff and retry-gate helpers;
//! * [`graph`]: the graph-phase driver (shared [`Runner`] state and the
//!   work-conserving launch/join loop);
//! * [`node`]: the node-phase runner (one node's attempts, timeouts,
//!   backoff and cancel handling).

mod context;
mod graph;
mod node;
mod report;
mod retry;
#[cfg(test)]
mod tests;

pub use context::{CancellationToken, ClassifiedError, ExecutionCtx, NodeExecutor, NodeOutput};
pub(crate) use graph::{run_graph, Runner};
pub use report::{ExecutionReport, NodeResult, NodeStatus};
