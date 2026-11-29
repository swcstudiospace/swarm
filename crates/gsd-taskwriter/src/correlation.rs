//! Single-writer write path for `tasks.correlation_id` (phase 14.5, unit U08; N4-DESIGN §D1).
//!
//! Implements the N4-DESIGN §D1 recommendation (produced under the poteto-mode
//! **investigation** playbook, `skills/poteto-mode/playbooks/investigation.md` — the same
//! playbook N2-DECOMPOSE, N4-DESIGN and N5-GAPS-HITL used): the task record is the canonical
//! home of the opaque correlation id, and this crate's op list is its sole writer.
//!
//! # Schema read (N4 U1, settled here — no migration)
//!
//! `tasks.correlation_id TEXT NOT NULL` already exists in every authority:
//! `swarm/taskstore.py:72`, `migrations/V0001__taskstore_baseline.sql:14`, the Rust
//! [`REQUIRED_SCHEMA`](crate::store::WriteStore) task list (`store.rs`), and the create binding
//! (`Tx::insert_task`). The column was born `NOT NULL`, so there is nothing to add and no
//! backfill to plan: the expand–contract migration for this column is **not applicable**, and
//! `data_migration_check` reports no destructive DDL and no missing reverse scripts for the
//! migration tree. N4 U1's unpark condition (a second writer or a missing column) did not
//! trigger. N4 U3 is carried as noted: idempotency keys stay derived via
//! `derive_idempotency_key(correlation_id, …)` (`swarm/issue_mapper.py:59-72`) — no new table.
//!
//! # Write-once at create (single-writer rule, SPEC-graph §3.5)
//!
//! The column is bound exactly once, by `Tx::insert_task` on the `CreateTask` step, and is
//! never updated afterwards: there is deliberately **no** `WriterOp` variant that rewrites it,
//! so a correlation id cannot drift away from the graph edges, handover path segments and
//! receipts that were derived from it. [`set_correlation_id`] is the phase-one validation of
//! that binding: `resolve` (inside the list's single `BEGIN IMMEDIATE`) calls it for the
//! create op before the first write statement, so a refused id leaves the store byte-identical.
//!
//! # Transaction and fencing (follows `ops.rs:1-68` patterns)
//!
//! Validation rides [`TaskStoreWriter::apply_ops`](crate::TaskStoreWriter) /
//! [`apply_ops_approving`](crate::TaskStoreWriter::apply_ops_approving): one `BEGIN IMMEDIATE`,
//! every op or none. [`PlanValidator`](crate::plan::PlanValidator) still checks every transition
//! plan of the same list, and the [`ApprovalGuard`](crate::ops#approval-fencing) attestation
//! still gates every step through `APPROVED` — a correlation write never bypasses either, because
//! it commits only with the list that passed both. This function performs no I/O itself.
//!
//! # Legacy id-less units (N4 D1, N5 §1 U1)
//!
//! An empty correlation id is **accepted-but-flagged**: [`set_correlation_id`] returns
//! [`ValidatedOp::LegacyFlagged`] carrying a [`DebtNote`] (`tracker-gap`-style, per the N5
//! `pass_with_recorded_debt` done-criteria), which `resolve_create` records in the new row's
//! notes. The unit is never rejected at intake and its id is never backfilled afterwards.

use gsd_route::{jstr, Fields, Json};

use crate::ops::WriterOp;

/// Maximum correlation id length, shared with the `CorrelationId` newtype bound in
/// `gsd-observability` (opaque string, non-empty, ≤128 chars, reject-never-truncate).
pub const MAX_CORRELATION_ID_LEN: usize = 128;

/// Notes key holding the legacy debt note of an id-less unit.
pub const DEBT_KEY: &str = "correlation_debt";

/// Why a correlation id was refused at intake. Refusals happen in phase one, before the
/// first write statement, so the store is left byte-identical.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CorrelationError {
    /// The id is longer than [`MAX_CORRELATION_ID_LEN`] characters. Over-long ids would break
    /// the observability choke point's `CorrelationId` bound, so they are refused rather than
    /// truncated.
    TooLong {
        /// Character count of the refused id.
        len: usize,
    },
}

impl std::fmt::Display for CorrelationError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            CorrelationError::TooLong { len } => write!(
                f,
                "correlation id of {len} characters exceeds the {MAX_CORRELATION_ID_LEN} limit"
            ),
        }
    }
}

impl std::error::Error for CorrelationError {}

/// Recorded debt of a legacy id-less unit: admitted, flagged, never backfilled.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DebtNote {
    /// The admitted task.
    pub task_id: String,
    /// Fixed human-readable reason (tracker-gap style).
    pub note: String,
}

/// Flags a legacy id-less unit as accepted-but-flagged. Never fails: flagging is not intake.
pub fn flag_legacy(task_id: &str) -> DebtNote {
    DebtNote {
        task_id: task_id.to_string(),
        note: "tracker-gap: task admitted without a correlation id; accepted, flagged, \
               never backfilled (N4 D1 legacy rule)"
            .to_string(),
    }
}

impl DebtNote {
    /// The notes field holding this debt note.
    pub fn field(&self) -> (String, Json) {
        (
            DEBT_KEY.to_string(),
            Json::Obj(vec![
                ("status".to_string(), jstr("flagged")),
                ("task_id".to_string(), jstr(&self.task_id)),
                ("reason".to_string(), jstr(&self.note)),
            ]),
        )
    }
}

/// A correlation-bearing op validated for the write path. See the module documentation for
/// the transaction and fencing context every variant commits under.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ValidatedOp {
    /// A non-empty id within [`MAX_CORRELATION_ID_LEN`]: bind it at create. Bare UUIDs pass
    /// (N5 U2: `_ID_RE` accepts hex plus `-`); no charset is enforced beyond that, preserving
    /// Python parity (`TaskStore.create` stores any text).
    Set {
        /// The task being created.
        task_id: String,
        /// The validated id.
        correlation_id: String,
    },
    /// A legacy empty id: admit the task and record the debt note. Never rejected, never
    /// backfilled.
    LegacyFlagged {
        /// The admitted task.
        task_id: String,
        /// The debt note `resolve_create` stores in the row's notes.
        debt: DebtNote,
    },
    /// An op that names a task but carries no id (every non-create op): the row keeps its
    /// canonical id. Joins stay by `task_id`; no second source of truth is written.
    KeepRow {
        /// The named task.
        task_id: String,
    },
    /// An id that fails validation: the whole op list is refused in phase one, nothing written.
    Refused {
        /// The task that was being created.
        task_id: String,
        /// The refusal reason.
        reason: CorrelationError,
    },
}

/// Validates the correlation id of one [`WriterOp`] for the single-`BEGIN IMMEDIATE` write
/// path. Pure: no I/O, no transaction of its own — the caller (`resolve`, inside the list's
/// transaction) decides the write from the returned variant.
pub fn set_correlation_id(op: &WriterOp) -> ValidatedOp {
    match op {
        WriterOp::CreateTask(task) => {
            if task.correlation_id.is_empty() {
                return ValidatedOp::LegacyFlagged {
                    task_id: task.task_id.clone(),
                    debt: flag_legacy(&task.task_id),
                };
            }
            let len = task.correlation_id.chars().count();
            if len > MAX_CORRELATION_ID_LEN {
                return ValidatedOp::Refused {
                    task_id: task.task_id.clone(),
                    reason: CorrelationError::TooLong { len },
                };
            }
            ValidatedOp::Set {
                task_id: task.task_id.clone(),
                correlation_id: task.correlation_id.clone(),
            }
        }
        WriterOp::Transition { task_id, .. }
        | WriterOp::SetNotes { task_id, .. }
        | WriterOp::AddArtifact { task_id, .. }
        | WriterOp::AppendFeedback { task_id, .. }
        | WriterOp::SetDependsOn { task_id, .. } => ValidatedOp::KeepRow {
            task_id: task_id.clone(),
        },
    }
}

/// Appends [`DEBT_KEY`] to fields, keeping the caller's position when already present (the
/// same order rule as `ops::set_field` for `TaskStore.set_notes`).
pub(crate) fn record_debt(fields: &mut Fields, debt: &DebtNote) {
    let (key, value) = debt.field();
    if let Some(slot) = fields.iter_mut().find(|(name, _)| *name == key) {
        slot.1 = value;
    } else {
        fields.push((key, value));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::NewTask;

    fn create_op(task_id: &str, correlation_id: &str) -> WriterOp {
        let mut task = NewTask::new(task_id, correlation_id, "test.cap");
        task.correlation_id = correlation_id.to_string();
        WriterOp::CreateTask(task)
    }

    #[test]
    fn bare_uuid_is_accepted() {
        let op = create_op("t1", "74c21365-b306-464b-bed8-4a60f55c495a");
        assert!(matches!(op_valid(&op), ValidatedOp::Set { .. }));
    }

    #[test]
    fn empty_id_is_flagged_never_refused() {
        let op = create_op("t1", "");
        match op_valid(&op) {
            ValidatedOp::LegacyFlagged { debt, .. } => {
                assert_eq!(debt.task_id, "t1");
                let (key, _) = debt.field();
                assert_eq!(key, DEBT_KEY);
            }
            other => panic!("expected LegacyFlagged, got {other:?}"),
        }
    }

    #[test]
    fn overlong_id_is_refused() {
        let op = create_op("t1", &"c".repeat(MAX_CORRELATION_ID_LEN + 1));
        assert!(matches!(op_valid(&op), ValidatedOp::Refused { .. }));
    }

    #[test]
    fn non_create_ops_keep_the_row() {
        let op = WriterOp::SetDependsOn {
            task_id: "t1".to_string(),
            depends_on: Vec::new(),
        };
        assert!(matches!(op_valid(&op), ValidatedOp::KeepRow { .. }));
    }

    fn op_valid(op: &WriterOp) -> ValidatedOp {
        set_correlation_id(op)
    }
}
