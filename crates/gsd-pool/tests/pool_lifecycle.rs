//! The pool lifecycle through the public chat facade: spawn a thread, reuse it from the warm pool,
//! then shut the pool down cleanly. After [`gsd_pool::ChatPool::shutdown`] the pool accepts no new
//! work, and the report lists nothing when nothing was queued or in flight.

use std::sync::Arc;
use std::time::Duration;

use gsd_pool::{
    BudgetPort, BudgetRefusal, BudgetReservation, ChatError, ChatPool, ChatRuntimeConfig, Placement,
};
use gsd_proto::gsd::v1::SubagentType;

/// Budget port that accepts every reservation; the lifecycle never reaches a refusal.
struct NoBudget;

impl BudgetPort for NoBudget {
    fn reserve(&self, _reservation: &BudgetReservation) -> Result<(), BudgetRefusal> {
        Ok(())
    }

    fn release(&self, _reservation: &BudgetReservation) -> Result<(), BudgetRefusal> {
        Ok(())
    }
}

fn kind(value: &str) -> SubagentType {
    SubagentType {
        value: value.to_string(),
    }
}

/// One worker, one warm slot, a two-thread cap: the smallest pool the lifecycle needs.
fn config() -> ChatRuntimeConfig {
    ChatRuntimeConfig {
        workers: 1,
        per_thread_queue: 8,
        dedupe_window: 16,
        max_threads: 2,
        warm_pool_size: 1,
        drop_grace_ms: 100,
    }
}

#[tokio::test]
async fn spawn_reuse_and_shutdown_round_trip() {
    let pool = ChatPool::new(config(), Arc::new(NoBudget)).expect("pool starts");

    // Spawn: a caller-supplied id opens live, and a second open of the same id is refused.
    pool.open_thread("t-1", kind("coder"))
        .expect("the thread spawns live");
    match pool.open_thread("t-1", kind("coder")) {
        Err(ChatError::ThreadExists(id)) => assert_eq!(id, "t-1"),
        other => panic!("expected ThreadExists for a live id, got {other:?}"),
    }

    // Reuse: releasing parks the thread in the warm pool, and acquiring pops the same id back.
    let parked = pool.release("t-1").await.expect("an idle thread parks");
    assert_eq!(parked, Placement::Parked);
    let reused = pool
        .acquire(kind("coder"))
        .await
        .expect("a warm thread is reused");
    assert_eq!(
        reused, "t-1",
        "acquire reopens the parked thread under its own id"
    );

    // A thread with no work parks cleanly; shutdown reports nothing queued or in flight.
    let parked = pool
        .release("t-1")
        .await
        .expect("the reused thread parks again");
    assert_eq!(parked, Placement::Parked);

    let report = pool.shutdown(Duration::from_millis(50));
    assert!(
        report.flushed.is_empty() && report.dropped.is_empty() && report.abandoned.is_empty(),
        "an idle pool flushes, drops and abandons nothing: {report:?}"
    );
    assert!(report.cancelled.is_empty());

    // After shutdown the pool accepts no new work.
    assert_eq!(
        pool.acquire(kind("coder")).await,
        Err(ChatError::ShuttingDown)
    );
    assert_eq!(
        pool.open_thread("t-2", kind("coder")),
        Err(ChatError::ShuttingDown)
    );
}

#[tokio::test]
async fn acquire_spawns_a_generated_thread_and_reuses_it_after_a_release() {
    let pool = ChatPool::new(config(), Arc::new(NoBudget)).expect("pool starts");

    // Spawn with a generated id.
    let spawned = pool.acquire(kind("coder")).await.expect("acquire spawns");
    assert!(!spawned.is_empty());

    // Reuse: park, then acquire the same warm thread back.
    assert_eq!(
        pool.release(&spawned).await.expect("the thread parks"),
        Placement::Parked
    );
    let reused = pool
        .acquire(kind("coder"))
        .await
        .expect("the warm thread is reused");
    assert_eq!(reused, spawned);

    // Shutdown with the reused thread idle: clean, and the pool refuses afterwards.
    assert_eq!(
        pool.release(&reused).await.expect("the thread parks again"),
        Placement::Parked
    );
    let report = pool.shutdown(Duration::from_millis(50));
    assert!(report.flushed.is_empty() && report.dropped.is_empty() && report.abandoned.is_empty());
    assert!(pool.release(&reused).await == Err(ChatError::ShuttingDown));
}

#[tokio::test]
async fn a_closed_warm_pool_closes_instead_of_parking_and_shutdown_stays_clean() {
    // warm_pool_size = 0 is refused by config validation, so overflow a one-slot warm pool.
    let pool = ChatPool::new(config(), Arc::new(NoBudget)).expect("pool starts");
    pool.open_thread("t-1", kind("coder")).expect("spawns");
    pool.open_thread("t-2", kind("coder")).expect("spawns");

    // The warm pool holds one thread; the second park finds it full and closes the thread.
    assert_eq!(
        pool.release("t-1").await.expect("the first thread parks"),
        Placement::Parked
    );
    assert_eq!(
        pool.release("t-2")
            .await
            .expect("the second thread is closed"),
        Placement::Closed
    );

    let report = pool.shutdown(Duration::from_millis(50));
    assert!(report.flushed.is_empty() && report.dropped.is_empty() && report.abandoned.is_empty());
}
