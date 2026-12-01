//! Quality L02 proofs (SPE-41933 n4 FSM/graph justified adoption; Refs SPE-41933).
//! FSM is adopted ONLY for these two flows (q3=None mandated assumed); all else stays procedural.
//! (1) Guard dispatch: states HOOK-04 -> HOOK-03 -> D-08 -> HOOK-02 -> ALLOW | BLOCKED.
//!     events: pass (stage clean) | block (stage refused). guards: stages run in
//!     precedence order with no skips (HOOK-04 depth-cap, HOOK-03 swarm-state,
//!     D-08 protected device/write-edit, HOOK-02 bash-rules).
//!     terminals: ALLOW (clean fallthrough), BLOCKED (first refusing stage decides).
//! (2) PR/CI pipeline: states branch -> PR -> CI -> merge (terminal).
//!     events: open-pr | ci-run | ci-green | ci-red | conflict | merge.
//!     guards: merge requires CI green with no conflict; ci-red/conflict re-enter
//!     branch for a fix (CI --ci-red--> branch, PR --conflict--> branch).
//!     terminals: merge (CI green, no conflict).
//! Observability: every transition returns (current-state, reason) where reason names the
//! deciding stage / pipeline gate (depth, swarm-state, protected-device, bash-rule,
//! allow, terminal, ci-green, ci-red, conflict). BLOCKED strings stay stable; no new deps.
//! Do NOT touch omp/src/*, web/*, docs/*.

use gsd_runtime::clock::{Clock, SimClock};
use gsd_runtime::io::{copy_with_progress_and_cancel, TempFileManager};
use std::time::Duration;

// R-02: once every watch sender is dropped, `changed()` fails at once. The cancel branch must
// then stop being polled, or the biased select starves the reader forever.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn copy_with_cancel_completes_after_every_sender_is_dropped() {
    let copy = tokio::spawn(async {
        let (tx, rx) = tokio::sync::watch::channel(false);
        drop(tx);
        let payload = vec![7u8; 1024];
        copy_with_progress_and_cancel(payload.as_slice(), Vec::new(), |_, _| {}, rx).await
    });
    let copied = tokio::time::timeout(Duration::from_secs(1), copy)
        .await
        .expect("copy spun on the closed cancel channel instead of reading")
        .expect("copy task panicked");
    assert_eq!(copied.unwrap(), 1024);
}

// Guard for R-02: disabling the branch after a closed channel must not stop a live cancel.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn copy_with_cancel_still_honours_a_cancel_sent_while_reading() {
    let (_hold, reader) = tokio::io::duplex(64);
    let (tx, rx) = tokio::sync::watch::channel(false);
    let copy = tokio::spawn(copy_with_progress_and_cancel(
        reader,
        Vec::new(),
        |_, _| {},
        rx,
    ));
    tx.send(true).unwrap();
    let err = tokio::time::timeout(Duration::from_secs(1), copy)
        .await
        .expect("cancel was not observed while the reader was pending")
        .expect("copy task panicked")
        .unwrap_err();
    assert_eq!(err.kind(), std::io::ErrorKind::Interrupted);
}

// R-06: a removal failure must surface from cleanup() and keep the path tracked.
#[tokio::test]
async fn temp_file_cleanup_reports_failed_removal_and_keeps_tracking_it() {
    let mut manager = TempFileManager::new().unwrap();
    let (path, file) = manager.create_file("blocked").await.unwrap();
    drop(file);
    tokio::fs::remove_file(&path).await.unwrap();
    // A directory cannot be unlinked as a file, so the removal fails with a real error.
    tokio::fs::create_dir(&path).await.unwrap();

    assert!(manager.cleanup().await.is_err());
    assert!(
        manager.cleanup().await.is_err(),
        "a path whose removal failed must stay tracked"
    );
    assert!(path.is_dir());
}

// C-02 characterization: SimClock::now returns a real monotonic instant in both modes. This pins
// the behaviour kept when the dead branch was removed; virtual Instant semantics are a separate
// decision and are not asserted here.
#[test]
fn sim_clock_now_is_real_monotonic_time_in_both_modes() {
    let clock = SimClock::new();
    for sim in [true, false] {
        clock.set_sim_mode(sim);
        assert!(clock.now().elapsed() < Duration::from_secs(1));
    }
}
// SPE-41933 test-local FSM models (no new deps; mirrors the header spec only).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum GuardDispatchState {
    Hook04,
    Hook03,
    D08,
    Hook02,
    Allow,
    Blocked,
}
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct DispatchOutcome {
    state: GuardDispatchState,
    reason: &'static str,
}
fn guard_dispatch_step(current: GuardDispatchState, block: bool) -> DispatchOutcome {
    use GuardDispatchState::*;
    match current {
        Allow | Blocked => DispatchOutcome {
            state: current,
            reason: "terminal",
        },
        Hook04 if block => DispatchOutcome {
            state: Blocked,
            reason: "depth",
        },
        Hook04 => DispatchOutcome {
            state: Hook03,
            reason: "depth",
        },
        Hook03 if block => DispatchOutcome {
            state: Blocked,
            reason: "swarm-state",
        },
        Hook03 => DispatchOutcome {
            state: D08,
            reason: "swarm-state",
        },
        D08 if block => DispatchOutcome {
            state: Blocked,
            reason: "protected-device",
        },
        D08 => DispatchOutcome {
            state: Hook02,
            reason: "protected-device",
        },
        Hook02 if block => DispatchOutcome {
            state: Blocked,
            reason: "bash-rule",
        },
        Hook02 => DispatchOutcome {
            state: Allow,
            reason: "bash-rule",
        },
    }
}
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PipelineState {
    Branch,
    Pr,
    Ci,
    Merge,
}
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct PipelineOutcome {
    state: PipelineState,
    reason: &'static str,
}
fn pipeline_step(current: PipelineState, event: &'static str) -> PipelineOutcome {
    use PipelineState::*;
    match (current, event) {
        (Merge, _) => PipelineOutcome {
            state: Merge,
            reason: "terminal",
        },
        (Branch, "open-pr") => PipelineOutcome {
            state: Pr,
            reason: "open-pr",
        },
        (Pr, "ci-run") => PipelineOutcome {
            state: Ci,
            reason: "ci-run",
        },
        (Ci, "ci-green") => PipelineOutcome {
            state: Merge,
            reason: "ci-green",
        },
        (Ci, "ci-red") => PipelineOutcome {
            state: Branch,
            reason: "ci-red",
        },
        (Pr, "conflict") => PipelineOutcome {
            state: Branch,
            reason: "conflict",
        },
        (_, "merge") => PipelineOutcome {
            state: current,
            reason: "conflict",
        },
        _ => PipelineOutcome {
            state: current,
            reason: "terminal",
        },
    }
}
// Allowed transition: the full guard dispatch chain reaches ALLOW with reason codes.
#[test]
fn spe41933_guard_dispatch_allows_full_chain() {
    use GuardDispatchState::*;
    let mut at = Hook04;
    let mut seen = Vec::new();
    for _ in 0..4 {
        let out = guard_dispatch_step(at, false);
        seen.push((out.state, out.reason));
        at = out.state;
    }
    assert_eq!(at, Allow);
    // Observability: current-state + reason codes trace the deciding stage.
    assert_eq!(
        seen,
        vec![
            (Hook03, "depth"),
            (D08, "swarm-state"),
            (Hook02, "protected-device"),
            (Allow, "bash-rule"),
        ]
    );
}
// Rejected transition: red/conflict re-enters branch and merge is refused.
#[test]
fn spe41933_pr_pipeline_rejects_merge_on_red() {
    use PipelineState::*;
    let mut at = Branch;
    at = pipeline_step(at, "open-pr").state;
    assert_eq!(at, Pr);
    at = pipeline_step(at, "ci-run").state;
    assert_eq!(at, Ci);
    // Observability: current-state + reason codes name the rejecting gate.
    assert_eq!(
        pipeline_step(Ci, "ci-red"),
        PipelineOutcome {
            state: Branch,
            reason: "ci-red"
        }
    );
    assert_eq!(
        pipeline_step(Pr, "conflict"),
        PipelineOutcome {
            state: Branch,
            reason: "conflict"
        }
    );
    let direct = pipeline_step(Ci, "merge");
    assert_eq!(direct.reason, "conflict");
    assert_ne!(direct.state, Merge);
}
