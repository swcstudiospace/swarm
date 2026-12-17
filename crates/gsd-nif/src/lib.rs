//! Rustler NIF bindings for the Elixir/Phoenix Swarm control plane.
//!
//! The Elixir module [`SwarmControl.Native`] declares one stub per exported function. Each NIF
//! translates caller data into the multi-project control plane in `gsd-server`, returning JSON
//! strings for structured results so Elixir decodes them with Jason. Caller-provided strings are
//! never unwrapped: every failure is mapped to a wire-coded `E-…` error string.
//!
//! Every entry point runs its body inside [`gsd_failure::catch_nif`], so a Rust panic is turned
//! into a typed `E-INTERNAL` error instead of unwinding across the FFI boundary and aborting the
//! BEAM node.

use std::sync::{Arc, OnceLock};
use std::time::Duration;

use gsd_failure::{catch_nif, BreakerConfig};
use gsd_pool::{ChatRuntimeConfig, SubmitOutcome};
use gsd_server::projects::{
    valid_project_name, Project, ProjectConfig, ProjectRegistry, TicketStatus,
};
use serde_json::json;

/// Wire contract version reported by [`version`] and checked by the Elixir boot handshake.
pub const NIF_API_VERSION: &str = "swarm.nif.v1";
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

/// Returns the started registry, or a wire-coded error when [`start`] has not run yet.
fn registry() -> Result<Arc<ProjectRegistry>, String> {
    REGISTRY
        .get()
        .cloned()
        .ok_or_else(|| "E-INTERNAL: swarm control plane not started".to_string())
}

/// Returns the named project, creating it on first use, or its wire-coded error.
fn project(name: &str) -> Result<Arc<Project>, String> {
    registry()?.get_or_create(name).map_err(|e| e.message())
}

/// Returns an existing project without creating one, or a wire-coded error.
fn existing_project(name: &str) -> Result<Arc<Project>, String> {
    if !valid_project_name(name) {
        return Err("E-INPUT: invalid project name".to_string());
    }
    registry()?
        .get(name)
        .ok_or_else(|| "E-NOTFOUND: unknown project".to_string())
}

/// Initialises the global control plane.
///
/// Defaults: `worker_threads` 4, `max_threads` twice the workers, `failure_threshold` 5 and
/// `cooldown_ms` 30000. Returns `Ok(false)` when a registry already exists (the first call
/// wins), `Ok(true)` when this call created it.
#[rustler::nif]
pub fn start(
    worker_threads: Option<u32>,
    max_threads: Option<u32>,
    failure_threshold: Option<u32>,
    cooldown_ms: Option<u64>,
) -> Result<bool, String> {
    catch_nif(|| {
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
    catch_nif(|| {
        let body = json!({
            "api": NIF_API_VERSION,
            "crate": env!("CARGO_PKG_VERSION"),
        });
        serde_json::to_string(&body).map_err(|e| format!("E-INTERNAL: {e}"))
    })
}

/// Lists every known project summary as a JSON array.
#[rustler::nif]
pub fn list_projects() -> Result<String, String> {
    catch_nif(|| {
        let registry = registry()?;
        serde_json::to_string(&registry.list()).map_err(|e| format!("E-INTERNAL: {e}"))
    })
}

/// Returns one existing project's summary as JSON (never creates the project).
#[rustler::nif]
pub fn project_summary(project_name: &str) -> Result<String, String> {
    catch_nif(|| {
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
    catch_nif(|| {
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
    catch_nif(|| {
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
    catch_nif(|| {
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
    catch_nif(|| {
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
    catch_nif(|| {
        let project = existing_project(project_name)?;
        project.delete_thread(thread_id).map_err(|e| e.message())?;
        Ok(true)
    })
}

/// Returns a project's circuit-breaker snapshot as JSON.
#[rustler::nif]
pub fn circuit_status(project_name: &str) -> Result<String, String> {
    catch_nif(|| {
        let project = existing_project(project_name)?;
        serde_json::to_string(&project.circuit()).map_err(|e| format!("E-INTERNAL: {e}"))
    })
}

/// Resets a project's circuit breaker. Always `Ok(true)` on success.
#[rustler::nif]
pub fn circuit_reset(project_name: &str) -> Result<bool, String> {
    catch_nif(|| {
        let project = existing_project(project_name)?;
        project.reset_circuit();
        Ok(true)
    })
}

/// Removes a project from the registry; returns whether it existed.
#[rustler::nif]
pub fn remove_project(project_name: &str) -> Result<bool, String> {
    catch_nif(|| {
        if !valid_project_name(project_name) {
            return Err("E-INPUT: invalid project name".to_string());
        }
        Ok(registry()?.remove(project_name))
    })
}

rustler::init!("Elixir.SwarmControl.Native");
