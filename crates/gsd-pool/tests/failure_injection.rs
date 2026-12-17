//! Failure-injection harness for the chat worker runtime (Wave 9).
//!
//! Each test drives `ChatPool::with_executor` with an executor (and budget port) that panics,
//! fails, or ignores a cancel token, proving that a fault in one message is contained: the
//! ticket fails with a typed error, the worker is freed, and the pool keeps serving new work.

use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::Duration;

use gsd_pool::{
    BudgetPort, BudgetRefusal, BudgetReservation, ChatError, ChatMessage, ChatPool,
    ChatRuntimeConfig, Completed, Executor, SubmitOutcome, Submitted, Ticket,
};
use gsd_proto::gsd::v1::SubagentType;

struct NoBudget;

impl BudgetPort for NoBudget {
    fn reserve(&self, _reservation: &BudgetReservation) -> Result<(), BudgetRefusal> {
        Ok(())
    }

    fn release(&self, _reservation: &BudgetReservation) -> Result<(), BudgetRefusal> {
        Ok(())
    }
}

fn config(workers: usize) -> ChatRuntimeConfig {
    ChatRuntimeConfig {
        workers,
        per_thread_queue: 8,
        dedupe_window: 16,
        max_threads: 4,
        warm_pool_size: 1,
        drop_grace_ms: 100,
    }
}

fn open(pool: &ChatPool, thread: &str) {
    pool.open_thread(
        thread,
        SubagentType {
            value: "coder".to_string(),
        },
    )
    .expect("thread opens");
}

fn submit(pool: &ChatPool, thread: &str, msg_id: &str, payload: &str) -> Ticket {
    let msg = ChatMessage::new(msg_id, thread, "sess", payload.as_bytes().to_vec());
    let submitted: Submitted = pool.submit(msg).expect("message accepted");
    assert!(
        matches!(submitted.outcome, SubmitOutcome::Enqueued { .. }),
        "expected Enqueued, got {:?}",
        submitted.outcome
    );
    submitted.ticket.expect("enqueued message has a ticket")
}

fn settle(ticket: &Ticket) -> Completed {
    ticket
        .wait(Duration::from_secs(5))
        .expect("ticket settles before timeout")
}

#[test]
fn executor_panic_fails_message_as_internal_and_pool_recovers() {
    let executor: Executor = Arc::new(|msg, _cancel| {
        if msg.msg_id == "boom" {
            panic!("executor exploded");
        }
        Ok(msg.payload.clone())
    });
    let pool =
        ChatPool::with_executor(config(1), Arc::new(NoBudget), executor).expect("pool starts");
    open(&pool, "t1");

    let boom = submit(&pool, "t1", "boom", "x");
    match settle(&boom) {
        Completed::Failed(err) => {
            let text = err.to_string();
            assert!(text.contains("chat executor failed"), "{text}");
            assert!(text.contains("executor exploded"), "{text}");
            assert!(matches!(err, ChatError::Panicked(_)), "{err:?}");
        }
        other => panic!("expected a typed failure, got {other:?}"),
    }

    let ok = submit(&pool, "t1", "ok", "alive");
    assert_eq!(settle(&ok), Completed::Ok(b"alive".to_vec()));
    let report = pool.shutdown(Duration::from_secs(2));
    assert!(report.flushed.is_empty(), "{report:?}");
}

struct PanicOnceBudget {
    calls: AtomicUsize,
}

impl BudgetPort for PanicOnceBudget {
    fn reserve(&self, _reservation: &BudgetReservation) -> Result<(), BudgetRefusal> {
        if self.calls.fetch_add(1, Ordering::SeqCst) == 0 {
            panic!("budget port exploded");
        }
        Ok(())
    }

    fn release(&self, _reservation: &BudgetReservation) -> Result<(), BudgetRefusal> {
        Ok(())
    }
}

#[test]
fn budget_port_panic_is_typed_failure_and_pool_recovers() {
    let executor: Executor = Arc::new(|msg, _cancel| Ok(msg.payload.clone()));
    let budget = Arc::new(PanicOnceBudget {
        calls: AtomicUsize::new(0),
    });
    let pool = ChatPool::with_executor(config(1), budget, executor).expect("pool starts");
    open(&pool, "t1");

    let first = submit(&pool, "t1", "m1", "first");
    match settle(&first) {
        Completed::Failed(ChatError::Governor(msg)) => {
            assert!(msg.contains("budget port exploded"), "{msg}");
        }
        other => panic!("expected Governor failure, got {other:?}"),
    }

    let second = submit(&pool, "t1", "m2", "second");
    assert_eq!(settle(&second), Completed::Ok(b"second".to_vec()));
    let _ = pool.shutdown(Duration::from_secs(2));
}

#[test]
fn interpreter_kill_simulation_recovers_idle_state() {
    let killed = Arc::new(AtomicBool::new(false));
    let flag = Arc::clone(&killed);
    let executor: Executor = Arc::new(move |msg, _cancel| {
        if !flag.swap(true, Ordering::SeqCst) {
            // Simulates a child interpreter dying mid-call.
            return Err("python interpreter killed".to_string());
        }
        Ok(msg.payload.clone())
    });
    let pool =
        ChatPool::with_executor(config(1), Arc::new(NoBudget), executor).expect("pool starts");
    open(&pool, "t1");

    let dead = submit(&pool, "t1", "m1", "x");
    match settle(&dead) {
        Completed::Failed(ChatError::Panicked(msg)) => {
            assert!(msg.contains("python interpreter killed"), "{msg}");
        }
        other => panic!("expected Panicked failure, got {other:?}"),
    }

    open(&pool, "t2");
    let next = submit(&pool, "t2", "m2", "after-kill");
    assert_eq!(settle(&next), Completed::Ok(b"after-kill".to_vec()));

    let report = pool.shutdown(Duration::from_secs(2));
    assert!(report.flushed.is_empty(), "{report:?}");

    // A fresh pool (clean restart) works normally.
    let executor: Executor = Arc::new(|msg, _cancel| Ok(msg.payload.clone()));
    let fresh =
        ChatPool::with_executor(config(1), Arc::new(NoBudget), executor).expect("pool starts");
    open(&fresh, "t1");
    let ok = submit(&fresh, "t1", "m1", "fresh");
    assert_eq!(settle(&ok), Completed::Ok(b"fresh".to_vec()));
    let _ = fresh.shutdown(Duration::from_secs(2));
}

#[test]
fn cancelled_executor_frees_worker() {
    let started = Arc::new(AtomicBool::new(false));
    let flag = Arc::clone(&started);
    let executor: Executor = Arc::new(move |msg, cancel| {
        if msg.msg_id == "slow" {
            flag.store(true, Ordering::SeqCst);
            while !cancel.is_cancelled() {
                thread::sleep(Duration::from_millis(5));
            }
            return Err("cancelled".to_string());
        }
        Ok(msg.payload.clone())
    });
    let pool =
        ChatPool::with_executor(config(1), Arc::new(NoBudget), executor).expect("pool starts");
    open(&pool, "t1");

    let slow = submit(&pool, "t1", "slow", "x");
    let deadline = std::time::Instant::now() + Duration::from_secs(2);
    while !started.load(Ordering::SeqCst) && std::time::Instant::now() < deadline {
        thread::sleep(Duration::from_millis(5));
    }
    assert!(started.load(Ordering::SeqCst), "executor never started");
    let report = pool.cancel_thread("t1").expect("cancel succeeds");
    assert_eq!(report.signalled.len(), 1, "{report:?}");
    match settle(&slow) {
        Completed::Cancelled => {}
        other => panic!("expected Cancelled, got {other:?}"),
    }

    open(&pool, "t2");
    let ok = submit(&pool, "t2", "after", "payload");
    assert_eq!(settle(&ok), Completed::Ok(b"payload".to_vec()));
    let _ = pool.shutdown(Duration::from_secs(2));
}
