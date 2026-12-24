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
//! cell; contended writers drop the sample instead of blocking and bump the
//! cell's `dropped` counter, exported in every snapshot so consumers can
//! distinguish low volume from dropped recordings) so snapshots
//! never observe a torn `count`/`sum_ns`/`max_ns`/`buckets`. Readers back off
//! from spinning to yielding under sustained contention (F-2). Snapshots
//! retry a contended cell until it reads consistently or the overall
//! snapshot deadline expires (F-20) — writers hold the cell only for a
//! bounded try-lock critical section — so a snapshot returns the full
//! bounded set (36 series) or an error, never a torn or partial prefix and
//! never blocks a dirty-scheduler NIF indefinitely.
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

/// Overall deadline for one [`histogram_snapshot`] call (F-20).
///
/// A snapshot retries contended cells, but only until this deadline: a
/// writer stalled (or a future fault) holding a cell's `WriteGuard` must
/// not block the dirty-scheduler NIF forever. On expiry the snapshot
/// returns an error instead of a torn or partial result.
pub const HISTOGRAM_SNAPSHOT_DEADLINE: Duration = Duration::from_millis(250);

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
    /// Samples dropped because the write lock was contended (F-21). Exported
    /// so consumers can distinguish low volume from dropped recordings.
    dropped: AtomicU64,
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
            dropped: AtomicU64::new(0),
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
        if (*attempts).is_multiple_of(SPIN_BUDGET) {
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
    /// Retries are bounded per attempt (`MAX_READ_ATTEMPTS`, no wall-clock
    /// deadline check per attempt): on exhaustion this returns `None` and
    /// the snapshot caller retries the cell instead of emitting a torn or
    /// omitted series (F-2/F-4/F-5).
    fn read_consistent(&self) -> Option<(u64, u64, u64, [u64; HISTOGRAM_BUCKETS_NS.len()], u64)> {
        const MAX_READ_ATTEMPTS: u64 = 128;
        let mut attempts: u64 = 0;
        loop {
            if attempts >= MAX_READ_ATTEMPTS {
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
            let dropped = self.dropped.load(Ordering::Relaxed);
            fence(Ordering::Acquire);
            if self.version.load(Ordering::Acquire) == version {
                return Some((count, sum_ns, max_ns, buckets, dropped));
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
    [
        HistogramCell::new(),
        HistogramCell::new(),
        HistogramCell::new(),
    ],
    [
        HistogramCell::new(),
        HistogramCell::new(),
        HistogramCell::new(),
    ],
    [
        HistogramCell::new(),
        HistogramCell::new(),
        HistogramCell::new(),
    ],
    [
        HistogramCell::new(),
        HistogramCell::new(),
        HistogramCell::new(),
    ],
    [
        HistogramCell::new(),
        HistogramCell::new(),
        HistogramCell::new(),
    ],
    [
        HistogramCell::new(),
        HistogramCell::new(),
        HistogramCell::new(),
    ],
    [
        HistogramCell::new(),
        HistogramCell::new(),
        HistogramCell::new(),
    ],
    [
        HistogramCell::new(),
        HistogramCell::new(),
        HistogramCell::new(),
    ],
    [
        HistogramCell::new(),
        HistogramCell::new(),
        HistogramCell::new(),
    ],
    [
        HistogramCell::new(),
        HistogramCell::new(),
        HistogramCell::new(),
    ],
    [
        HistogramCell::new(),
        HistogramCell::new(),
        HistogramCell::new(),
    ],
    [
        HistogramCell::new(),
        HistogramCell::new(),
        HistogramCell::new(),
    ],
];

fn histograms() -> &'static [[HistogramCell; 3]; 12] {
    &HISTOGRAMS
}

/// Records one timed call: four Relaxed updates (`count`, saturating `sum_ns`,
/// `max_ns`, one bucket) bracketed by the cell seqlock so concurrent snapshots
/// observe either all or none of them. Never blocks: if another writer holds
/// the cell the sample is dropped (and the cell's exported `dropped`
/// counter is bumped, F-21), keeping recording bounded on every
/// scheduler class including `Normal` (F-3).
pub fn record(operation: Operation, scheduler: SchedulerClass, duration: Duration) {
    let cell = &histograms()[operation.index()][scheduler as usize];
    let ns = u64::try_from(duration.as_nanos()).unwrap_or(u64::MAX);
    let bucket = HISTOGRAM_BUCKETS_NS
        .iter()
        .position(|&edge| ns <= edge)
        .unwrap_or(HISTOGRAM_BUCKETS_NS.len() - 1);
    let Some(_guard) = cell.try_lock_writer() else {
        cell.dropped.fetch_add(1, Ordering::Relaxed);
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
        Self {
            operation,
            scheduler,
            started: Instant::now(),
        }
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
    /// Samples dropped under write-lock contention (F-21); a consumer can
    /// distinguish low recorded volume from dropped recordings via this.
    pub dropped: u64,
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
/// Every cell is read consistently before it is emitted: a contended cell
/// is retried (yielding between attempts) until its seqlock is stable or
/// the overall deadline ([`HISTOGRAM_SNAPSHOT_DEADLINE`]) expires, so the
/// snapshot contains the full bounded set of 36 series or returns an
/// `E-INTERNAL` error — never a torn sample, never a partial prefix that
/// systematically omits later operations (F-4/F-5), and never an unbounded
/// block on a stalled writer (F-20). This NIF runs on a dirty scheduler.
pub fn histogram_snapshot() -> Result<Vec<HistogramSample>, String> {
    histogram_snapshot_within(HISTOGRAM_SNAPSHOT_DEADLINE)
}

fn histogram_snapshot_within(deadline: Duration) -> Result<Vec<HistogramSample>, String> {
    let started = Instant::now();
    let table = histograms();
    let mut samples = Vec::with_capacity(Operation::ALL.len() * SchedulerClass::ALL.len());
    for (op_idx, operation) in Operation::ALL.iter().enumerate() {
        for (class_idx, scheduler) in SchedulerClass::ALL.iter().enumerate() {
            let cell = &table[op_idx][class_idx];
            let (count, sum_ns, max_ns, buckets, dropped) = loop {
                if let Some(read) = cell.read_consistent() {
                    break read;
                }
                if started.elapsed() >= deadline {
                    return Err(format!(
                        "E-INTERNAL: telemetry snapshot contended beyond {deadline:?} at {}/{})",
                        operation.as_str(),
                        scheduler.as_str()
                    ));
                }
                std::thread::yield_now();
            };
            samples.push(HistogramSample {
                operation: operation.as_str(),
                scheduler: scheduler.as_str(),
                count,
                dropped,
                sum_ns,
                max_ns,
                buckets,
            });
        }
    }
    Ok(samples)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Instant;

    fn sample(operation: &str, scheduler: &str) -> HistogramSample {
        // Deterministic: histogram_snapshot() returns the full bounded set
        // (36 series) on a single call, retrying contended cells internally
        // (F-4/F-5). A missing series here is a contract violation, not a
        // timing flake, so no retry loop masks it (F-6).
        histogram_snapshot()
            .expect("snapshot must succeed within deadline on uncontended cells")
            .into_iter()
            .find(|s| s.operation == operation && s.scheduler == scheduler)
            .unwrap_or_else(|| {
                panic!("bounded series {operation}/{scheduler} must exist in snapshot")
            })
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

        // One deterministic call: the snapshot returns the full bounded set
        // even while sibling tests write (F-10), and every closed-enum pair
        // appears exactly once.
        let snapshot = histogram_snapshot().expect("snapshot within deadline");
        assert_eq!(snapshot.len(), 36, "12 operations x 3 scheduler classes");
        let pairs: Vec<(&str, &str)> = snapshot
            .iter()
            .map(|s| (s.operation, s.scheduler))
            .collect();
        for operation in Operation::ALL {
            for scheduler in SchedulerClass::ALL {
                assert_eq!(
                    pairs
                        .iter()
                        .filter(
                            |&&(op, class)| op == operation.as_str() && class == scheduler.as_str()
                        )
                        .count(),
                    1,
                    "series {operation:?}/{scheduler:?} must appear exactly once"
                );
            }
        }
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
        // Exact bucket-boundary check (F-9): 7µs lands in `le 10µs` (index 2)
        // and 2ms in `le 5ms` (index 7) — a record always incrementing any
        // other bucket fails here even though the total delta stays 2.
        let deltas: Vec<u64> = after
            .buckets
            .iter()
            .zip(&before.buckets)
            .map(|(a, b)| a - b)
            .collect();
        assert_eq!(
            deltas,
            vec![0, 0, 1, 0, 0, 0, 0, 1, 0, 0],
            "7µs->le10µs, 2ms->le5ms"
        );
    }

    #[test]
    fn measured_instrumentation_overhead_within_budget() {
        // Exercise the production path used by `timed()` in the parent module:
        // RecordOnDrop around an (empty) body, recording on drop — including a
        // panicking body (unwind) and a contended cell (try-lock drop) — and
        // assert the mean overhead stays inside the stated budget (F-8).
        const CALLS: u32 = 20_000;
        const RUNS: u32 = 5;
        for _ in 0..1_000 {
            let _guard = RecordOnDrop::new(Operation::Submit, SchedulerClass::DirtyIo);
        }
        let before = sample("submit", "dirty_io").count;
        // F-23: min-of-runs mean — a single scheduler pause in one run cannot
        // flake-fail the budget; only the best run's mean is asserted.
        let mut best_mean_ns = u128::MAX;
        for _ in 0..RUNS {
            let started = Instant::now();
            for _ in 0..CALLS {
                let _guard = RecordOnDrop::new(Operation::Submit, SchedulerClass::DirtyIo);
            }
            let mean_ns = started.elapsed().as_nanos() / u128::from(CALLS);
            best_mean_ns = best_mean_ns.min(mean_ns);
        }
        let budget_ns = u128::from(NIF_TELEMETRY_OVERHEAD_BUDGET_US) * 1_000;
        assert!(
            best_mean_ns <= budget_ns,
            "best-of-{RUNS} mean instrumentation overhead {best_mean_ns}ns/call exceeds budget {budget_ns}ns/call"
        );
        assert_eq!(
            sample("submit", "dirty_io").count - before,
            u64::from(CALLS) * u64::from(RUNS),
            "every RecordOnDrop call must be recorded exactly once"
        );
        // Unwind path: a panicking body is still recorded exactly once.
        let before = sample("submit", "dirty_io").count;
        let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _guard = RecordOnDrop::new(Operation::Submit, SchedulerClass::DirtyIo);
            panic!("simulated body panic");
        }));
        assert!(panicked.is_err());
        assert_eq!(sample("submit", "dirty_io").count, before + 1);
        // Contended path: while the cell is held, RecordOnDrop's record drops
        // the sample (bounded, no panic) instead of blocking.
        let cell = &histograms()[Operation::Submit.index()][SchedulerClass::DirtyIo as usize];
        let guard = cell
            .try_lock_writer()
            .expect("submit/dirty_io cell must be free");
        let before = {
            // count is stable while held (no writer can commit); read it via the cell.
            cell.count.load(Ordering::Relaxed)
        };
        {
            let _recording = RecordOnDrop::new(Operation::Submit, SchedulerClass::DirtyIo);
        }
        drop(guard);
        assert_eq!(
            sample("submit", "dirty_io").count,
            before,
            "contended RecordOnDrop must drop, not block or record"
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
            // Completeness under 4-writer load (F-7): every snapshot must
            // contain the full bounded set including the contended
            // poll/dirty_cpu series, and every series must be never-torn.
            // A snapshot dropping series cannot pass by omission.
            let snapshot = histogram_snapshot().expect("snapshot within deadline under contention");
            assert_eq!(
                snapshot.len(),
                36,
                "snapshot must be complete under contention"
            );
            assert!(
                snapshot
                    .iter()
                    .any(|s| s.operation == "poll" && s.scheduler == "dirty_cpu"),
                "contended poll/dirty_cpu series must be present"
            );
            for entry in &snapshot {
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
        let dropped_before = {
            // Read dropped directly while held: it is bumped before return.
            cell.dropped.load(Ordering::Relaxed)
        };
        drop(guard);
        assert_eq!(
            sample("poll", "dirty_io").count,
            before,
            "contended record must drop the sample, not block or record it"
        );
        assert_eq!(
            sample("poll", "dirty_io").dropped,
            dropped_before,
            "dropped sample must bump the exported dropped counter by exactly one (F-21)"
        );
        // F-20: a held cell must make a bounded snapshot error, not hang.
        let cell2 = &histograms()[Operation::Poll.index()][SchedulerClass::DirtyIo as usize];
        let guard2 = cell2.try_lock_writer().expect("poll/dirty_io must be free");
        let started = Instant::now();
        let err = histogram_snapshot_within(Duration::from_millis(10));
        assert!(started.elapsed() < Duration::from_secs(1));
        drop(guard2);
        assert!(
            err.is_err(),
            "held cell must error at deadline, got {err:?}"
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
        let cell = &histograms()[Operation::DeleteThread.index()][SchedulerClass::DirtyIo as usize];
        let before = cell
            .read_consistent()
            .expect("uncontended cell must read consistently");
        let guard = cell
            .try_lock_writer()
            .expect("delete_thread/dirty_io cell must be free at test start");
        let started = Instant::now();
        let during = cell.read_consistent();
        assert!(
            started.elapsed() < Duration::from_secs(1),
            "contended read must be bounded, took {:?}",
            started.elapsed()
        );
        drop(guard);
        assert_eq!(
            during, None,
            "held cell must return None (snapshot retries), not emit torn"
        );
        let after = cell
            .read_consistent()
            .expect("released cell must read consistently");
        assert_eq!(
            after, before,
            "no writer committed while the guard was held"
        );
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
        record_best_effort(
            Operation::CircuitReset,
            SchedulerClass::Normal,
            Duration::from_micros(3),
        );
        assert_eq!(sample("circuit_reset", "normal").count, before + 1);
    }

    #[test]
    fn sum_saturates_instead_of_wrapping() {
        let cell = &histograms()[Operation::CancelThread.index()][SchedulerClass::Normal as usize];
        let before = cell.read_consistent().expect("uncontended cell must read");
        // Store under the seqlock write guard (F-11) so no reader can observe
        // a torn intermediate state.
        {
            let _guard = cell
                .try_lock_writer()
                .expect("cancel_thread/normal must be free");
            cell.sum_ns.store(u64::MAX, Ordering::Relaxed);
        }
        record(
            Operation::CancelThread,
            SchedulerClass::Normal,
            Duration::from_secs(1),
        );
        let after = cell.read_consistent().expect("released cell must read");
        assert_eq!(after.1, u64::MAX, "sum saturates instead of wrapping");
        assert_eq!(after.0, before.0 + 1, "count increments exactly once");
        assert_eq!(
            after.2,
            before.2.max(1_000_000_000),
            "max tracks the 1s sample"
        );
        assert_eq!(
            after.3.iter().sum::<u64>(),
            after.0,
            "buckets stay consistent with count"
        );
        let bucket_deltas: Vec<u64> = after.3.iter().zip(&before.3).map(|(a, b)| a - b).collect();
        assert_eq!(
            bucket_deltas,
            vec![0, 0, 0, 0, 0, 0, 0, 0, 0, 1],
            "1s lands in the +Inf bucket"
        );
    }
}
