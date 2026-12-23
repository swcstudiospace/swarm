//! Bounded-cardinality latency histograms for the Rustler edge (U14).
//!
//! Every NIF entry point in the parent module runs its body through `timed`, which
//! times the existing `gsd_nif_core::tagged` call with [`std::time::Instant`] and
//! records the duration into the cell for its `(operation, scheduler)` pair.
//!
//! Cardinality is bounded by construction: both labels come from closed enums —
//! [`Operation`] (the 12 existing entry-point names) × [`SchedulerClass`] (the
//! HITL-02 classification: `normal` / `dirty_cpu` / `dirty_io`) — so there are at
//! most 36 series, and no caller-derived string ever becomes a label. Buckets are
//! the fixed [`HISTOGRAM_BUCKETS_NS`] edges (last = +Inf overflow).
//!
//! This module is deliberately self-contained (std only, no crate imports) so its
//! in-module tests also build standalone with `rustc --test`. The storage pattern
//! mirrors `gsd-server`'s `Metrics` (Relaxed `AtomicU64` counters), guarded per
//! cell by a seqlock (with a try-acquire write lock serialising writers on the same
//! cell; contended writers drop the sample instead of blocking) so snapshots
//! never observe a torn `count`/`sum_ns`/`max_ns`/`buckets`. Readers back off
//! from spinning to yielding under sustained contention (F-2); a cell that
//! cannot be read consistently within the bounded snapshot budget is dropped
//! from the snapshot rather than emitted torn (F-2/F-3).
//!
//! Recording is best-effort and off the result path (F-4/F-5/F-6): the table
//! is const-initialised (no `LazyLock` first-use init that could block a
//! `Normal`-scheduler caller or poison later calls), [`record_best_effort`]
//! swallows any recording panic, and [`RecordOnDrop`] records on both the
//! return and unwind paths so panicking bodies are not excluded.

use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{fence, AtomicBool, AtomicU64, Ordering};
use std::time::{Duration, Instant};

/// Mean instrumentation-overhead budget per timed call, in microseconds.
///
/// PROPOSED-FOR-HITL (U14): no pre-existing NIF latency/overhead budget constant
/// or doc exists in this repo (nearest thresholds: the Elixir lifecycle's 5s call
/// timeout and the 100ms `drop_grace_ms`). Two `Instant::now()` reads plus four
/// Relaxed atomic updates under a per-cell seqlock are sub-microsecond class, so
/// 10µs leaves >10× headroom while staying far below every operational
/// threshold; HITL may ratify/tighten.
pub const NIF_TELEMETRY_OVERHEAD_BUDGET_US: u64 = 10;

/// Fixed `le` histogram bucket edges in nanoseconds; the last edge is +Inf.
pub const HISTOGRAM_BUCKETS_NS: [u64; 10] = [
    1_000,      // 1µs
    5_000,      // 5µs
    10_000,     // 10µs
    50_000,     // 50µs
    100_000,    // 100µs
    500_000,    // 500µs
    1_000_000,  // 1ms
    5_000_000,  // 5ms
    10_000_000, // 10ms
    u64::MAX,   // +Inf
];

/// Scheduler class of a NIF entry point (HITL-02 v2.6 classification).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SchedulerClass {
    Normal,
    DirtyCpu,
    DirtyIo,
}

impl SchedulerClass {
    /// Every scheduler class, in index order.
    pub const ALL: [SchedulerClass; 3] = [
        SchedulerClass::Normal,
        SchedulerClass::DirtyCpu,
        SchedulerClass::DirtyIo,
    ];

    /// Bounded label for this class (`normal` / `dirty_cpu` / `dirty_io`).
    pub fn as_str(self) -> &'static str {
        match self {
            SchedulerClass::Normal => "normal",
            SchedulerClass::DirtyCpu => "dirty_cpu",
            SchedulerClass::DirtyIo => "dirty_io",
        }
    }
}

/// One NIF entry point — the complete, closed operation label set.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Operation {
    Start,
    Version,
    ListProjects,
    ProjectSummary,
    OpenThread,
    Submit,
    Poll,
    CancelThread,
    DeleteThread,
    CircuitStatus,
    CircuitReset,
    RemoveProject,
}

impl Operation {
    /// Every operation, in index order.
    pub const ALL: [Operation; 12] = [
        Operation::Start,
        Operation::Version,
        Operation::ListProjects,
        Operation::ProjectSummary,
        Operation::OpenThread,
        Operation::Submit,
        Operation::Poll,
        Operation::CancelThread,
        Operation::DeleteThread,
        Operation::CircuitStatus,
        Operation::CircuitReset,
        Operation::RemoveProject,
    ];

    /// Bounded label: the existing entry-point function name.
    pub fn as_str(self) -> &'static str {
        match self {
            Operation::Start => "start",
            Operation::Version => "version",
            Operation::ListProjects => "list_projects",
            Operation::ProjectSummary => "project_summary",
            Operation::OpenThread => "open_thread",
            Operation::Submit => "submit",
            Operation::Poll => "poll",
            Operation::CancelThread => "cancel_thread",
            Operation::DeleteThread => "delete_thread",
            Operation::CircuitStatus => "circuit_status",
            Operation::CircuitReset => "circuit_reset",
            Operation::RemoveProject => "remove_project",
        }
    }

    fn index(self) -> usize {
        self as usize
    }
}

/// One histogram cell: monotonic counters for a single `(operation, scheduler)` pair.
struct HistogramCell {
    /// Seqlock version: even = stable, odd = a writer is mid-update.
    version: AtomicU64,
    /// Serialises writers on this cell so the seqlock's odd/even bracketing
    /// cannot interleave between two concurrent `record` calls.
    write_lock: AtomicBool,
    count: AtomicU64,
    sum_ns: AtomicU64,
    max_ns: AtomicU64,
    buckets: [AtomicU64; HISTOGRAM_BUCKETS_NS.len()],
}

/// Held for the duration of one `record` update; on drop (including unwind)
/// it bumps `version` back to even and releases the write spinlock.
struct WriteGuard<'a>(&'a HistogramCell);

impl Drop for WriteGuard<'_> {
    fn drop(&mut self) {
        self.0.version.fetch_add(1, Ordering::AcqRel);
        self.0.write_lock.store(false, Ordering::Release);
    }
}

impl HistogramCell {
    const fn new() -> Self {
        Self {
            version: AtomicU64::new(0),
            write_lock: AtomicBool::new(false),
            count: AtomicU64::new(0),
            sum_ns: AtomicU64::new(0),
            max_ns: AtomicU64::new(0),
            buckets: [
                AtomicU64::new(0),
                AtomicU64::new(0),
                AtomicU64::new(0),
                AtomicU64::new(0),
                AtomicU64::new(0),
                AtomicU64::new(0),
                AtomicU64::new(0),
                AtomicU64::new(0),
                AtomicU64::new(0),
                AtomicU64::new(0),
            ],
        }
    }

    /// Attempts to acquire the write lock without blocking and, on success,
    /// marks `version` odd (write in progress). Returns `None` under
    /// contention so callers drop the sample instead of spinning: recording
    /// must stay bounded on every scheduler class, including `Normal`, where
    /// an unbounded spin would block a BEAM scheduler thread (F-3).
    fn try_lock_writer(&self) -> Option<WriteGuard<'_>> {
        self.write_lock
            .compare_exchange(false, true, Ordering::Acquire, Ordering::Relaxed)
            .ok()?;
        self.version.fetch_add(1, Ordering::AcqRel);
        Some(WriteGuard(self))
    }

    /// Reader backoff: spin briefly, then yield the thread so a continuously
    /// written cell cannot livelock a busy-spinning snapshot (F-2).
    fn backoff(attempts: &mut u64) {
        const SPIN_BUDGET: u64 = 64;
        *attempts = attempts.wrapping_add(1);
        if *attempts % SPIN_BUDGET == 0 {
            std::thread::yield_now();
        } else {
            std::hint::spin_loop();
        }
    }

    /// Saturating `sum_ns += ns`: clamps at `u64::MAX` instead of wrapping.
    fn add_sum_saturating(&self, ns: u64) {
        let mut current = self.sum_ns.load(Ordering::Relaxed);
        loop {
            let next = current.saturating_add(ns);
            if next == current {
                return;
            }
            match self.sum_ns.compare_exchange_weak(
                current,
                next,
                Ordering::Relaxed,
                Ordering::Relaxed,
            ) {
                Ok(_) => return,
                Err(actual) => current = actual,
            }
        }
    }

    /// Seqlock read: retries until `version` is even and unchanged across the
    /// read, so the returned counters are a consistent point-in-time sample.
    /// Retries are bounded per cell (`MAX_READ_ATTEMPTS`) and by the caller's
    /// overall `deadline` (F-3): on exhaustion this returns `None` and the
    /// caller drops the series instead of emitting a torn sample (F-2).
    fn read_consistent(
        &self,
        deadline: Instant,
    ) -> Option<(u64, u64, u64, [u64; HISTOGRAM_BUCKETS_NS.len()])> {
        const MAX_READ_ATTEMPTS: u64 = 128;
        let mut attempts: u64 = 0;
        loop {
            if attempts >= MAX_READ_ATTEMPTS || Instant::now() >= deadline {
                return None;
            }
            let version = self.version.load(Ordering::Acquire);
            if version % 2 == 1 {
                Self::backoff(&mut attempts);
                continue;
            }
            fence(Ordering::Acquire);
            let count = self.count.load(Ordering::Relaxed);
            let sum_ns = self.sum_ns.load(Ordering::Relaxed);
            let max_ns = self.max_ns.load(Ordering::Relaxed);
            let buckets = std::array::from_fn(|i| self.buckets[i].load(Ordering::Relaxed));
            fence(Ordering::Acquire);
            if self.version.load(Ordering::Acquire) == version {
                return Some((count, sum_ns, max_ns, buckets));
            }
            Self::backoff(&mut attempts);
        }
    }
}

/// All cells, indexed `[operation][scheduler]`.
///
/// Const-initialised (F-5) rather than built lazily on first use: no
/// one-time initialisation runs on any caller thread, so a cold-start
/// `Normal`-scheduler call (e.g. `version`) can never block waiting for
/// another thread to build the table, and a hypothetical init panic can
/// never poison every later recording (F-4).
static HISTOGRAMS: [[HistogramCell; 3]; 12] = [
    [HistogramCell::new(), HistogramCell::new(), HistogramCell::new()],
    [HistogramCell::new(), HistogramCell::new(), HistogramCell::new()],
    [HistogramCell::new(), HistogramCell::new(), HistogramCell::new()],
    [HistogramCell::new(), HistogramCell::new(), HistogramCell::new()],
    [HistogramCell::new(), HistogramCell::new(), HistogramCell::new()],
    [HistogramCell::new(), HistogramCell::new(), HistogramCell::new()],
    [HistogramCell::new(), HistogramCell::new(), HistogramCell::new()],
    [HistogramCell::new(), HistogramCell::new(), HistogramCell::new()],
    [HistogramCell::new(), HistogramCell::new(), HistogramCell::new()],
    [HistogramCell::new(), HistogramCell::new(), HistogramCell::new()],
    [HistogramCell::new(), HistogramCell::new(), HistogramCell::new()],
    [HistogramCell::new(), HistogramCell::new(), HistogramCell::new()],
];

fn histograms() -> &'static [[HistogramCell; 3]; 12] {
    &HISTOGRAMS
}

/// Records one timed call: four Relaxed updates (`count`, saturating `sum_ns`,
/// `max_ns`, one bucket) bracketed by the cell seqlock so concurrent snapshots
/// observe either all or none of them. Never blocks: if another writer holds
/// the cell the sample is dropped, keeping recording bounded on every
/// scheduler class including `Normal` (F-3).
pub fn record(operation: Operation, scheduler: SchedulerClass, duration: Duration) {
    let cell = &histograms()[operation.index()][scheduler as usize];
    let ns = u64::try_from(duration.as_nanos()).unwrap_or(u64::MAX);
    let bucket = HISTOGRAM_BUCKETS_NS
        .iter()
        .position(|&edge| ns <= edge)
        .unwrap_or(HISTOGRAM_BUCKETS_NS.len() - 1);
    let Some(_guard) = cell.try_lock_writer() else {
        return;
    };
    cell.count.fetch_add(1, Ordering::Relaxed);
    cell.add_sum_saturating(ns);
    cell.max_ns.fetch_max(ns, Ordering::Relaxed);
    cell.buckets[bucket].fetch_add(1, Ordering::Relaxed);
}

/// Best-effort [`record`]: any panic (allocation failure, poisoned state in
/// a future storage change) is caught and dropped (F-4) so a telemetry
/// fault can never convert a successful operation — whose side effects may
/// already be committed — into `E-INTERNAL`, nor recur on later calls.
pub fn record_best_effort(operation: Operation, scheduler: SchedulerClass, duration: Duration) {
    let _ = catch_unwind(AssertUnwindSafe(|| record(operation, scheduler, duration)));
}

/// Drop guard that records exactly once when it goes out of scope —
/// including while unwinding from a panicking body (F-6), so panic /
/// `E-INTERNAL` latencies are counted like any other call. Its `Drop`
/// only calls [`record_best_effort`], so dropping during unwind cannot
/// itself panic (which would abort).
pub struct RecordOnDrop {
    operation: Operation,
    scheduler: SchedulerClass,
    started: Instant,
}

impl RecordOnDrop {
    pub fn new(operation: Operation, scheduler: SchedulerClass) -> Self {
        Self { operation, scheduler, started: Instant::now() }
    }
}

impl Drop for RecordOnDrop {
    fn drop(&mut self) {
        record_best_effort(self.operation, self.scheduler, self.started.elapsed());
    }
}

/// A point-in-time read of one bounded series.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HistogramSample {
    /// Operation label (one of [`Operation::ALL`] names).
    pub operation: &'static str,
    /// Scheduler-class label (`normal` / `dirty_cpu` / `dirty_io`).
    pub scheduler: &'static str,
    /// Total recorded calls.
    pub count: u64,
    /// Sum of recorded durations, in nanoseconds; saturates at `u64::MAX`.
    pub sum_ns: u64,
    /// Maximum recorded duration, in nanoseconds.
    pub max_ns: u64,
    /// Per-bucket counts aligned with [`HISTOGRAM_BUCKETS_NS`] (`le`, last = +Inf).
    pub buckets: [u64; HISTOGRAM_BUCKETS_NS.len()],
}

/// Returns every series (at most 36) with its bounded labels and counters.
///
/// Production caller: the `telemetry_snapshot` NIF in the parent module
/// serialises this snapshot to JSON for the Elixir `:telemetry` sink. Labels
/// are already the closed enum strings, ready to map onto an external
/// telemetry sink without any further sanitisation.
///
/// The whole snapshot runs under one overall deadline
/// (`SNAPSHOT_READ_BUDGET`, F-3) so a DirtyCpu caller is never pinned by a
/// per-cell retry loop across all 36 cells. A cell that cannot be read
/// consistently before the deadline / per-cell attempt bound is omitted
/// from the result (F-2) — returned samples are always never-torn, so the
/// result may contain fewer than 36 series under sustained contention.
pub fn histogram_snapshot() -> Vec<HistogramSample> {
    const SNAPSHOT_READ_BUDGET: Duration = Duration::from_millis(1);
    let deadline = Instant::now() + SNAPSHOT_READ_BUDGET;
    let table = histograms();
    let mut samples = Vec::with_capacity(Operation::ALL.len() * SchedulerClass::ALL.len());
    for (op_idx, operation) in Operation::ALL.iter().enumerate() {
        for (class_idx, scheduler) in SchedulerClass::ALL.iter().enumerate() {
            if Instant::now() >= deadline {
                return samples;
            }
            let cell = &table[op_idx][class_idx];
            let Some((count, sum_ns, max_ns, buckets)) = cell.read_consistent(deadline) else {
                continue;
            };
            samples.push(HistogramSample {
                operation: operation.as_str(),
                scheduler: scheduler.as_str(),
                count,
                sum_ns,
                max_ns,
                buckets,
            });
        }
    }
    samples
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Instant;

    fn sample(operation: &str, scheduler: &str) -> HistogramSample {
        // histogram_snapshot() may drop a contended series or return early
        // at its 1ms deadline (F-2/F-3); retry briefly so callers assert
        // histogram invariants on a complete snapshot instead of panicking
        // spuriously on a loaded runner.
        for _ in 0..2_000 {
            if let Some(found) = histogram_snapshot()
                .into_iter()
                .find(|s| s.operation == operation && s.scheduler == scheduler)
            {
                return found;
            }
            std::thread::sleep(Duration::from_millis(1));
        }
        panic!("bounded series {operation}/{scheduler} must exist in snapshot")
    }

    #[test]
    fn label_cardinality_is_bounded_by_closed_enums() {
        assert_eq!(Operation::ALL.len(), 12);
        assert_eq!(SchedulerClass::ALL.len(), 3);
        // Bucket edges strictly increasing, last is +Inf overflow.
        for pair in HISTOGRAM_BUCKETS_NS.windows(2) {
            assert!(pair[0] < pair[1], "bucket edges must increase: {pair:?}");
        }
        assert_eq!(*HISTOGRAM_BUCKETS_NS.last().expect("non-empty"), u64::MAX);

        // Series under sustained contention may be dropped from a snapshot
        // (F-2/F-3); retry briefly so this asserts the full bounded set once
        // concurrent writers in sibling tests have quiesced.
        let mut snapshot = histogram_snapshot();
        for _ in 0..2_000 {
            if snapshot.len() == 36 {
                break;
            }
            std::thread::sleep(Duration::from_millis(1));
            snapshot = histogram_snapshot();
        }
        assert_eq!(snapshot.len(), 36, "12 operations x 3 scheduler classes");
        let operations: Vec<&str> = Operation::ALL.iter().map(|op| op.as_str()).collect();
        let classes: Vec<&str> = SchedulerClass::ALL.iter().map(|c| c.as_str()).collect();
        for entry in &snapshot {
            assert!(
                operations.contains(&entry.operation),
                "free-form operation label: {}",
                entry.operation
            );
            assert!(
                classes.contains(&entry.scheduler),
                "free-form scheduler label: {}",
                entry.scheduler
            );
            assert_eq!(entry.buckets.len(), HISTOGRAM_BUCKETS_NS.len());
            // Bucket counts always sum to the recorded count.
            assert_eq!(entry.buckets.iter().sum::<u64>(), entry.count);
        }
    }

    #[test]
    fn record_and_snapshot_consistent() {
        let before = sample("version", "normal");
        record(
            Operation::Version,
            SchedulerClass::Normal,
            Duration::from_micros(7),
        );
        record(
            Operation::Version,
            SchedulerClass::Normal,
            Duration::from_millis(2),
        );
        let after = sample("version", "normal");
        assert_eq!(after.count - before.count, 2);
        assert_eq!(after.sum_ns - before.sum_ns, 7_000 + 2_000_000);
        assert!(after.max_ns >= 2_000_000);
        let bucket_delta: u64 = after
            .buckets
            .iter()
            .zip(&before.buckets)
            .map(|(a, b)| a - b)
            .sum();
        assert_eq!(bucket_delta, 2, "each record lands in exactly one bucket");
    }

    #[test]
    fn measured_instrumentation_overhead_within_budget() {
        // Repeatedly time an empty body exactly as `timed` does in the parent
        // module (Instant around the body, then record) and assert the mean
        // instrumentation overhead stays inside the stated budget.
        const CALLS: u32 = 20_000;
        for _ in 0..1_000 {
            let started = Instant::now();
            record(
                Operation::Submit,
                SchedulerClass::DirtyIo,
                started.elapsed(),
            );
        }
        let before = sample("submit", "dirty_io").count;
        let started = Instant::now();
        for _ in 0..CALLS {
            let call_started = Instant::now();
            record(
                Operation::Submit,
                SchedulerClass::DirtyIo,
                call_started.elapsed(),
            );
        }
        let total = started.elapsed();
        let mean_ns = total.as_nanos() / u128::from(CALLS);
        let budget_ns = u128::from(NIF_TELEMETRY_OVERHEAD_BUDGET_US) * 1_000;
        assert!(
            mean_ns <= budget_ns,
            "mean instrumentation overhead {mean_ns}ns/call exceeds budget {budget_ns}ns/call"
        );
        assert_eq!(
            sample("submit", "dirty_io").count - before,
            u64::from(CALLS),
            "every timed call must be recorded exactly once"
        );
    }

    #[test]
    fn concurrent_snapshot_never_torn() {
        use std::sync::atomic::AtomicBool;
        use std::sync::Arc;
        let stop = Arc::new(AtomicBool::new(false));
        let writers: Vec<_> = (0..4)
            .map(|_| {
                let stop = Arc::clone(&stop);
                std::thread::spawn(move || {
                    while !stop.load(Ordering::Relaxed) {
                        record(
                            Operation::Poll,
                            SchedulerClass::DirtyCpu,
                            Duration::from_micros(1),
                        );
                    }
                })
            })
            .collect();
        for _ in 0..1_000 {
            // Every returned series must be never-torn; a contended series
            // may be omitted from a snapshot instead (F-2/F-3).
            for entry in histogram_snapshot() {
                assert_eq!(
                    entry.buckets.iter().sum::<u64>(),
                    entry.count,
                    "torn snapshot: buckets={:?} count={}",
                    entry.buckets,
                    entry.count
                );
            }
        }
        stop.store(true, Ordering::Relaxed);
        for writer in writers {
            writer.join().expect("writer thread must not panic");
        }
        let _ = sample("poll", "dirty_cpu");
    }

    #[test]
    fn record_drops_instead_of_blocking_under_contention() {
        // F-3 regression: while a writer holds the cell, record() must drop
        // the sample and return immediately, never spin on the lock.
        let cell = &histograms()[Operation::Poll.index()][SchedulerClass::DirtyIo as usize];
        let before = sample("poll", "dirty_io").count;
        let guard = cell
            .try_lock_writer()
            .expect("poll/dirty_io cell must be free at test start");
        record(
            Operation::Poll,
            SchedulerClass::DirtyIo,
            Duration::from_micros(1),
        );
        drop(guard);
        assert_eq!(
            sample("poll", "dirty_io").count,
            before,
            "contended record must drop the sample, not block or record it"
        );
        record(
            Operation::Poll,
            SchedulerClass::DirtyIo,
            Duration::from_micros(1),
        );
        assert_eq!(sample("poll", "dirty_io").count, before + 1);
    }

    #[test]
    fn read_consistent_bounded_under_held_write_lock() {
        // F-2/F-3 regression: while a writer holds the cell (version odd
        // forever), read_consistent must promptly return None (the series
        // is dropped) instead of spinning indefinitely or emitting a torn
        // best-effort sample; after release it reads consistently again.
        let cell =
            &histograms()[Operation::DeleteThread.index()][SchedulerClass::DirtyIo as usize];
        let deadline = || Instant::now() + Duration::from_secs(1);
        let before = cell
            .read_consistent(deadline())
            .expect("uncontended cell must read consistently");
        let guard = cell
            .try_lock_writer()
            .expect("delete_thread/dirty_io cell must be free at test start");
        let started = Instant::now();
        let during = cell.read_consistent(deadline());
        assert!(
            started.elapsed() < Duration::from_secs(1),
            "contended read must be bounded, took {:?}",
            started.elapsed()
        );
        drop(guard);
        assert_eq!(during, None, "held cell must drop the series, not emit torn");
        let after = cell
            .read_consistent(deadline())
            .expect("released cell must read consistently");
        assert_eq!(after, before, "no writer committed while the guard was held");
        assert_eq!(after.3.iter().sum::<u64>(), after.0);
    }

    #[test]
    fn drop_guard_records_on_unwind_and_best_effort_records() {
        // F-6: a panicking body is recorded (guard drops during unwind);
        // F-4: record_best_effort records on the normal path without panicking.
        let before = sample("circuit_status", "dirty_io").count;
        let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _guard = RecordOnDrop::new(Operation::CircuitStatus, SchedulerClass::DirtyIo);
            panic!("simulated body panic");
        }));
        assert!(panicked.is_err());
        assert_eq!(sample("circuit_status", "dirty_io").count, before + 1);
        let before = sample("circuit_reset", "normal").count;
        record_best_effort(Operation::CircuitReset, SchedulerClass::Normal, Duration::from_micros(3));
        assert_eq!(sample("circuit_reset", "normal").count, before + 1);
    }

    #[test]
    fn sum_saturates_instead_of_wrapping() {
        let cell =
            &histograms()[Operation::CancelThread.index()][SchedulerClass::Normal as usize];
        cell.sum_ns.store(u64::MAX, Ordering::Relaxed);
        record(
            Operation::CancelThread,
            SchedulerClass::Normal,
            Duration::from_secs(1),
        );
        assert_eq!(sample("cancel_thread", "normal").sum_ns, u64::MAX);
    }
}
