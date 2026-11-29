//! Deterministic-clock coverage: `SimClock` advanced in fixed steps must stay
//! monotonic and land on exact readings at the sampled points, so simulation
//! and replay stay reproducible. No new clock abstraction is introduced; the
//! tests drive the crate's own `Clock` trait over `SimClock`.

use gsd_runtime::clock::{Clock, SimClock};
use std::time::{Duration, UNIX_EPOCH};

/// One fixed step of virtual time: 10ms = 10_000_000 nanoseconds.
const STEP: Duration = Duration::from_millis(10);
const STEP_NANOS: u64 = 10_000_000;

#[test]
fn fixed_step_advancement_is_monotonic_with_exact_samples() {
    let sim = SimClock::new();
    sim.set_sim_mode(true);
    // Reads go through the crate's Clock abstraction; only the fixed-step
    // driver stays on the concrete SimClock, whose advance() is inherent.
    let clock: &dyn Clock = &sim;

    let mut previous = clock.now_nanos();
    assert_eq!(previous, 0, "a fresh SimClock starts at virtual zero");

    for step in 1..=100u32 {
        sim.advance(STEP);
        let current = clock.now_nanos();
        assert!(
            current > previous,
            "virtual time regressed at step {step}: {current} <= {previous}"
        );
        if step % 25 == 0 {
            assert_eq!(
                current,
                u64::from(step) * STEP_NANOS,
                "exact reading after {step} fixed steps"
            );
        }
        previous = current;
    }

    assert_eq!(
        clock.now_nanos(),
        100 * STEP_NANOS,
        "100 fixed steps land on the exact total"
    );
}

#[test]
fn sim_mode_system_time_tracks_virtual_time() {
    let sim = SimClock::new();
    sim.set_sim_mode(true);
    let clock: &dyn Clock = &sim;

    for _ in 0..10 {
        sim.advance(STEP);
    }

    let system = clock.now_system();
    let since_epoch = system
        .duration_since(UNIX_EPOCH)
        .expect("virtual time is after the epoch");
    assert_eq!(
        since_epoch,
        Duration::from_millis(100),
        "now_system maps virtual time onto UNIX_EPOCH + virtual nanoseconds"
    );
}
