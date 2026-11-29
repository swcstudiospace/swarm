//! Limit-exceeded parity with the crate's own error-code mapping (R14, SPE-39176).
//!
//! The R14 plan line expected a runtime limit refusal to map to `E-INPUT`. Reading the crate's
//! limits code (`wasmtime_limits.rs`, the D-P5-12 trap-class mapping) before writing these tests
//! shows `E-INPUT` is reserved for *invalid limit values* (`Limits::validate` /
//! [`gsd_sandbox::LimitsError`]); a limit *exceeded at run time* is classified by
//! `wasmtime_limits::classify` as:
//!
//! * fuel exhausted with no epoch deadline configured → `E-INTERNAL`;
//! * fuel exhausted with a deadline configured → `E-TIMEOUT` (an exhausted call reads the same as
//!   a timed-out one to the caller);
//! * the epoch deadline reached → `E-TIMEOUT`;
//! * a memory growth past the cap → `E-CAPACITY` (the refused growth traps with `CapacityRefused`,
//!   so a guest cannot ignore it the way it could ignore `memory.grow` returning -1).
//!
//! These tests drive the real embedded guest through the public boundary ([`GuestLoader`] and
//! [`gsd_sandbox::GuestInstance::invoke`]) and pin exactly that mapping. The epoch deadline itself
//! is not re-driven on the real guest here: a call that finishes before the next free-running
//! epoch tick (every 500 ms) would succeed and make the assertion timing-dependent, and the
//! deterministic epoch coverage lives in `wasmtime_limits.rs`
//! (`epoch_deadline_maps_to_timeout`, `ticker_stops_a_spinning_guest_at_its_deadline`). The
//! CI-named contract test (`guest_imports.rs`) is untouched.

use std::time::Duration;

use gsd_failure::ErrorCode;
use gsd_sandbox::wasmtime_limits::deadline_ticks_for;
use gsd_sandbox::wasmtime_module_build::{describe, MODULE_NAME};
use gsd_sandbox::{GuestInvokeError, GuestLoader, Limits, LoadedGuest};

const GUEST: &[u8] = include_bytes!(env!("GSD_GUEST_WASM"));
const SEMVER: &str = "0.1.0";

/// The production memory cap the read-route budget also measures under.
const MEMORY_BYTES: usize = 8 * 1024 * 1024;

/// One `list` request, the smallest the read route answers.
const LIST_REQUEST: &str = r#"{"mode":"list","agent":"A01","script":"orch_status","correlation":null,"db_path":"/x/tasks.db","swarm_dir":"/x","events":3,"tasks":[{"task_id":"T-A","state":"DONE","agent_id":"A05","dag_depth":0,"attempt":0,"rework_loops":0,"risk_class":"low","depends_on":"[]","notes":"{}"}],"verdicts":[],"history":null}"#;

/// Fuel far below what the smallest request burns, so every call exhausts it. The read-route
/// budget records the same request well under one million fuel units.
const STARVED_FUEL: u64 = 100_000;

fn loader() -> GuestLoader {
    GuestLoader::new().expect("loader builds")
}

/// The verified, compiled embedded guest.
fn compiled(loader: &GuestLoader) -> LoadedGuest {
    let manifest = describe(GUEST, MODULE_NAME, SEMVER);
    loader
        .load_verified(GUEST, &manifest, SEMVER)
        .expect("the built guest verifies and compiles")
}

fn starved_limits(deadline_ticks: Option<u64>) -> Limits {
    Limits {
        fuel: STARVED_FUEL,
        memory_bytes: MEMORY_BYTES,
        deadline_ticks,
    }
}

/// Fuel exhausted on the real guest is a trap, never an invoke error, and the code it carries
/// depends on whether an epoch deadline is configured: `E-INTERNAL` without one, `E-TIMEOUT` with
/// one (the D-P5-12 reading: an out-of-fuel call is indistinguishable from a timed-out one).
#[test]
fn fuel_exhausted_on_the_real_guest_maps_by_the_deadline() {
    let loader = loader();
    let guest = compiled(&loader);

    let mut without_deadline = loader
        .instantiate(&guest, &starved_limits(None))
        .expect("instantiates under a starved budget");
    match without_deadline.invoke(LIST_REQUEST.as_bytes()) {
        Err(GuestInvokeError::Trap(ErrorCode::Internal)) => {}
        other => {
            panic!("fuel exhaustion without a deadline must trap as E-INTERNAL, got {other:?}")
        }
    }
    drop(without_deadline);
    // A trap poisons the store, so the deadline case pins its mapping on a fresh instance.
    let mut with_deadline = loader
        .instantiate(
            &guest,
            &starved_limits(Some(deadline_ticks_for(Duration::from_secs(30)))),
        )
        .expect("instantiates under a starved budget with a deadline");
    match with_deadline.invoke(LIST_REQUEST.as_bytes()) {
        Err(GuestInvokeError::Trap(ErrorCode::Timeout)) => {}
        other => panic!("fuel exhaustion with a deadline must trap as E-TIMEOUT, got {other:?}"),
    }
}

/// A request the guest memory cannot hold is refused by the store's memory cap as `E-CAPACITY`
/// (the host-side marshal grows the guest memory, the limiter refuses, the refusal traps with
/// `CapacityRefused`) — not `E-INPUT`: the input is well formed, the store is full.
#[test]
fn a_request_bigger_than_the_memory_cap_is_capacity() {
    let loader = loader();
    let guest = compiled(&loader);
    let mut instance = loader
        .instantiate(
            &guest,
            &Limits {
                fuel: 1_000_000_000,
                memory_bytes: MEMORY_BYTES,
                deadline_ticks: None,
            },
        )
        .expect("the guest instantiates under the cap");
    // Far above the cap, so the marshal's growth cannot fit however much of the cap the guest's
    // initial footprint already uses.
    let oversized = vec![b'a'; 64 * 1024 * 1024];
    match instance.invoke(&oversized) {
        Err(GuestInvokeError::Trap(ErrorCode::Capacity)) => {}
        other => panic!("a request past the memory cap must trap as E-CAPACITY, got {other:?}"),
    }
}

/// `E-INPUT` is the code of an invalid limit *value*, refused before any guest runs — the only
/// place the recorded D-P5-12 note puts it: `invalid limits are E-INPUT`.
#[test]
fn invalid_limit_values_are_input_before_any_guest_runs() {
    let loader = loader();
    let guest = compiled(&loader);
    for label in ["zero fuel", "memory not page-aligned", "memory zero"] {
        let limits = match label {
            "zero fuel" => Limits {
                fuel: 0,
                memory_bytes: MEMORY_BYTES,
                deadline_ticks: None,
            },
            "memory not page-aligned" => Limits {
                fuel: 1_000_000,
                memory_bytes: MEMORY_BYTES + 100,
                deadline_ticks: None,
            },
            _ => Limits {
                fuel: 1_000_000,
                memory_bytes: 0,
                deadline_ticks: None,
            },
        };
        match loader.instantiate(&guest, &limits) {
            Err(error) => assert_eq!(
                error.error_code(),
                ErrorCode::Input,
                "{label} must refuse as E-INPUT"
            ),
            Ok(_) => panic!("{label} must be refused at instantiation"),
        }
    }
}
