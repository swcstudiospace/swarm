//! Borrowed handover routing links scoped by correlation id (phase 14.5, unit U09;
//! N2-DECOMPOSE U09, N4-DESIGN §D1, N5-GAPS-HITL §U2).
//!
//! Produced under the poteto-mode **investigation** playbook
//! (`skills/poteto-mode/playbooks/investigation.md`) — the same read-only,
//! evidence-first playbook N2-DECOMPOSE, N4-DESIGN and N5-GAPS-HITL were produced
//! under, and the same playbook behind the U08 record path this module joins
//! against (`gsd-taskwriter::set_correlation_id`, `gsd-state::CorrelationRef`).
//!
//! # Routing-copy convention
//!
//! The Task Store row stays the single source of truth: `tasks.correlation_id`
//! is written once, at create, by the taskwriter op list (the sole writer, U08),
//! and is read back as [`CorrelationRef`](crate::correlation_ref::CorrelationRef)
//! (the U08 record path). A [`HandoverLink`] is a **routing copy** of that id —
//! it carries the borrowed id plus the task key plus the handover sequence
//! number so readers can locate the file at
//! `<swarm_dir>/handovers/<correlation_id>/<task_id>.<seq>.json` without ever
//! becoming a second lookup authority. Joins stay by [`HandoverLink::join_key`]
//! (`task_id`); the correlation id scopes the path segment only.
//!
//! # Validation rule (N5 U2)
//!
//! The correlation id is validated as a **bare opaque UUID**: non-empty, at most
//! [`MAX_CORRELATION_ID_LEN`] characters, hex digits plus `-` only — no prefix
//! is required and none is stripped. This mirrors the writer-side rule
//! (`gsd-taskwriter::set_correlation_id`: bare UUIDs pass, `_ID_RE` accepts hex
//! plus `-`, over-long ids are refused rather than truncated), preserving
//! Python parity (`TaskStore.create` stores any text; grouping is not enforced
//! here either).
//!
//! # Legacy id-less units
//!
//! An empty correlation id is **accepted-but-flagged**: [`CorrelationRef::new`]
//! returns `None`, so no [`HandoverLink`] can be built for it. The legacy unit
//! is represented instead by [`LegacyHandover`], whose [`debt_note`](LegacyHandover::debt_note)
//! carries the tracker-gap-style debt note (recorded in the row's notes by the
//! writer, never here) and whose [`unscoped_path`](LegacyHandover::unscoped_path)
//! visibly flags the missing scope (`.../handovers/unscoped/...`). The unit is
//! never rejected at intake and its id is never backfilled afterwards.
//!
//! # Why this link cannot write (prove by `&`-only API shape)
//!
//! * Every type in this file holds only `&'a str` borrows and `Copy` scalars —
//!   no owned `String` to insert, no `Tx`, no pool, no `sqlx` import, no
//!   `std::fs` import anywhere in this file.
//! * Every method takes `&self` (or no receiver for the pure validators) and
//!   returns a borrow, a copy, or a freshly formatted `String` path; there is
//!   no `&mut self` method, no constructor that opens a transaction, no
//!   filesystem read, and no `Drop` with side effects. `path` formats text —
//!   it performs no I/O.
//! * The lifetime `'a` ties each link to the row read that produced its
//!   [`CorrelationRef`](crate::correlation_ref::CorrelationRef): a link cannot
//!   outlive the data it views, and it cannot fabricate an id.

use crate::correlation_ref::CorrelationRef;

/// Maximum correlation-id length, mirroring
/// `gsd-taskwriter::MAX_CORRELATION_ID_LEN` (read-only reference — this crate
/// holds no dependency on the writer; the bound is restated here so the
/// routing copy validates exactly what the sole writer binds).
pub const MAX_CORRELATION_ID_LEN: usize = 128;

/// Debt marker segment used by [`LegacyHandover::unscoped_path`] so an id-less
/// path visibly flags its missing scope instead of silently joining one.
pub const UNSCOPED_SEGMENT: &str = "unscoped";

/// Returns `true` when `id` is a bare opaque UUID (N5 U2): non-empty, within
/// [`MAX_CORRELATION_ID_LEN`] characters, hex digits plus `-` only. No prefix
/// is required and none is stripped; grouping is not enforced (Python parity).
/// Pure: no I/O, no store access.
pub fn is_valid_correlation_id(id: &str) -> bool {
    !id.is_empty()
        && id.chars().count() <= MAX_CORRELATION_ID_LEN
        && id.chars().all(|c| c.is_ascii_hexdigit() || c == '-')
}

/// A borrowed routing link to one handover file. All borrows — the link never
/// owns task data and, per the module documentation, cannot write through any
/// method on this type.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HandoverLink<'a> {
    /// The borrowed correlation id (routing copy of the Task Store row's id).
    pub correlation_id: CorrelationRef<'a>,
    /// The task whose row carries the id. Joins stay by this key.
    pub task_id: &'a str,
    /// The handover sequence number (`<task_id>.<seq>.json`).
    pub seq: u64,
}

impl<'a> HandoverLink<'a> {
    /// Borrows the routing link for one task row's handover sequence. The
    /// caller resolves the row first (U08 record path) and passes its
    /// [`CorrelationRef`](crate::correlation_ref::CorrelationRef); this
    /// constructor copies no text and performs no I/O.
    pub fn new(correlation_id: CorrelationRef<'a>, task_id: &'a str, seq: u64) -> Self {
        Self {
            correlation_id,
            task_id,
            seq,
        }
    }

    /// The borrowed opaque correlation id scoping this link's path segment.
    pub fn correlation_id(&self) -> &'a str {
        self.correlation_id.correlation_id()
    }

    /// The task whose row carries the id.
    pub fn task_id(&self) -> &'a str {
        self.task_id
    }

    /// The handover sequence number.
    pub fn seq(&self) -> u64 {
        self.seq
    }

    /// The join key for task-row lookups: always `task_id`, so the correlation
    /// id remains a routing copy and never a second source of truth (N4 D1).
    pub fn join_key(&self) -> &'a str {
        self.task_id
    }

    /// The handover file this link routes to:
    /// `<swarm_dir>/handovers/<correlation_id>/<task_id>.<seq>.json`.
    /// Formats text only — performs no I/O and creates nothing.
    pub fn path(&self, swarm_dir: &str) -> String {
        format!(
            "{}/handovers/{}/{}.{}.json",
            swarm_dir.trim_end_matches('/'),
            self.correlation_id(),
            self.task_id,
            self.seq
        )
    }
}

/// Narrows candidate links to one task, joining by `task_id` only (the U08
/// record path's [`join_key`](CorrelationRef::join_key)): the correlation
/// segment scopes each link's path but never the match, and the Task Store row
/// stays the single source of truth. The caller supplies the candidates (built
/// from rows it already resolved); this function scans no directory, reads no
/// store, and writes nothing — it filters the borrowed slice it was given.
pub fn link_for<'a>(task_id: &str, links: &[HandoverLink<'a>]) -> Vec<HandoverLink<'a>> {
    links
        .iter()
        .copied()
        .filter(|link| link.join_key() == task_id)
        .collect()
}

/// An accepted-but-flagged legacy unit without a correlation id: admitted,
/// flagged with a debt note, never backfilled, never rejected. All borrows —
/// like [`HandoverLink`], this type owns nothing and cannot write; the debt
/// note text it formats is recorded in the row's notes by the writer, never
/// here.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct LegacyHandover<'a> {
    /// The admitted task.
    pub task_id: &'a str,
    /// The handover sequence number.
    pub seq: u64,
}

impl<'a> LegacyHandover<'a> {
    /// Borrows the legacy marker for one id-less unit. Copies no text,
    /// performs no I/O.
    pub fn new(task_id: &'a str, seq: u64) -> Self {
        Self { task_id, seq }
    }

    /// The task admitted without a correlation id.
    pub fn task_id(&self) -> &'a str {
        self.task_id
    }

    /// The handover sequence number.
    pub fn seq(&self) -> u64 {
        self.seq
    }

    /// The tracker-gap-style debt note text for this unit (accepted, flagged,
    /// never backfilled). Formatting only — the writer records it in the
    /// row's notes; this type writes nothing.
    pub fn debt_note(&self) -> String {
        format!(
            "tracker-gap: task admitted without a correlation id; accepted, flagged, \
             never backfilled (N4 D1 legacy rule): {}",
            self.task_id
        )
    }

    /// The legacy handover path, which visibly flags its missing scope:
    /// `<swarm_dir>/handovers/unscoped/<task_id>.<seq>.json`. Emitting this
    /// path must be paired with recording [`debt_note`](Self::debt_note) by
    /// the writer. Formats text only — performs no I/O and creates nothing.
    pub fn unscoped_path(&self, swarm_dir: &str) -> String {
        format!(
            "{}/handovers/{}/{}.{}.json",
            swarm_dir.trim_end_matches('/'),
            UNSCOPED_SEGMENT,
            self.task_id,
            self.seq
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const UUID_A: &str = "74c21365-b306-464b-bed8-4a60f55c495a";
    const UUID_B: &str = "be3738f5-8417-4e71-8dc4-3316ab4c4cd7";

    fn link<'a>(task_id: &'a str, correlation_id: &'a str, seq: u64) -> HandoverLink<'a> {
        HandoverLink::new(
            CorrelationRef::new(task_id, correlation_id).unwrap(),
            task_id,
            seq,
        )
    }

    #[test]
    fn links_are_scoped_by_correlation_path_segment() {
        let a = link("t1", UUID_A, 1);
        let b = link("t1", UUID_B, 1);
        assert_ne!(a.path("/swarm"), b.path("/swarm"));
        assert!(a.path("/swarm").contains(UUID_A));
        assert!(b.path("/swarm").contains(UUID_B));
        assert_eq!(
            a.path("/swarm"),
            format!("/swarm/handovers/{UUID_A}/t1.1.json")
        );
    }

    #[test]
    fn link_for_joins_by_task_id_only() {
        let t1_seq1 = link("t1", UUID_A, 1);
        let t1_seq2 = link("t1", UUID_A, 2);
        let t2_seq1 = link("t2", UUID_B, 1);
        let all = [t1_seq1, t1_seq2, t2_seq1];
        // Same task, both seqs — the correlation segment never filters the match.
        assert_eq!(link_for("t1", &all), vec![t1_seq1, t1_seq2]);
        assert_eq!(link_for("t2", &all), vec![t2_seq1]);
        assert!(link_for("t9", &all).is_empty());
    }

    #[test]
    fn join_key_is_task_id_never_correlation() {
        let l = link("t1", UUID_A, 7);
        assert_eq!(l.join_key(), "t1");
        assert_eq!(l.join_key(), l.task_id());
        assert_ne!(l.join_key(), l.correlation_id());
    }

    #[test]
    fn bare_uuid_needs_no_prefix() {
        // N5 U2: the bare opaque UUID passes exactly as stored — no prefix
        // required, none stripped.
        assert!(is_valid_correlation_id(UUID_A));
        assert!(is_valid_correlation_id(UUID_B));
        assert!(is_valid_correlation_id("abcdef0123456789abcdef0123456789"));
    }

    #[test]
    fn validation_rejects_empty_overlong_and_non_hex() {
        assert!(!is_valid_correlation_id(""));
        assert!(!is_valid_correlation_id(
            &"c".repeat(MAX_CORRELATION_ID_LEN + 1)
        ));
        assert!(!is_valid_correlation_id("not a uuid!"));
        assert!(!is_valid_correlation_id("corr-74c21365")); // letters beyond hex rejected
        assert!(!is_valid_correlation_id(
            "74c21365_b306_464b_bed8_4a60f55c495a"
        ));
    }

    #[test]
    fn legacy_empty_id_is_accepted_but_flagged_never_backfilled() {
        // The U08 record path yields None for the empty id — no link can be built.
        assert!(CorrelationRef::new("t1", "").is_none());
        let legacy = LegacyHandover::new("t1", 1);
        let note = legacy.debt_note();
        assert!(note.contains("t1"));
        assert!(note.contains("never backfilled"));
        // The id-less path flags its missing scope instead of joining one.
        let path = legacy.unscoped_path("/swarm");
        assert_eq!(path, "/swarm/handovers/unscoped/t1.1.json");
        assert!(!path.contains(UUID_A));
    }
}
