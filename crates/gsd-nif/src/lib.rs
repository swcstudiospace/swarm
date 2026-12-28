//! Rustler NIF bindings for the Elixir/Phoenix Swarm control plane.
//!
//! The Elixir module [`SwarmControl.Native`] declares one stub per exported function. Each NIF
//! translates caller data into the multi-project control plane in `gsd-server`, returning JSON
//! strings for structured results so Elixir decodes them with Jason. Caller-provided strings are
//! never unwrapped: every failure is mapped to a wire-coded `E-…` error string.
//!
//! Every entry point runs its body inside [`gsd_nif_core::tagged`] (the pure NIF leaf's
//! `catch_unwind` wrapper), so a Rust panic is turned into a typed `E-INTERNAL` error instead of
//! unwinding across the FFI boundary and aborting the BEAM node. Each call is timed around
//! that wrapper and recorded into the bounded-cardinality histograms in [`telemetry`]
//! (operation × scheduler class only; see `NIF_TELEMETRY_OVERHEAD_BUDGET_US`).
//!
//! Scheduler classification (HITL-02 option a): only [`version`] (pure, bounded, lock-free) runs
//! on a normal scheduler. Every other NIF is explicitly dirty: mutating/registry/lock paths use
//! `DirtyCpu`, and thread/queue operations that may wait use `DirtyIo`.

use std::sync::{Arc, OnceLock};
use std::time::Duration;

mod telemetry;

use telemetry::{Operation, SchedulerClass};

/// Bounded-cardinality latency histograms for this edge (see [`telemetry`]).
pub use telemetry::{
    histogram_snapshot, HistogramSample, HISTOGRAM_SNAPSHOT_DEADLINE,
    NIF_TELEMETRY_OVERHEAD_BUDGET_US,
};

use gsd_failure::BreakerConfig;
use gsd_nif_core::{
    check_id, check_payload_len, parse_bounded_json, tagged, validate_project_name, version_payload,
};
use gsd_pool::{ChatRuntimeConfig, SubmitOutcome};
use gsd_server::projects::{Project, ProjectConfig, ProjectRegistry, TicketStatus};
use serde_json::json;

/// Wire contract version reported by [`version`] and checked by the Elixir boot handshake.
pub use gsd_nif_core::NIF_API_VERSION;
/// Worker threads used when `start/4` leaves `worker_threads` unset.
const DEFAULT_WORKERS: u32 = 4;
/// Consecutive failures before a project's circuit opens by default.
const DEFAULT_FAILURE_THRESHOLD: u32 = 5;
/// Cooldown before a half-open trial by default, in milliseconds.
const DEFAULT_COOLDOWN_MS: u64 = 30_000;
/// Largest accepted worker count, matching the `start/4` validation bound.
const MAX_WORKERS: u32 = 512;

/// The control plane shared by every project, initialised once by [`start`].
static REGISTRY: OnceLock<Arc<ProjectRegistry>> = OnceLock::new();

/// Runs `body` inside the existing [`tagged`] panic guard, timing it with
/// [`Instant`] and recording the duration under its bounded
/// `(operation, scheduler)` labels.
///
/// Recording is best-effort and off the result path (F-4/F-5/F-6): it runs
/// from [`telemetry::RecordOnDrop`]'s `Drop`, which also fires while
/// unwinding a panicking body (so failures are counted), and only calls
/// `record_best_effort`, which catches its own panics — a telemetry fault
/// can never turn a successful (already-committed) body into `E-INTERNAL`.
/// The const-initialised histogram table needs no first-use init (F-5) and
/// `record` never blocks (try-lock/drop, F-3), so this stays bounded on the
/// normal scheduler too. Return values and error strings pass through
/// unchanged; see [`telemetry`] for the budget and label sets.
fn timed<T>(
    operation: Operation,
    scheduler: SchedulerClass,
    body: impl FnOnce() -> Result<T, String>,
) -> Result<T, String> {
    tagged(|| {
        let _recording = telemetry::RecordOnDrop::new(operation, scheduler);
        body()
    })
}

/// Returns the started registry, or a wire-coded error when [`start`] has not run yet.
fn registry() -> Result<Arc<ProjectRegistry>, String> {
    REGISTRY
        .get()
        .cloned()
        .ok_or_else(|| "E-INTERNAL: swarm control plane not started".to_string())
}

/// Environment variable naming the project identities this BEAM node may use,
/// comma-separated (operator-configured caller identity, e.g. an authenticated
/// Elixir host granting one project per node/session host).
const CALLER_PROJECTS_ENV: &str = "GSD_NIF_CALLER_PROJECTS";

/// Returns the configured caller project identities for this node.
///
/// Fails closed when no identity is configured: the NIF has no other caller
/// authentication channel, so an unconfigured node can access no project.
fn caller_project_names() -> Result<Vec<String>, String> {
    let raw = std::env::var(CALLER_PROJECTS_ENV).unwrap_or_default();
    let mut wildcard = false;
    // Entries are validated in order, so an invalid name ahead of the wildcard still fails.
    let names = raw
        .split(',')
        .map(str::trim)
        .filter(|name| !name.is_empty())
        .take_while(|&name| {
            wildcard = name == "*";
            !wildcard
        })
        .map(validate_project_name)
        .collect::<Result<Vec<_>, _>>()?;
    if wildcard {
        // Explicit wildcard for single-tenant/dev/test hosts; unset stays fail-closed.
        return Ok(vec!["*".to_string()]);
    }
    if names.is_empty() {
        return Err(format!(
            "E-POLICY: nif caller identity not configured ({CALLER_PROJECTS_ENV} is empty)"
        ));
    }
    Ok(names)
}

/// Authorizes the node's caller identity for `requested`.
///
/// The identity is operator configuration, never a value the NIF caller can
/// mint for itself at this layer, so a victim project name outside the
/// allowlist fails with E-POLICY before any project is created or opened.
fn authorize_caller(requested: &str) -> Result<(), String> {
    let requested = validate_project_name(requested)?;
    let names = caller_project_names()?;
    if names.iter().any(|name| name == "*") || names.contains(&requested) {
        Ok(())
    } else {
        Err("E-POLICY: cross-project access denied (caller identity does not include requested project)".to_string())
    }
}

/// Authorizes access to the global (cross-project) telemetry aggregates.
///
/// The histograms carry no project dimension, so they cannot be filtered to
/// the caller's projects the way `list_projects` is; exposing them to a
/// project-scoped caller would leak every project's operation volumes and
/// latencies. Only an explicit wildcard (`*`) caller identity may read them.
fn authorize_global_telemetry() -> Result<(), String> {
    let names = caller_project_names()?;
    if names.iter().any(|name| name == "*") {
        Ok(())
    } else {
        Err("E-POLICY: global telemetry snapshot requires wildcard caller identity (cross-project aggregates)".to_string())
    }
}

/// Returns the named project, creating it on first use, or its wire-coded error.
/// Creation is allowed only for a project named by the caller's configured identity.
fn project(name: &str) -> Result<Arc<Project>, String> {
    let name = validate_project_name(name)?;
    authorize_caller(&name)?;
    registry()?.get_or_create(&name).map_err(|e| e.message())
}

/// Returns an existing project without creating one, or a wire-coded error.
/// The node's caller identity must include the requested project; no check is
/// performed against the returned project's own scope (that would be tautological).
fn existing_project(name: &str) -> Result<Arc<Project>, String> {
    let name = validate_project_name(name)?;
    authorize_caller(&name)?;
    registry()?
        .get(&name)
        .ok_or_else(|| "E-NOTFOUND: unknown project".to_string())
}

/// Initialises the global control plane.
///
/// Defaults: `worker_threads` 4, `max_threads` twice the workers, `failure_threshold` 5 and
/// `cooldown_ms` 30000. Returns `Ok(false)` when a registry already exists (the first call
/// wins), `Ok(true)` when this call created it.
#[rustler::nif(schedule = "DirtyCpu")]
pub fn start(
    worker_threads: Option<u32>,
    max_threads: Option<u32>,
    failure_threshold: Option<u32>,
    cooldown_ms: Option<u64>,
) -> Result<bool, String> {
    timed(Operation::Start, SchedulerClass::DirtyCpu, || {
        let workers = worker_threads.unwrap_or(DEFAULT_WORKERS);
        if !(1..=MAX_WORKERS).contains(&workers) {
            return Err(format!(
                "E-INPUT: worker_threads must be between 1 and {MAX_WORKERS}, got {workers}"
            ));
        }
        let max_threads = max_threads.unwrap_or(workers.saturating_mul(2));
        let failure_threshold = failure_threshold.unwrap_or(DEFAULT_FAILURE_THRESHOLD);
        if failure_threshold == 0 {
            return Err("E-INPUT: failure_threshold must be at least 1".to_string());
        }
        let cooldown_ms = cooldown_ms.unwrap_or(DEFAULT_COOLDOWN_MS);

        if REGISTRY.get().is_some() {
            return Ok(false);
        }

        let runtime = ChatRuntimeConfig {
            workers: workers as usize,
            per_thread_queue: 8,
            dedupe_window: 16,
            max_threads: max_threads as usize,
            warm_pool_size: 1,
            drop_grace_ms: 100,
        };
        let breaker = BreakerConfig {
            failure_threshold,
            cooldown: Duration::from_millis(cooldown_ms),
        };
        let config = ProjectConfig {
            runtime,
            breaker,
            budget: None,
            ..ProjectConfig::default()
        };
        let started = ProjectRegistry::new(config).map_err(|e| format!("E-INTERNAL: {e}"))?;
        let created = REGISTRY.set(Arc::new(started)).is_ok();
        Ok(created)
    })
}

/// Returns the NIF wire contract version and crate version as JSON.
#[rustler::nif]
pub fn version() -> Result<String, String> {
    timed(Operation::Version, SchedulerClass::Normal, version_payload)
}

/// Lists only the caller-identity projects' summaries as a JSON array.
#[rustler::nif(schedule = "DirtyCpu")]
pub fn list_projects() -> Result<String, String> {
    timed(Operation::ListProjects, SchedulerClass::DirtyCpu, || {
        let allowed = caller_project_names()?;
        let allow_all = allowed.iter().any(|name| name == "*");
        let registry = registry()?;
        let summaries: Vec<_> = registry
            .list()
            .into_iter()
            .filter(|summary| allow_all || allowed.contains(&summary.name))
            .collect();
        serde_json::to_string(&summaries).map_err(|e| format!("E-INTERNAL: {e}"))
    })
}

/// Returns one existing project's summary as JSON (never creates the project).
#[rustler::nif(schedule = "DirtyCpu")]
pub fn project_summary(project_name: &str) -> Result<String, String> {
    timed(Operation::ProjectSummary, SchedulerClass::DirtyCpu, || {
        let project = existing_project(project_name)?;
        serde_json::to_string(&project.summary()).map_err(|e| format!("E-INTERNAL: {e}"))
    })
}

/// Opens a chat thread on a project. Always `Ok(true)` on success.
#[rustler::nif(schedule = "DirtyIo")]
pub fn open_thread(
    project_name: &str,
    thread_id: &str,
    subagent_type: &str,
) -> Result<bool, String> {
    timed(Operation::OpenThread, SchedulerClass::DirtyIo, || {
        check_id("thread_id", thread_id)?;
        check_id("subagent_type", subagent_type)?;
        let project = project(project_name)?;
        project
            .open_thread(thread_id, subagent_type)
            .map_err(|e| e.message())?;
        Ok(true)
    })
}

/// Submits a message to a thread on a project.
///
/// Returns JSON `{"msg_id","thread_id","outcome","seq"}` where `outcome` is `"Enqueued"` or
/// `"AlreadyAccepted"`.
#[rustler::nif(schedule = "DirtyIo")]
pub fn submit(
    project_name: &str,
    thread_id: &str,
    msg_id: &str,
    session_id: &str,
    payload: &str,
) -> Result<String, String> {
    timed(Operation::Submit, SchedulerClass::DirtyIo, || {
        check_id("thread_id", thread_id)?;
        check_id("msg_id", msg_id)?;
        check_id("session_id", session_id)?;
        check_payload_len(payload)?;
        // Enforce the advertised MAX_INPUT_DEPTH cap at the edge for every
        // payload regardless of lead byte; over-deep input is rejected here
        // (pre-parse byte scan) before it can reach downstream parsers.
        gsd_nif_core::check_json_depth(payload)?;
        if matches!(
            payload.trim_start().as_bytes().first(),
            Some(b'{') | Some(b'[')
        ) {
            parse_bounded_json(payload)?;
        }
        let project = existing_project(project_name)?;
        let outcome = project
            .submit(thread_id, msg_id, session_id, payload)
            .map_err(|e| e.message())?;
        let (outcome, seq) = match outcome {
            SubmitOutcome::Enqueued { seq } => ("Enqueued", seq),
            SubmitOutcome::AlreadyAccepted { seq } => ("AlreadyAccepted", seq),
        };
        let body = json!({
            "msg_id": msg_id,
            "thread_id": thread_id,
            "outcome": outcome,
            "seq": seq,
        });
        serde_json::to_string(&body).map_err(|e| format!("E-INTERNAL: {e}"))
    })
}

/// Polls a submitted message's ticket status.
///
/// Returns JSON `{"status","payload","error"}` with `status` one of `unknown`, `pending`, `ok`,
/// `failed` or `cancelled`; `payload` and `error` are empty when not applicable.
#[rustler::nif(schedule = "DirtyIo")]
pub fn poll(project_name: &str, thread_id: &str, msg_id: &str) -> Result<String, String> {
    timed(Operation::Poll, SchedulerClass::DirtyIo, || {
        check_id("thread_id", thread_id)?;
        check_id("msg_id", msg_id)?;
        let project = existing_project(project_name)?;
        let status = project.poll(thread_id, msg_id).map_err(|e| e.message())?;
        let (status, payload, error) = match status {
            TicketStatus::Unknown => ("unknown", String::new(), String::new()),
            TicketStatus::Pending => ("pending", String::new(), String::new()),
            TicketStatus::Ok(payload) => ("ok", payload, String::new()),
            TicketStatus::Failed(error) => ("failed", String::new(), error),
            TicketStatus::Cancelled => ("cancelled", String::new(), String::new()),
        };
        let body = json!({
            "status": status,
            "payload": payload,
            "error": error,
        });
        serde_json::to_string(&body).map_err(|e| format!("E-INTERNAL: {e}"))
    })
}

/// Cancels every queued and in-flight message on a thread.
///
/// Returns JSON `{"removed":[{"thread_id","msg_id"}],"signalled":[...]}`.
#[rustler::nif(schedule = "DirtyIo")]
pub fn cancel_thread(project_name: &str, thread_id: &str) -> Result<String, String> {
    timed(Operation::CancelThread, SchedulerClass::DirtyIo, || {
        check_id("thread_id", thread_id)?;
        let project = existing_project(project_name)?;
        let report = project.cancel_thread(thread_id).map_err(|e| e.message())?;
        let refs = |items: Vec<gsd_pool::MessageRef>| -> Vec<serde_json::Value> {
            items
                .into_iter()
                .map(|m| json!({"thread_id": m.thread_id, "msg_id": m.msg_id}))
                .collect()
        };
        let body = json!({
            "removed": refs(report.removed),
            "signalled": refs(report.signalled),
        });
        serde_json::to_string(&body).map_err(|e| format!("E-INTERNAL: {e}"))
    })
}

/// Deletes a thread from a project. Always `Ok(true)` on success.
#[rustler::nif(schedule = "DirtyIo")]
pub fn delete_thread(project_name: &str, thread_id: &str) -> Result<bool, String> {
    timed(Operation::DeleteThread, SchedulerClass::DirtyIo, || {
        check_id("thread_id", thread_id)?;
        let project = existing_project(project_name)?;
        project.delete_thread(thread_id).map_err(|e| e.message())?;
        Ok(true)
    })
}

/// Returns a project's circuit-breaker snapshot as JSON.
#[rustler::nif(schedule = "DirtyCpu")]
pub fn circuit_status(project_name: &str) -> Result<String, String> {
    timed(Operation::CircuitStatus, SchedulerClass::DirtyCpu, || {
        let project = existing_project(project_name)?;
        serde_json::to_string(&project.circuit()).map_err(|e| format!("E-INTERNAL: {e}"))
    })
}

/// Resets a project's circuit breaker. Always `Ok(true)` on success.
#[rustler::nif(schedule = "DirtyCpu")]
pub fn circuit_reset(project_name: &str) -> Result<bool, String> {
    timed(Operation::CircuitReset, SchedulerClass::DirtyCpu, || {
        let project = existing_project(project_name)?;
        project.reset_circuit();
        Ok(true)
    })
}

/// Removes a caller-identity project from the registry; returns whether it existed.
#[rustler::nif(schedule = "DirtyCpu")]
pub fn remove_project(project_name: &str) -> Result<bool, String> {
    timed(Operation::RemoveProject, SchedulerClass::DirtyCpu, || {
        let name = validate_project_name(project_name)?;
        authorize_caller(&name)?;
        Ok(registry()?.remove(&name))
    })
}

/// Returns the bounded-cardinality NIF latency histograms as a JSON array
/// (always all 36 series or an `E-INTERNAL` deadline error; `operation`,
/// `scheduler`, `count`, `dropped`, `sum_ns`, `max_ns`, `buckets` per
/// series — `dropped` counts samples lost to write-lock contention).
/// This is the production emission route
/// for [`histogram_snapshot`]:
/// the Elixir side (`SwarmControl.Projects.telemetry_snapshot/0`) decodes it
/// and emits each series to `:telemetry`. Runs on a dirty scheduler because
/// snapshot reads may retry under concurrent writes; it is not itself timed
/// (there is no `Operation` label for the emitter, keeping cardinality at 12).
#[rustler::nif(schedule = "DirtyCpu")]
pub fn telemetry_snapshot() -> Result<String, String> {
    tagged(|| {
        authorize_global_telemetry()?;
        let samples: Vec<_> = histogram_snapshot()?
            .into_iter()
            .map(|s| {
                json!({
                    "operation": s.operation,
                    "scheduler": s.scheduler,
                    "count": s.count,
                    "dropped": s.dropped,
                    "sum_ns": s.sum_ns,
                    "max_ns": s.max_ns,
                    "buckets": s.buckets,
                })
            })
            .collect();
        serde_json::to_string(&samples).map_err(|e| format!("E-INTERNAL: {e}"))
    })
}

rustler::init!("Elixir.SwarmControl.Native");
