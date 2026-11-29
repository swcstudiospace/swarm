//! Borrowed read-only view of a task's correlation id (phase 14.5, unit U08; N4-DESIGN §D1).
//!
//! `gsd-state` owns session records, never task rows: the correlation id lives canonically in
//! `tasks.correlation_id`, whose **sole writer** is the taskwriter op list
//! (`gsd-taskwriter::set_correlation_id`, bound once at create by `Tx::insert_task`). This
//! module carries the id as a non-owning reference only, so state-side code (handover
//! threading, U09) can scope lookups by correlation without ever becoming a second writer.
//!
//! # Why this reference cannot write (prove by API shape)
//!
//! * The struct holds only `&'a str` borrows — no owned `String` to insert, no `Tx`, no pool,
//!   no `sqlx` import anywhere in this file.
//! * Every method takes `&self` and returns a borrow or a copy; there is no `&mut self`
//!   method, no constructor that opens a transaction, and no `Drop` with side effects.
//! * The lifetime `'a` ties the view to the row read that produced it: it cannot outlive the
//!   data it views, and it cannot fabricate an id (`new` copies no text, it only narrows the
//!   borrow; empty text yields `None`, the legacy case below).
//!
//! # Legacy id-less units
//!
//! [`CorrelationRef::new`] returns `None` for empty text: the task is accepted-but-flagged,
//! and the debt note is recorded by the writer (`gsd-taskwriter::DebtNote` in the row's
//! notes). State never backfills the id — a `None` here stays `None`.
//!
//! Joins stay by `task_id` ([`CorrelationRef::join_key`]); the correlation id scopes lookups
//! (handover path segments, edge keys) but is never a second lookup authority.

/// A borrowed view of one task's correlation id. Copyable like the borrow it holds; writable
/// through no method on this type.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CorrelationRef<'a> {
    task_id: &'a str,
    correlation_id: &'a str,
}

impl<'a> CorrelationRef<'a> {
    /// Borrows the id pair of one task row. Returns `None` when the correlation text is empty
    /// (legacy id-less unit: accepted-but-flagged by the writer, never backfilled here).
    pub fn new(task_id: &'a str, correlation_id: &'a str) -> Option<Self> {
        if correlation_id.is_empty() {
            None
        } else {
            Some(Self {
                task_id,
                correlation_id,
            })
        }
    }

    /// The task whose row carries the id. Joins stay by this key.
    pub fn task_id(&self) -> &'a str {
        self.task_id
    }

    /// The borrowed opaque correlation id (bare UUID or prefixed; never PII per q1).
    pub fn correlation_id(&self) -> &'a str {
        self.correlation_id
    }

    /// The join key for task-row lookups: always `task_id`, so the correlation id remains a
    /// routing copy and never a second source of truth (N4 D1 table).
    pub fn join_key(&self) -> &'a str {
        self.task_id
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn borrows_both_ids() {
        let view = CorrelationRef::new("t1", "74c21365-b306-464b-bed8-4a60f55c495a").unwrap();
        assert_eq!(view.task_id(), "t1");
        assert_eq!(
            view.correlation_id(),
            "74c21365-b306-464b-bed8-4a60f55c495a"
        );
        assert_eq!(view.join_key(), "t1");
    }

    #[test]
    fn legacy_empty_id_is_none_not_a_write() {
        assert!(CorrelationRef::new("t1", "").is_none());
    }
}
