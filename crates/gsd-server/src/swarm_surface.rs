//! Swarm dispatch surface for `gsd-server` (PR-1, SPE-49769).
//!
//! Adds `POST /swarm/dispatch` and `GET /swarm/tasks/{id}` on top of the
//! landed chat surface, fronting the existing dispatch path: a dispatch is
//! validated at the boundary (schema + capability/agent binding against
//! `agents.json`, mirroring `swarm/tool_registry.py` caller-scope checks),
//! recorded in the Task Store (`.swarm/tasks.db`, schema owned by
//! `swarm/taskstore.py`) by walking the same creation path `orch_plan`
//! uses (CREATED -> VALIDATED -> PLANNED), and the task id is returned.
//! Scheduling and execution are not reimplemented here.
//!
//! Failure contract (design section A, frozen): every refusal is a typed
//! error and is recorded in the store's `transitions` audit table (for
//! refusals that name a task) or the surface's refusal log (for refusals
//! before a task exists). There is no silent fallback: if the Task Store
//! cannot be written, dispatch fails closed. Untrusted task text is only
//! ever a bound SQL parameter or a JSON string; it never becomes a shell
//! command, a file path, or an unvalidated state transition.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sqlx::sqlite::{SqliteConnectOptions, SqliteJournalMode, SqlitePoolOptions};
use sqlx::SqlitePool;

/// Default cap on concurrently in-flight swarm dispatches (design section B:
/// `SWARM_MAX_IN_FLIGHT`, mirroring the substrate in-flight default of 4).
pub const DEFAULT_MAX_IN_FLIGHT: u32 = 4;
/// Hard ceiling for `SWARM_MAX_IN_FLIGHT` (design section B global ceiling).
pub const MAX_IN_FLIGHT_CEILING: u32 = 32;
/// Default drain grace for the swarm surface (design section A: swarm tasks
/// are longer than chat turns, so the chat pool's 5s becomes 30s here).
pub const DEFAULT_DRAIN_GRACE_S: u64 = 30;
/// Upper bound on the in-memory refusal log: the oldest entries are evicted
/// past this so a caller spamming invalid dispatches cannot grow server
/// memory without limit. The refusal count exposed on `/health` stays
/// exact; the log keeps only the most recent reasons.
pub const MAX_REFUSAL_LOG_ENTRIES: usize = 1024;
/// Per-entry bound for the refusal log: validation errors echo
/// caller-controlled fields verbatim, so an unbounded reason could carry
/// a whole request body into memory. Reasons are truncated to this many
/// bytes when recorded.
pub const MAX_REFUSAL_REASON_BYTES: usize = 512;

/// The subset of the Task Store schema this surface owns writes for: the
/// `tasks` and `transitions` tables exactly as `swarm/taskstore.py` defines
/// them. `CREATE TABLE IF NOT EXISTS` only: a store already created by the
/// Python side is used as-is, never altered.
const STORE_SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS tasks (
  task_id TEXT PRIMARY KEY, correlation_id TEXT NOT NULL, parent_id TEXT,
  dag_depth INTEGER DEFAULT 0, capability TEXT NOT NULL, agent_id TEXT,
  title TEXT, inputs TEXT DEFAULT '[]', outputs TEXT DEFAULT '[]',
  acceptance TEXT DEFAULT '[]', budget TEXT DEFAULT '{}', risk_class TEXT DEFAULT 'low',
  priority TEXT DEFAULT 'P2', state TEXT NOT NULL, attempt INTEGER DEFAULT 0,
  max_attempts INTEGER DEFAULT 3, rework_loops INTEGER DEFAULT 0,
  depends_on TEXT DEFAULT '[]', assigned_to TEXT, notes TEXT,
  created_at REAL, updated_at REAL
);
CREATE TABLE IF NOT EXISTS transitions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, from_state TEXT, to_state TEXT,
  actor TEXT, reason TEXT, ts REAL
);
";

/// Legal FSM moves, mirrored from `swarm/taskstore.py` `LEGAL_TRANSITIONS`.
/// The table in the Python store stays the source of truth; this mirror is
/// what the surface validates a requested transition against before it is
/// attempted, and an illegal attempt is refused and recorded.
fn legal_transition(from: &str, to: &str) -> bool {
    let targets: &[&str] = match from {
        "CREATED" => &["VALIDATED", "CANCELLED"],
        "VALIDATED" => &["PLANNED", "BLOCKED", "CANCELLED"],
        "PLANNED" => &["CLAIMED", "BLOCKED", "FAILED", "CANCELLED"],
        "CLAIMED" => &["IN_PROGRESS", "FAILED", "RETRY", "BLOCKED", "CANCELLED"],
        "IN_PROGRESS" => &["IN_REVIEW", "FAILED", "RETRY", "BLOCKED", "CANCELLED"],
        "IN_REVIEW" => &["APPROVED", "CHANGES_REQUESTED", "FAILED", "CANCELLED"],
        "CHANGES_REQUESTED" => &["IN_PROGRESS", "ESCALATED", "CANCELLED"],
        "APPROVED" => &["DONE", "CANCELLED"],
        "BLOCKED" => &["PLANNED", "CLAIMED", "CANCELLED", "ESCALATED"],
        "FAILED" => &["RETRY", "ESCALATED", "CANCELLED"],
        "RETRY" => &["PLANNED", "CLAIMED", "ESCALATED"],
        "ESCALATED" => &["PLANNED", "CANCELLED"],
        _ => &[],
    };
    targets.contains(&to)
}

/// `RETRY_EXHAUSTION_REASON` of `swarm/taskstore.py`: retry metrics key on audit rows carrying it, so no caller may write it.
const RETRY_EXHAUSTION_REASON: &str = "retry budget exhausted";

/// Whether `err` is `SQLITE_BUSY`, including its extended codes.
fn is_busy(err: &sqlx::Error) -> bool {
    err.as_database_error()
        .and_then(|e| e.code())
        .and_then(|code| code.parse::<u32>().ok())
        .is_some_and(|code| code & 0xff == 5)
}

/// Configuration for the swarm surface, env-first (`SWARM_*` convention).
#[derive(Debug, Clone)]
pub struct SwarmConfig {
    /// Path to the Task Store database (`.swarm/tasks.db` under the root).
    pub store_path: PathBuf,
    /// Path to `agents.json`, the capability/agent binding of record.
    pub agents_path: PathBuf,
    /// Maximum concurrently admitted dispatches.
    pub max_in_flight: u32,
    /// Grace period between drain starting and shutdown completing.
    pub drain_grace: Duration,
}

impl SwarmConfig {
    /// Builds the config from the environment. `SWARM_ROOT` names the repo
    /// root holding `.swarm/tasks.db` and `agents.json` (default: the
    /// current directory). Invalid values are errors, never silent defaults.
    pub fn from_env() -> Result<Self, String> {
        let root = std::env::var("SWARM_ROOT")
            .map(PathBuf::from)
            .unwrap_or_else(|_| PathBuf::from("."));
        let store_path = std::env::var("SWARM_TASKS_DB")
            .map(PathBuf::from)
            .unwrap_or_else(|_| root.join(".swarm").join("tasks.db"));
        let agents_path = std::env::var("SWARM_AGENTS_JSON")
            .map(PathBuf::from)
            .unwrap_or_else(|_| root.join("agents.json"));
        let max_in_flight = parse_u32_env("SWARM_MAX_IN_FLIGHT")?.unwrap_or(DEFAULT_MAX_IN_FLIGHT);
        if max_in_flight == 0 || max_in_flight > MAX_IN_FLIGHT_CEILING {
            return Err(format!(
                "SWARM_MAX_IN_FLIGHT must be in 1..={MAX_IN_FLIGHT_CEILING}, got {max_in_flight}"
            ));
        }
        let grace_s = parse_u64_env("SWARM_DRAIN_GRACE_S")?.unwrap_or(DEFAULT_DRAIN_GRACE_S);
        Ok(Self {
            store_path,
            agents_path,
            max_in_flight,
            drain_grace: Duration::from_secs(grace_s),
        })
    }

    /// Validates an explicitly built config (used by tests and the binary).
    pub fn validate(&self) -> Result<(), String> {
        if self.max_in_flight == 0 || self.max_in_flight > MAX_IN_FLIGHT_CEILING {
            return Err(format!(
                "max_in_flight must be in 1..={MAX_IN_FLIGHT_CEILING}, got {}",
                self.max_in_flight
            ));
        }
        if self.drain_grace.is_zero() {
            return Err("drain grace must be non-zero".into());
        }
        Ok(())
    }
}

fn parse_u32_env(name: &str) -> Result<Option<u32>, String> {
    match std::env::var(name) {
        Ok(v) => v
            .parse::<u32>()
            .map(Some)
            .map_err(|_| format!("invalid {name} {v:?}: expected an unsigned integer")),
        Err(std::env::VarError::NotPresent) => Ok(None),
        Err(e) => Err(e.to_string()),
    }
}

fn parse_u64_env(name: &str) -> Result<Option<u64>, String> {
    match std::env::var(name) {
        Ok(v) => v
            .parse::<u64>()
            .map(Some)
            .map_err(|_| format!("invalid {name} {v:?}: expected an unsigned integer")),
        Err(std::env::VarError::NotPresent) => Ok(None),
        Err(e) => Err(e.to_string()),
    }
}

/// One agent's binding from `agents.json`: the capabilities it offers.
#[derive(Debug, Clone)]
struct AgentBinding {
    capabilities: Vec<String>,
}

/// A typed dispatch refusal. `code` is stable for clients; every variant is
/// recorded before it is returned.
#[derive(Debug, Clone, Serialize)]
pub struct SwarmError {
    /// Stable machine-readable error code (e.g. `E_INPUT`, `E_DRAINING`).
    pub code: &'static str,
    /// Human-readable refusal reason; this exact text is what gets recorded.
    pub message: String,
}

impl SwarmError {
    fn new(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }
    /// HTTP status for this refusal class.
    pub fn status(&self) -> u16 {
        match self.code {
            "E_INPUT" | "E_CONTRACT" => 400,
            "E_POLICY" => 403,
            "E_NOT_FOUND" => 404,
            "E_CONFLICT" => 409,
            "E_CAPACITY" | "E_DRAINING" | "E_UNAVAILABLE" => 503,
            _ => 500,
        }
    }
}

/// Request body for `POST /swarm/dispatch`: the `task.assign` envelope
/// fields the existing dispatch path consumes.
#[derive(Debug, Clone, Deserialize)]
pub struct DispatchReq {
    /// Caller-supplied task id (`<prefix>-<suffix>` shape, see `valid_id`).
    pub task_id: String,
    /// Correlation the task belongs to.
    pub correlation_id: String,
    /// Capability the assigned agent must offer.
    pub capability: String,
    /// Agent id (`A` + two digits) the task is assigned to.
    pub agent: String,
    /// Task title (untrusted text; stored as data only).
    pub title: String,
    /// Acceptance criteria (untrusted text; stored as data only).
    #[serde(default)]
    pub acceptance: Vec<String>,
    /// Risk class: `low` | `medium` | `high`.
    #[serde(default = "default_risk")]
    pub risk_class: String,
    /// Priority: `P0`..`P3`.
    #[serde(default = "default_priority")]
    pub priority: String,
    /// Optional state the caller asks the new task to be moved to after the
    /// standard CREATED -> VALIDATED -> PLANNED walk. Validated against the
    /// FSM; an illegal move is refused and recorded, and no task is created.
    #[serde(default)]
    pub initial_transition: Option<String>,
}

fn default_risk() -> String {
    "low".to_string()
}

fn default_priority() -> String {
    "P2".to_string()
}

/// Response body for a recorded dispatch.
#[derive(Debug, Serialize)]
pub struct DispatchResp {
    /// The recorded task id.
    pub task_id: String,
    /// The task's state in the store after the creation walk (`PLANNED`).
    pub state: String,
}

/// Column tuple for one  row read: (task_id, correlation_id,
/// capability, agent_id, title, state, attempt, risk_class, priority,
/// acceptance).
type TaskRowTuple = (
    String,
    String,
    String,
    Option<String>,
    Option<String>,
    String,
    i64,
    String,
    String,
    String,
);

/// A task row as read back from the Task Store.
#[derive(Debug, Serialize)]
pub struct TaskResp {
    /// Task id.
    pub task_id: String,
    /// Correlation id.
    pub correlation_id: String,
    /// Capability.
    pub capability: String,
    /// Assigned agent id, if any.
    pub agent_id: Option<String>,
    /// Title.
    pub title: Option<String>,
    /// Current FSM state.
    pub state: String,
    /// Attempt counter.
    pub attempt: i64,
    /// Risk class.
    pub risk_class: String,
    /// Priority.
    pub priority: String,
    /// Acceptance criteria as stored (JSON array of strings).
    pub acceptance: Value,
}

/// The swarm-surface slice of `GET /health`.
#[derive(Debug, Serialize)]
pub struct SwarmHealth {
    /// `accepting` while dispatches are admitted, `draining` after drain
    /// begins, `unavailable` when the Task Store cannot be reached (no
    /// connection, or the last store operation failed; cleared by the next
    /// successful store operation).
    pub dispatch: String,
    /// Swarm dispatches currently in flight.
    pub in_flight: u64,
    /// Configured swarm concurrency limit (`SWARM_MAX_IN_FLIGHT`).
    pub max_in_flight: u32,
    /// Configured drain grace, seconds (`SWARM_DRAIN_GRACE_S`).
    pub drain_grace_s: u64,
    /// Recorded refusals since start (typed errors returned to callers).
    pub refusals: u64,
}

/// Shared state for the swarm surface.
pub struct SwarmSurface {
    config: SwarmConfig,
    agents: HashMap<String, AgentBinding>,
    pool: Option<SqlitePool>,
    draining: AtomicBool,
    in_flight: AtomicU64,
    refusals: AtomicU64,
    refusal_log: Mutex<Vec<String>>,
    /// Latched store unavailability: set by the last failed store
    /// operation, cleared by the next successful one, so `health()`
    /// reflects runtime store failures, not just a missing pool.
    store_unavailable: AtomicBool,
}

/// Decrements the in-flight counter when dropped, so a dropped dispatch
/// future (e.g. the handler is aborted mid-write after a client
/// disconnect) still releases its admission slot.
pub(crate) struct InFlightGuard<'a> {
    pub(crate) counter: &'a AtomicU64,
}

impl Drop for InFlightGuard<'_> {
    fn drop(&mut self) {
        self.counter.fetch_sub(1, Ordering::SeqCst);
    }
}

/// Truncates `s` to at most `max_bytes` bytes on a UTF-8 boundary,
/// appending an ellipsis marker when truncation occurred.
fn truncate_reason(s: &str, max_bytes: usize) -> String {
    if s.len() <= max_bytes {
        return s.to_string();
    }
    let mut end = max_bytes.saturating_sub("…".len());
    while end > 0 && !s.is_char_boundary(end) {
        end -= 1;
    }
    format!("{}…", &s[..end])
}

fn now_s() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// Task-id shape: `swarm/script_base.py` `TASK_ID_RE` — alphanumerics plus
/// `.`/`_`/`-`, at most 128 chars, never containing `..`.
fn valid_task_id(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 128
        && !s.contains("..")
        && s.chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
}

/// Correlation ids take the same safe shape as task ids.
fn valid_correlation_id(s: &str) -> bool {
    valid_task_id(s)
}

/// Capability shape: dotted lowercase segments (e.g. `plan.schedule`).
fn valid_capability(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 128
        && s.split('.').all(|seg| {
            !seg.is_empty()
                && seg
                    .chars()
                    .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_')
        })
}

/// Agent id shape: `A` followed by two digits.
fn valid_agent_id(s: &str) -> bool {
    s.len() == 3 && s.starts_with('A') && s[1..].chars().all(|c| c.is_ascii_digit())
}

impl SwarmSurface {
    /// Opens the surface: loads `agents.json` bindings and connects to the
    /// Task Store, creating the store's two tables if the file is new.
    /// Fails closed: any load/connect failure is an error, never a degraded
    /// surface that accepts dispatches it cannot record.
    pub async fn open(config: SwarmConfig) -> Result<Arc<Self>, String> {
        config.validate()?;
        let raw = std::fs::read_to_string(&config.agents_path).map_err(|e| {
            format!(
                "cannot read agents manifest {}: {e}",
                config.agents_path.display()
            )
        })?;
        let manifest: Value = serde_json::from_str(&raw)
            .map_err(|e| format!("agents manifest is not valid JSON: {e}"))?;
        let mut agents = HashMap::new();
        for agent in manifest
            .get("agents")
            .and_then(Value::as_array)
            .ok_or("agents manifest has no `agents` array")?
        {
            let Some(id) = agent.get("id").and_then(Value::as_str) else {
                return Err("agents manifest: agent entry missing string `id`".into());
            };
            if id.is_empty() {
                return Err("agents manifest: agent entry has empty `id`".into());
            }
            let Some(caps) = agent.get("capabilities").and_then(Value::as_array) else {
                return Err(format!(
                    "agents manifest: agent {id} missing `capabilities` array"
                ));
            };
            let mut capabilities = Vec::with_capacity(caps.len());
            for cap in caps {
                let Some(cap) = cap.as_str() else {
                    return Err(format!(
                        "agents manifest: agent {id} has non-string capability"
                    ));
                };
                capabilities.push(cap.to_string());
            }
            agents.insert(id.to_string(), AgentBinding { capabilities });
        }
        if agents.is_empty() {
            return Err("agents manifest lists no agents".into());
        }
        if let Some(parent) = config.store_path.parent() {
            std::fs::create_dir_all(parent)
                .map_err(|e| format!("cannot create store directory: {e}"))?;
        }
        let options = SqliteConnectOptions::new()
            .filename(&config.store_path)
            .create_if_missing(true)
            .journal_mode(SqliteJournalMode::Wal)
            .busy_timeout(Duration::from_secs(5));
        // The switch to WAL on a new store can report SQLITE_BUSY at once, without
        // the busy handler, while another opener holds the file: retry it.
        let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
        let pool = loop {
            match SqlitePoolOptions::new()
                .max_connections(4)
                .connect_with(options.clone())
                .await
            {
                Ok(pool) => break pool,
                Err(e) if is_busy(&e) && tokio::time::Instant::now() < deadline => {
                    tokio::time::sleep(Duration::from_millis(20)).await;
                }
                Err(e) => return Err(format!("cannot open task store: {e}")),
            }
        };
        for stmt in STORE_SCHEMA.split(';') {
            let stmt = stmt.trim();
            if !stmt.is_empty() {
                sqlx::query(stmt)
                    .execute(&pool)
                    .await
                    .map_err(|e| format!("task store schema init failed: {e}"))?;
            }
        }
        Ok(Arc::new(Self {
            config,
            agents,
            pool: Some(pool),
            draining: AtomicBool::new(false),
            in_flight: AtomicU64::new(0),
            refusals: AtomicU64::new(0),
            refusal_log: Mutex::new(Vec::new()),
            store_unavailable: AtomicBool::new(false),
        }))
    }

    /// Builds a surface with no store connection (tests for the
    /// fail-closed unavailable path only).
    #[cfg(test)]
    fn unavailable(config: SwarmConfig, agents: HashMap<String, AgentBinding>) -> Arc<Self> {
        Arc::new(Self {
            config,
            agents,
            pool: None,
            draining: AtomicBool::new(false),
            in_flight: AtomicU64::new(0),
            refusals: AtomicU64::new(0),
            refusal_log: Mutex::new(Vec::new()),
            store_unavailable: AtomicBool::new(false),
        })
    }

    /// Whether the surface is draining (dispatch refused).
    pub fn is_draining(&self) -> bool {
        self.draining.load(Ordering::SeqCst)
    }

    /// Current in-flight swarm dispatch count.
    pub fn in_flight(&self) -> u64 {
        self.in_flight.load(Ordering::Relaxed)
    }

    /// Configured limits for the health surface.
    pub fn config(&self) -> &SwarmConfig {
        &self.config
    }

    /// The recorded refusal reasons, oldest first.
    pub fn refusal_log(&self) -> Vec<String> {
        self.refusal_log.lock().unwrap().clone()
    }

    fn record_refusal(&self, err: &SwarmError) {
        self.refusals.fetch_add(1, Ordering::Relaxed);
        let mut log = self.refusal_log.lock().unwrap();
        if log.len() >= MAX_REFUSAL_LOG_ENTRIES {
            log.remove(0);
        }
        log.push(truncate_reason(
            &format!("{}: {}", err.code, err.message),
            MAX_REFUSAL_REASON_BYTES,
        ));
    }

    /// Records a body that never became a [`DispatchReq`] (malformed JSON,
    /// missing/wrong-typed fields, wrong content type) as a typed `E_INPUT`
    /// refusal, so boundary parse failures get the same `{error, code}`
    /// body and audit entry as every other refusal instead of the
    /// extractor's default reply. Returns the error to send.
    pub fn record_malformed_body(&self, detail: &str) -> SwarmError {
        let err = SwarmError::new("E_INPUT", format!("malformed dispatch request: {detail}"));
        self.record_refusal(&err);
        err
    }

    /// Begins drain: new dispatches are refused with a recorded typed error;
    /// in-flight dispatches run to completion (their store writes finish)
    /// until the configured grace elapses. Returns the refusal reason that
    /// subsequent dispatches will carry.
    pub fn begin_drain(&self) -> String {
        self.draining.store(true, Ordering::SeqCst);
        format!(
            "swarm surface draining (grace {}s); new dispatches refused",
            self.config.drain_grace.as_secs()
        )
    }

    /// Waits until in-flight dispatches reach zero or the drain grace
    /// elapses; returns the number still in flight at grace expiry (those
    /// are the cooperative-cancel candidates the caller records).
    pub async fn wait_drained(&self) -> u64 {
        let deadline = tokio::time::Instant::now() + self.config.drain_grace;
        loop {
            let n = self.in_flight();
            if n == 0 || tokio::time::Instant::now() >= deadline {
                return n;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }

    /// Latches store unavailability after a failed store operation so
    /// health reflects runtime store failures, not just a missing pool.
    fn mark_store_unavailable(&self) {
        self.store_unavailable.store(true, Ordering::SeqCst);
    }

    /// Clears latched store unavailability after a successful store operation.
    fn mark_store_available(&self) {
        self.store_unavailable.store(false, Ordering::SeqCst);
    }

    /// Health slice for this surface. A latched store failure is re-probed here, so a recovered
    /// store reports `accepting` again even when no task request arrives to clear the latch.
    pub async fn health(&self) -> SwarmHealth {
        if let Some(pool) = &self.pool {
            if self.store_unavailable.load(Ordering::SeqCst)
                && sqlx::query("SELECT 1 FROM tasks LIMIT 1")
                    .fetch_optional(pool)
                    .await
                    .is_ok()
            {
                self.mark_store_available();
            }
        }
        let dispatch = if self.pool.is_none() || self.store_unavailable.load(Ordering::SeqCst) {
            "unavailable"
        } else if self.is_draining() {
            "draining"
        } else {
            "accepting"
        };
        SwarmHealth {
            dispatch: dispatch.to_string(),
            in_flight: self.in_flight(),
            max_in_flight: self.config.max_in_flight,
            drain_grace_s: self.config.drain_grace.as_secs(),
            refusals: self.refusals.load(Ordering::Relaxed),
        }
    }

    /// Validates a dispatch request at the boundary. Pure: no store access.
    fn validate(&self, req: &DispatchReq) -> Result<(), SwarmError> {
        if !valid_task_id(&req.task_id) {
            return Err(SwarmError::new(
                "E_INPUT",
                format!("invalid task_id {:?}", req.task_id),
            ));
        }
        if !valid_correlation_id(&req.correlation_id) {
            return Err(SwarmError::new(
                "E_INPUT",
                format!("invalid correlation_id {:?}", req.correlation_id),
            ));
        }
        if !valid_capability(&req.capability) {
            return Err(SwarmError::new(
                "E_INPUT",
                format!("invalid capability {:?}", req.capability),
            ));
        }
        if !valid_agent_id(&req.agent) {
            return Err(SwarmError::new(
                "E_INPUT",
                format!("invalid agent id {:?}", req.agent),
            ));
        }
        // No length caps: the planner and `TaskStore.create` have none (the request body limit bounds both).
        if req.title.is_empty() {
            return Err(SwarmError::new("E_INPUT", "title must not be empty"));
        }
        if !matches!(req.risk_class.as_str(), "low" | "medium" | "high") {
            return Err(SwarmError::new(
                "E_INPUT",
                format!("invalid risk_class {:?}", req.risk_class),
            ));
        }
        if !matches!(req.priority.as_str(), "P0" | "P1" | "P2" | "P3") {
            return Err(SwarmError::new(
                "E_INPUT",
                format!("invalid priority {:?}", req.priority),
            ));
        }
        // Capability/agent binding, mirroring the registry caller-scope
        // check: the named agent must exist and must offer the capability.
        let Some(binding) = self.agents.get(&req.agent) else {
            return Err(SwarmError::new(
                "E_POLICY",
                format!("unknown agent {}", req.agent),
            ));
        };
        if !binding.capabilities.iter().any(|c| c == &req.capability) {
            return Err(SwarmError::new(
                "E_POLICY",
                format!(
                    "agent {} does not offer capability {}",
                    req.agent, req.capability
                ),
            ));
        }
        // A requested post-creation transition is checked against the FSM
        // from PLANNED (where the creation walk lands) before anything is
        // written: an illegal move refuses the whole dispatch.
        if let Some(target) = &req.initial_transition {
            if !legal_transition("PLANNED", target) {
                return Err(SwarmError::new(
                    "E_CONTRACT",
                    format!("illegal transition PLANNED -> {target} for {}", req.task_id),
                ));
            }
        }
        Ok(())
    }

    /// Records one validated dispatch in the Task Store, walking
    /// CREATED -> VALIDATED -> PLANNED exactly as `orch_plan` does, each
    /// step with its audit row. A dispatch is reported successful only if
    /// the store holds the task at PLANNED (or the requested legal
    /// follow-on state).
    pub async fn dispatch(&self, req: &DispatchReq) -> Result<DispatchResp, SwarmError> {
        if self.is_draining() {
            let err = SwarmError::new(
                "E_DRAINING",
                format!(
                    "dispatch refused: swarm surface draining (grace {}s)",
                    self.config.drain_grace.as_secs()
                ),
            );
            self.record_refusal(&err);
            return Err(err);
        }
        let Some(pool) = &self.pool else {
            let err = SwarmError::new(
                "E_UNAVAILABLE",
                "dispatch failed closed: task store unavailable",
            );
            self.record_refusal(&err);
            return Err(err);
        };
        if let Err(err) = self.validate(req) {
            self.record_refusal(&err);
            // An illegal-transition refusal names a task, so it is also
            // audited in the store when the task already exists there.
            return Err(err);
        }
        // Bounded admission: refuse with a recorded reason at the bound,
        // never queue without limit or spawn past it.
        let in_flight = self.in_flight.fetch_add(1, Ordering::SeqCst) + 1;
        if self.is_draining() {
            self.in_flight.fetch_sub(1, Ordering::SeqCst);
            let err = SwarmError::new(
                "E_DRAINING",
                format!(
                    "dispatch refused: swarm surface draining (grace {}s)",
                    self.config.drain_grace.as_secs()
                ),
            );
            self.record_refusal(&err);
            return Err(err);
        }
        if in_flight > u64::from(self.config.max_in_flight) {
            self.in_flight.fetch_sub(1, Ordering::SeqCst);
            let err = SwarmError::new(
                "E_CAPACITY",
                format!(
                    "dispatch refused: swarm surface at capacity ({} in flight)",
                    self.config.max_in_flight
                ),
            );
            self.record_refusal(&err);
            return Err(err);
        }
        // Guard held across the await: dropping the future aborts
        // `record_dispatch` but still releases the slot via `Drop`.
        let _in_flight_guard = InFlightGuard {
            counter: &self.in_flight,
        };
        let result = self.record_dispatch(pool, req).await;
        drop(_in_flight_guard);
        match &result {
            Ok(_) => self.mark_store_available(),
            Err(err) if err.code == "E_UNAVAILABLE" => self.mark_store_unavailable(),
            Err(_) => {}
        }
        if let Err(err) = &result {
            self.record_refusal(err);
        }
        result
    }

    async fn record_dispatch(
        &self,
        pool: &SqlitePool,
        req: &DispatchReq,
    ) -> Result<DispatchResp, SwarmError> {
        let mut tx = pool
            .begin()
            .await
            .map_err(|_| SwarmError::new("E_UNAVAILABLE", "task store unavailable"))?;
        let now = now_s();
        let acceptance = serde_json::to_string(&req.acceptance).unwrap_or_else(|_| "[]".into());
        let inserted = sqlx::query(
            "INSERT INTO tasks (task_id, correlation_id, parent_id, dag_depth, capability, \
             agent_id, title, inputs, acceptance, budget, risk_class, priority, state, \
             depends_on, max_attempts, notes, created_at, updated_at) \
             VALUES (?, ?, NULL, 0, ?, ?, ?, '[]', ?, '{}', ?, ?, 'CREATED', '[]', 3, '{}', ?, ?)",
        )
        .bind(&req.task_id)
        .bind(&req.correlation_id)
        .bind(&req.capability)
        .bind(&req.agent)
        .bind(&req.title)
        .bind(&acceptance)
        .bind(&req.risk_class)
        .bind(&req.priority)
        .bind(now)
        .bind(now)
        .execute(&mut *tx)
        .await;
        if let Err(e) = inserted {
            let _ = tx.rollback().await;
            if e.as_database_error()
                .is_some_and(|d| d.is_unique_violation())
            {
                return Err(SwarmError::new(
                    "E_CONFLICT",
                    format!("task {} already exists", req.task_id),
                ));
            }
            return Err(SwarmError::new("E_UNAVAILABLE", "task store write failed"));
        }
        // Creation audit row (from_state NULL, as TaskStore.create logs) first
        // so AUTOINCREMENT order has CREATED before the walk.
        sqlx::query(
            "INSERT INTO transitions (task_id, from_state, to_state, actor, reason, ts) \
             VALUES (?, NULL, 'CREATED', 'system', 'created', ?)",
        )
        .bind(&req.task_id)
        .bind(now)
        .execute(&mut *tx)
        .await
        .map_err(|_| SwarmError::new("E_UNAVAILABLE", "task store write failed"))?;
        // The orch_plan creation walk, each step audited in `transitions`.
        let mut state = "CREATED";
        for (to, reason) in [
            ("VALIDATED", format!("brief validated by {}", req.agent)),
            (
                "PLANNED",
                "dispatched via gsd-server swarm surface".to_string(),
            ),
        ] {
            if !legal_transition(state, to) {
                let _ = tx.rollback().await;
                return Err(SwarmError::new(
                    "E_CONTRACT",
                    format!("illegal transition {state} -> {to} for {}", req.task_id),
                ));
            }
            let updated = sqlx::query(
                "UPDATE tasks SET state = ?, updated_at = ? WHERE task_id = ? AND state = ?",
            )
            .bind(to)
            .bind(now_s())
            .bind(&req.task_id)
            .bind(state)
            .execute(&mut *tx)
            .await
            .map_err(|_| SwarmError::new("E_UNAVAILABLE", "task store write failed"))?;
            if updated.rows_affected() != 1 {
                let _ = tx.rollback().await;
                return Err(SwarmError::new("E_UNAVAILABLE", "task store write failed"));
            }
            sqlx::query(
                "INSERT INTO transitions (task_id, from_state, to_state, actor, reason, ts) \
                 VALUES (?, ?, ?, ?, ?, ?)",
            )
            .bind(&req.task_id)
            .bind(state)
            .bind(to)
            .bind(&req.agent)
            .bind(&reason)
            .bind(now_s())
            .execute(&mut *tx)
            .await
            .map_err(|_| SwarmError::new("E_UNAVAILABLE", "task store write failed"))?;
            state = to;
        }
        if let Some(target) = &req.initial_transition {
            // A claim consumes an attempt, as in `TaskStore.transition`.
            let updated = sqlx::query(
                "UPDATE tasks SET state = ?, updated_at = ?, attempt = attempt + ? \
                 WHERE task_id = ? AND state = ?",
            )
            .bind(target)
            .bind(now_s())
            .bind(i64::from(target == "CLAIMED"))
            .bind(&req.task_id)
            .bind(state)
            .execute(&mut *tx)
            .await
            .map_err(|_| SwarmError::new("E_UNAVAILABLE", "task store write failed"))?;
            if updated.rows_affected() != 1 {
                let _ = tx.rollback().await;
                return Err(SwarmError::new("E_UNAVAILABLE", "task store write failed"));
            }
            sqlx::query(
                "INSERT INTO transitions (task_id, from_state, to_state, actor, reason, ts) \
                 VALUES (?, ?, ?, ?, 'initial transition requested at dispatch', ?)",
            )
            .bind(&req.task_id)
            .bind(state)
            .bind(target)
            .bind(&req.agent)
            .bind(now_s())
            .execute(&mut *tx)
            .await
            .map_err(|_| SwarmError::new("E_UNAVAILABLE", "task store write failed"))?;
            state = target;
        }
        tx.commit()
            .await
            .map_err(|_| SwarmError::new("E_UNAVAILABLE", "task store commit failed"))?;
        Ok(DispatchResp {
            task_id: req.task_id.clone(),
            state: state.to_string(),
        })
    }

    /// Attempts an FSM transition on an existing task. Legal moves are
    /// applied with an audit row; illegal moves are refused and the attempt
    /// is recorded in the surface refusal log (the store's audit table only
    /// holds applied transitions, matching `TaskStore.transition`, which
    /// raises before writing on an illegal move).
    ///
    /// `APPROVED`, `CHANGES_REQUESTED` and `RETRY` are refused: `TaskStore.transition` guards them
    /// with gate verdicts, the signing key, rework bookkeeping and retry budgets, none of which this
    /// surface can check. `CLAIMED` consumes an attempt and is refused past `max_attempts`.
    pub async fn transition(
        &self,
        task_id: &str,
        to_state: &str,
        reason: &str,
    ) -> Result<TaskResp, SwarmError> {
        let task = self.get_task(task_id).await?;
        if !legal_transition(&task.state, to_state) {
            let err = SwarmError::new(
                "E_CONTRACT",
                format!(
                    "illegal transition {} -> {to_state} for {task_id}",
                    task.state
                ),
            );
            self.record_refusal(&err);
            return Err(err);
        }
        let refusal = if matches!(to_state, "APPROVED" | "CHANGES_REQUESTED" | "RETRY") {
            Some(SwarmError::new(
                "E_POLICY",
                format!("{to_state} is guarded: use `orch_status --transition` for {task_id}"),
            ))
        } else if reason
            .strip_prefix(RETRY_EXHAUSTION_REASON)
            .is_some_and(|rest| rest.is_empty() || rest.starts_with(" for "))
        {
            Some(SwarmError::new(
                "E_CONTRACT",
                "reason is reserved for retry-budget exhaustion audit rows",
            ))
        } else {
            None
        };
        if let Some(err) = refusal {
            self.record_refusal(&err);
            return Err(err);
        }
        let actor = task
            .agent_id
            .clone()
            .unwrap_or_else(|| "system".to_string());
        let Some(pool) = &self.pool else {
            let err = SwarmError::new(
                "E_UNAVAILABLE",
                "transition failed closed: task store unavailable",
            );
            self.mark_store_unavailable();
            self.record_refusal(&err);
            return Err(err);
        };
        let mut tx = match pool.begin().await {
            Ok(tx) => tx,
            Err(_) => {
                let err = SwarmError::new("E_UNAVAILABLE", "task store unavailable");
                self.mark_store_unavailable();
                self.record_refusal(&err);
                return Err(err);
            }
        };
        let claim = i64::from(to_state == "CLAIMED");
        let cur = match sqlx::query(
            "UPDATE tasks SET state = ?, updated_at = ?, attempt = attempt + ? \
             WHERE task_id = ? AND state = ? AND (? = 0 OR attempt < max_attempts)",
        )
        .bind(to_state)
        .bind(now_s())
        .bind(claim)
        .bind(task_id)
        .bind(&task.state)
        .bind(claim)
        .execute(&mut *tx)
        .await
        {
            Ok(v) => v,
            Err(_) => {
                let err = SwarmError::new("E_UNAVAILABLE", "task store write failed");
                self.mark_store_unavailable();
                self.record_refusal(&err);
                return Err(err);
            }
        };
        if cur.rows_affected() != 1 {
            let exhausted = claim == 1
                && sqlx::query_scalar::<_, bool>(
                    "SELECT attempt >= max_attempts FROM tasks WHERE task_id = ? AND state = ?",
                )
                .bind(task_id)
                .bind(&task.state)
                .fetch_optional(&mut *tx)
                .await
                .ok()
                .flatten()
                    == Some(true);
            let _ = tx.rollback().await;
            self.mark_store_available();
            let err = if exhausted {
                SwarmError::new("E_POLICY", format!("max_attempts exceeded for {task_id}"))
            } else {
                SwarmError::new("E_CONFLICT", format!("concurrent transition on {task_id}"))
            };
            self.record_refusal(&err);
            return Err(err);
        }
        if sqlx::query(
            "INSERT INTO transitions (task_id, from_state, to_state, actor, reason, ts) \
             VALUES (?, ?, ?, ?, ?, ?)",
        )
        .bind(task_id)
        .bind(&task.state)
        .bind(to_state)
        .bind(&actor)
        .bind(reason)
        .bind(now_s())
        .execute(&mut *tx)
        .await
        .is_err()
        {
            let err = SwarmError::new("E_UNAVAILABLE", "task store write failed");
            self.mark_store_unavailable();
            self.record_refusal(&err);
            return Err(err);
        }
        if tx.commit().await.is_err() {
            let err = SwarmError::new("E_UNAVAILABLE", "task store commit failed");
            self.mark_store_unavailable();
            self.record_refusal(&err);
            return Err(err);
        }
        self.mark_store_available();
        self.get_task(task_id).await
    }

    /// Reads one task's state from the Task Store.
    pub async fn get_task(&self, task_id: &str) -> Result<TaskResp, SwarmError> {
        if !valid_task_id(task_id) {
            let err = SwarmError::new("E_INPUT", format!("invalid task_id {task_id:?}"));
            self.record_refusal(&err);
            return Err(err);
        }
        let Some(pool) = &self.pool else {
            let err = SwarmError::new(
                "E_UNAVAILABLE",
                "task read failed closed: task store unavailable",
            );
            self.mark_store_unavailable();
            self.record_refusal(&err);
            return Err(err);
        };
        let row: Option<TaskRowTuple> = match sqlx::query_as(
            "SELECT task_id, correlation_id, capability, agent_id, title, state, attempt, \
                 risk_class, priority, acceptance FROM tasks WHERE task_id = ?",
        )
        .bind(task_id)
        .fetch_optional(pool)
        .await
        {
            Ok(v) => {
                self.mark_store_available();
                v
            }
            Err(_) => {
                let err = SwarmError::new("E_UNAVAILABLE", "task store read failed");
                self.mark_store_unavailable();
                self.record_refusal(&err);
                return Err(err);
            }
        };
        let Some((
            task_id,
            correlation_id,
            capability,
            agent_id,
            title,
            state,
            attempt,
            risk_class,
            priority,
            acceptance,
        )) = row
        else {
            let err = SwarmError::new("E_NOT_FOUND", format!("unknown task {task_id}"));
            self.record_refusal(&err);
            return Err(err);
        };
        Ok(TaskResp {
            task_id,
            correlation_id,
            capability,
            agent_id,
            title,
            state,
            attempt,
            risk_class,
            priority,
            acceptance: serde_json::from_str(&acceptance).unwrap_or_else(|_| json!([])),
        })
    }
}

/// Serializes a swarm error as the surface's typed error body.
pub fn error_body(err: &SwarmError) -> Value {
    json!({ "error": err.message, "code": err.code })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn agents() -> HashMap<String, AgentBinding> {
        HashMap::from([(
            "A01".to_string(),
            AgentBinding {
                capabilities: vec!["plan.schedule".to_string()],
            },
        )])
    }

    fn req() -> DispatchReq {
        DispatchReq {
            task_id: "SWU-test-1".into(),
            correlation_id: "corr-1".into(),
            capability: "plan.schedule".into(),
            agent: "A01".into(),
            title: "test task".into(),
            acceptance: vec!["done".into()],
            risk_class: "low".into(),
            priority: "P2".into(),
            initial_transition: None,
        }
    }

    #[test]
    fn fsm_mirror_matches_python_table_edges() {
        assert!(legal_transition("CREATED", "VALIDATED"));
        assert!(!legal_transition("CREATED", "DONE"));
        assert!(legal_transition("PLANNED", "CLAIMED"));
        assert!(!legal_transition("PLANNED", "DONE"));
        assert!(!legal_transition("DONE", "PLANNED"));
        assert!(!legal_transition("CANCELLED", "CLAIMED"));
    }

    #[test]
    fn validation_refuses_bad_shapes_and_bindings() {
        let surface = SwarmSurface::unavailable(
            SwarmConfig {
                store_path: PathBuf::from("/nonexistent/tasks.db"),
                agents_path: PathBuf::from("/nonexistent/agents.json"),
                max_in_flight: 4,
                drain_grace: Duration::from_secs(30),
            },
            agents(),
        );
        assert!(surface.validate(&req()).is_ok());
        let mut bad = req();
        bad.task_id = "../escape".into();
        assert_eq!(surface.validate(&bad).unwrap_err().code, "E_INPUT");
        let mut bad = req();
        bad.capability = "code.write".into();
        assert_eq!(surface.validate(&bad).unwrap_err().code, "E_POLICY");
        let mut bad = req();
        bad.agent = "A99".into();
        assert_eq!(surface.validate(&bad).unwrap_err().code, "E_POLICY");
        let mut bad = req();
        bad.initial_transition = Some("DONE".into());
        assert_eq!(surface.validate(&bad).unwrap_err().code, "E_CONTRACT");
    }

    #[test]
    fn refusal_log_evicts_oldest_past_cap() {
        let surface = SwarmSurface::unavailable(
            SwarmConfig {
                store_path: PathBuf::from("/nonexistent/tasks.db"),
                agents_path: PathBuf::from("/nonexistent/agents.json"),
                max_in_flight: 4,
                drain_grace: Duration::from_secs(30),
            },
            agents(),
        );
        for i in 0..(MAX_REFUSAL_LOG_ENTRIES + 10) {
            surface.record_refusal(&SwarmError::new("E_INPUT", format!("refusal {i}")));
        }
        let log = surface.refusal_log();
        assert_eq!(log.len(), MAX_REFUSAL_LOG_ENTRIES);
        assert_eq!(
            surface.refusals.load(Ordering::Relaxed),
            (MAX_REFUSAL_LOG_ENTRIES + 10) as u64
        );
        assert!(log.iter().any(|r| r.contains("refusal 10")));
        assert!(!log.iter().any(|r| r.contains("refusal 0")));
    }

    #[test]
    fn in_flight_guard_releases_slot_on_drop() {
        // F-3: a dropped dispatch future must still release its slot.
        let counter = AtomicU64::new(1);
        let guard = InFlightGuard { counter: &counter };
        assert_eq!(counter.load(Ordering::SeqCst), 1);
        drop(guard);
        assert_eq!(counter.load(Ordering::SeqCst), 0);
    }

    #[test]
    fn refusal_log_truncates_oversized_reasons() {
        // F-4: caller-controlled fields echoed into a reason must not
        // blow up log memory; entries stay within the per-entry bound.
        let surface = SwarmSurface::unavailable(
            SwarmConfig {
                store_path: PathBuf::from("/nonexistent/tasks.db"),
                agents_path: PathBuf::from("/nonexistent/agents.json"),
                max_in_flight: 4,
                drain_grace: Duration::from_secs(30),
            },
            agents(),
        );
        let huge = "x".repeat(100_000);
        surface.record_refusal(&SwarmError::new("E_INPUT", huge));
        let log = surface.refusal_log();
        assert_eq!(log.len(), 1);
        assert!(log[0].len() <= MAX_REFUSAL_REASON_BYTES);
        assert_eq!(surface.refusals.load(Ordering::Relaxed), 1);
    }

    #[tokio::test]
    async fn draining_dispatch_releases_admission_slot() {
        let surface = SwarmSurface::unavailable(
            SwarmConfig {
                store_path: PathBuf::from("/nonexistent/tasks.db"),
                agents_path: PathBuf::from("/nonexistent/agents.json"),
                max_in_flight: 4,
                drain_grace: Duration::from_secs(30),
            },
            agents(),
        );
        surface.begin_drain();
        let err = surface.dispatch(&req()).await.unwrap_err();
        assert_eq!(err.code, "E_DRAINING");
        assert_eq!(surface.in_flight(), 0);
        assert_eq!(surface.wait_drained().await, 0);
    }

    #[tokio::test]
    async fn open_waits_out_another_opener_of_a_new_store() {
        use sqlx::Connection;

        let dir = std::env::temp_dir().join(format!("gsd-swarm-busy-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("scratch dir");
        let agents_path = dir.join("agents.json");
        std::fs::write(
            &agents_path,
            r#"{"agents":[{"id":"A01","capabilities":["plan.schedule"]}]}"#,
        )
        .expect("agents manifest");
        let store_path = dir.join("tasks.db");
        // A write lock on the store before it is in WAL mode: the mode switch is refused at once.
        let options = SqliteConnectOptions::new()
            .filename(&store_path)
            .create_if_missing(true);
        let mut holder = sqlx::SqliteConnection::connect_with(&options)
            .await
            .expect("holder connects");
        sqlx::query("BEGIN IMMEDIATE")
            .execute(&mut holder)
            .await
            .expect("write lock");
        let release = tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(200)).await;
            sqlx::query("ROLLBACK")
                .execute(&mut holder)
                .await
                .expect("release");
        });
        SwarmSurface::open(SwarmConfig {
            store_path,
            agents_path,
            max_in_flight: 4,
            drain_grace: Duration::from_millis(200),
        })
        .await
        .expect("surface opens once the lock is released");
        release.await.expect("holder task");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn get_task_latches_store_unavailable_and_success_clears() {
        let dir = std::env::temp_dir().join(format!(
            "gsd-swarm-latch-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir).expect("scratch dir");
        let agents_path = dir.join("agents.json");
        std::fs::write(
            &agents_path,
            r#"{"agents":[{"id":"A01","capabilities":["plan.schedule"]}]}"#,
        )
        .expect("agents manifest");
        let surface = SwarmSurface::open(SwarmConfig {
            store_path: dir.join("tasks.db"),
            agents_path,
            max_in_flight: 4,
            drain_grace: Duration::from_millis(200),
        })
        .await
        .expect("surface opens");
        assert_eq!(surface.health().await.dispatch, "accepting");
        {
            let pool = surface.pool.as_ref().unwrap();
            sqlx::query("DROP TABLE tasks")
                .execute(pool)
                .await
                .expect("drop tasks");
        }
        let err = surface.get_task("SWU-test-1").await.unwrap_err();
        assert_eq!(err.code, "E_UNAVAILABLE");
        assert_eq!(surface.health().await.dispatch, "unavailable");
        {
            let pool = surface.pool.as_ref().unwrap();
            for stmt in STORE_SCHEMA.split(';') {
                let stmt = stmt.trim();
                if !stmt.is_empty() {
                    sqlx::query(stmt).execute(pool).await.expect("schema init");
                }
            }
        }
        // No task operation: the health probe alone clears the latch.
        assert_eq!(surface.health().await.dispatch, "accepting");
        let err = surface.get_task("SWU-test-1").await.unwrap_err();
        assert_eq!(err.code, "E_NOT_FOUND");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn unavailable_store_fails_closed_and_records() {
        let surface = SwarmSurface::unavailable(
            SwarmConfig {
                store_path: PathBuf::from("/nonexistent/tasks.db"),
                agents_path: PathBuf::from("/nonexistent/agents.json"),
                max_in_flight: 4,
                drain_grace: Duration::from_secs(30),
            },
            agents(),
        );
        let err = surface.dispatch(&req()).await.unwrap_err();
        assert_eq!(err.code, "E_UNAVAILABLE");
        assert_eq!(err.status(), 503);
        assert_eq!(surface.refusal_log().len(), 1);
        assert_eq!(surface.health().await.dispatch, "unavailable");
    }
}
