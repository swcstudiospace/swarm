//! Multi-project state for the HTTP front end.
//!
//! Each project owns an independent [`ChatPool`], a [`BreakerRegistry`], the
//! pending-ticket map and the breaker guard around `open_thread`/`submit`.
//! HTTP handlers and the Rustler NIF layer (`crates/gsd-nif`) both drive a
//! [`Project`] through the same methods, so the circuit breaker and ticket
//! bookkeeping cannot drift between the two surfaces.

use std::collections::HashMap;
use std::fmt;
use std::sync::{Arc, Mutex, RwLock};
use std::time::{Duration, Instant};

use gsd_failure::{BreakerConfig, BreakerRegistry, BreakerSnapshot, CircuitState};

use crate::scope::{ProjectId, ProjectScope, ScopeAdmission};
use gsd_pool::{
    BudgetPort, BudgetRefusal, BudgetReservation, CancelReport, ChatError, ChatMessage, ChatPool,
    ChatRuntimeConfig, Completed, ShutdownReport, SubmitOutcome, Ticket,
};
use gsd_proto::gsd::v1::SubagentType;
use serde::Serialize;

/// The project that owns the legacy `/threads...` routes.
pub const DEFAULT_PROJECT: &str = "default";

/// Maximum live tickets retained per project.
const MAX_TICKETS: usize = 1024;

/// Default cap on the number of projects a registry tracks.
pub const DEFAULT_MAX_PROJECTS: usize = 64;

/// How long an unpolled ticket is retained before it is pruned.
const TICKET_TTL: Duration = Duration::from_secs(300);

/// Returns `true` when `s` is a safe id: non-empty, at most 128 bytes, and
/// only `[A-Za-z0-9_-]`. Rejects `..`, `/`, whitespace and control chars that
/// could traverse paths or spoof other threads.
pub fn valid_id(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 128
        && s.chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
}

/// Returns `true` when `name` is a safe project name: 1..=64 characters from
/// `[A-Za-z0-9._-]`, and neither `.` nor `..`.
pub fn valid_project_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 64
        && name != "."
        && name != ".."
        && name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
}

/// Budget port that accepts every reservation: used for projects created
/// without an explicit budget port.
pub struct AcceptAllBudget;

impl BudgetPort for AcceptAllBudget {
    fn reserve(&self, _reservation: &BudgetReservation) -> Result<(), BudgetRefusal> {
        Ok(())
    }

    fn release(&self, _reservation: &BudgetReservation) -> Result<(), BudgetRefusal> {
        Ok(())
    }
}

/// Configuration for a [`ProjectRegistry`] and every project it creates.
#[derive(Clone)]
pub struct ProjectConfig {
    /// Pool runtime configuration used for every project.
    pub runtime: ChatRuntimeConfig,
    /// Circuit-breaker thresholds for every project.
    pub breaker: BreakerConfig,
    /// Budget port; `None` uses [`AcceptAllBudget`].
    pub budget: Option<Arc<dyn BudgetPort>>,
    /// Largest number of projects the registry tracks (default 64); creating a
    /// project beyond the cap is refused and read-only lookups never create one.
    pub max_projects: usize,
}

impl fmt::Debug for ProjectConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ProjectConfig")
            .field("runtime", &self.runtime)
            .field("breaker", &self.breaker)
            .field("budget", &self.budget.as_ref().map(|_| "<BudgetPort>"))
            .field("max_projects", &self.max_projects)
            .finish()
    }
}

impl Default for ProjectConfig {
    fn default() -> Self {
        Self {
            runtime: ChatRuntimeConfig::default(),
            breaker: BreakerConfig::default(),
            budget: None,
            max_projects: DEFAULT_MAX_PROJECTS,
        }
    }
}

/// Errors returned by [`Project`] and [`ProjectRegistry`] operations.
#[derive(Debug)]
pub enum ProjectError {
    /// The project's circuit breaker is open; retry after `retry_after_ms`.
    CircuitOpen {
        /// Remaining cooldown time, in milliseconds.
        retry_after_ms: u64,
    },
    /// A pool operation failed.
    Pool(Box<ChatError>),
    /// A caller-supplied id or project name was invalid.
    InvalidInput(String),
    /// The project already holds [`MAX_TICKETS`] live tickets.
    TooManyTickets,
    /// The registry already tracks its `max_projects` projects.
    TooManyProjects,
    /// A scope handle authorized a different project than the requested one.
    CrossProject {
        /// Project the scope authorizes.
        expected: String,
        /// Project that was requested.
        actual: String,
    },
    /// A filesystem path escaped the canonical project root (symlink or traversal).
    ScopeEscape(String),
}

impl ProjectError {
    /// Wire-coded error text (`"E-XXX: message"`) shared by HTTP and NIF callers.
    pub fn message(&self) -> String {
        match self {
            ProjectError::CircuitOpen { retry_after_ms } => {
                format!("E-CIRCUIT: circuit breaker open (retry after {retry_after_ms} ms)")
            }
            ProjectError::InvalidInput(message) => format!("E-INPUT: {message}"),
            ProjectError::TooManyTickets => "E-CAPACITY: too many pending tickets".to_string(),
            ProjectError::TooManyProjects => "E-CAPACITY: too many projects".to_string(),
            ProjectError::CrossProject { expected, actual } => format!(
                "E-POLICY: cross-project access denied (scope {expected}, requested {actual})"
            ),
            ProjectError::ScopeEscape(message) => {
                format!("E-POLICY: scope path escape rejected: {message}")
            }
            ProjectError::Pool(err) => {
                let code = match err.as_ref() {
                    ChatError::UnknownThread(_) | ChatError::UnknownMessage { .. } => "E-NOTFOUND",
                    ChatError::ThreadExists(_) => "E-CONFLICT",
                    ChatError::Capacity { .. }
                    | ChatError::QueueFull { .. }
                    | ChatError::ShuttingDown => "E-CAPACITY",
                    ChatError::Unauthorized(_) => "E-POLICY",
                    ChatError::TooLarge(_)
                    | ChatError::InvalidBudget(_)
                    | ChatError::InvalidConfig(_) => "E-INPUT",
                    _ => "E-INTERNAL",
                };
                format!("{code}: {err}")
            }
        }
    }
}

impl fmt::Display for ProjectError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message())
    }
}

/// Outcome of polling a message ticket.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TicketStatus {
    /// The project holds no ticket for that thread/message pair.
    Unknown,
    /// The message is queued or in flight.
    Pending,
    /// The executor returned this payload.
    Ok(String),
    /// The message failed with this error text.
    Failed(String),
    /// The message was cancelled.
    Cancelled,
}

/// One stored ticket plus when it was accepted, for TTL eviction.
#[derive(Debug)]
pub struct TicketEntry {
    /// Ticket to poll for the outcome.
    pub ticket: Ticket,
    /// Acceptance time, used for TTL eviction.
    pub created_at: Instant,
}

/// Serialized summary of one project: circuit state plus live ticket count.
#[derive(Debug, Clone, Serialize)]
pub struct ProjectSummary {
    /// Project name.
    pub name: String,
    /// Circuit state (`closed`, `open`, `half_open`).
    pub state: CircuitState,
    /// Consecutive failures while closed.
    pub consecutive_failures: u32,
    /// Total recorded failures.
    pub failures_total: u64,
    /// Total recorded successes.
    pub successes_total: u64,
    /// Total denied admissions while open or awaiting a trial.
    pub rejections_total: u64,
    /// Remaining cooldown time in milliseconds (`0` when not open).
    pub remaining_cooldown_ms: u64,
    /// Number of live tickets held by the project.
    pub live_tickets: usize,
}

/// One isolated project: pool, breaker, ticket map.
pub struct Project {
    /// Project name (also the breaker key).
    pub name: String,
    /// Admission-minted scope handle for this project's resources.
    scope: ProjectScope,
    /// The project's chat-thread pool.
    pub pool: Arc<ChatPool>,
    /// The project's circuit breaker.
    pub breaker: BreakerRegistry,
    /// Pending tickets keyed by `(thread_id, msg_id)`.
    pub tickets: Mutex<HashMap<(String, String), TicketEntry>>,
}

/// Returns `true` when a pool error reflects a failing dependency (counts toward
/// tripping the breaker); every other error proves the pool answered and is
/// recorded as a success.
fn is_failure_class(err: &ChatError) -> bool {
    matches!(
        err,
        ChatError::Capacity { .. }
            | ChatError::QueueFull { .. }
            | ChatError::ShuttingDown
            | ChatError::Panicked(_)
            | ChatError::Governor(_)
            | ChatError::WorkerSpawn(_)
    )
}

/// Evicts TTL-expired tickets, and completed tickets under cap pressure.
fn prune_tickets(map: &mut HashMap<(String, String), TicketEntry>) {
    let now = Instant::now();
    map.retain(|_, entry| now.duration_since(entry.created_at) < TICKET_TTL);
    if map.len() >= MAX_TICKETS {
        map.retain(|_, entry| entry.ticket.wait(Duration::ZERO).is_none());
    }
}

impl Project {
    /// The admission-minted scope handle authorizing access to this project's resources.
    pub fn scope(&self) -> &ProjectScope {
        &self.scope
    }

    /// Admits one call through the project's circuit breaker.
    pub fn authorize_requested(&self, requested: &str) -> Result<(), ProjectError> {
        let id = ProjectId::parse(requested)?;
        self.scope.authorize(&id)
    }

    fn guard(&self) -> Result<(), ProjectError> {
        self.authorize_requested(&self.name.clone())?;
        if self.breaker.allow(self.scope.project_name()) {
            Ok(())
        } else {
            Err(ProjectError::CircuitOpen {
                retry_after_ms: self.breaker.retry_after_ms(&self.name),
            })
        }
    }

    /// Records a pool error: failure-class errors trip the breaker; others
    /// record a success because the dependency answered.
    fn record_pool_error(&self, err: &ChatError) {
        if is_failure_class(err) {
            self.breaker.record_failure(&self.name);
        } else {
            self.breaker.record_success(&self.name);
        }
    }

    /// Opens a chat thread on this project.
    pub fn open_thread(&self, thread_id: &str, subagent_type: &str) -> Result<(), ProjectError> {
        if !valid_id(thread_id) || !valid_id(subagent_type) {
            return Err(ProjectError::InvalidInput("invalid id".to_string()));
        }
        self.guard()?;
        match self.pool.open_thread(
            thread_id,
            SubagentType {
                value: subagent_type.to_string(),
            },
        ) {
            Ok(()) => {
                self.breaker.record_success(&self.name);
                Ok(())
            }
            Err(err) => {
                self.record_pool_error(&err);
                Err(ProjectError::Pool(Box::new(err)))
            }
        }
    }

    /// Submits a message to a thread on this project, storing its ticket.
    pub fn submit(
        &self,
        thread_id: &str,
        msg_id: &str,
        session_id: &str,
        payload: &str,
    ) -> Result<SubmitOutcome, ProjectError> {
        if !valid_id(thread_id) || !valid_id(msg_id) || !valid_id(session_id) {
            return Err(ProjectError::InvalidInput("invalid id".to_string()));
        }
        // Hold the tickets lock across prune + cap check + submit + insert so the
        // cap check and the insert are atomic. The ticket-cap refusal happens
        // before the breaker guard so it never consumes a half-open trial.
        let mut tickets = self.tickets.lock().unwrap();
        prune_tickets(&mut tickets);
        let key = (thread_id.to_string(), msg_id.to_string());
        if !tickets.contains_key(&key) && tickets.len() >= MAX_TICKETS {
            return Err(ProjectError::TooManyTickets);
        }
        self.guard()?;
        let msg = ChatMessage::new(
            msg_id.to_string(),
            thread_id.to_string(),
            session_id.to_string(),
            payload.as_bytes().to_vec(),
        );
        match self.pool.submit(msg) {
            Ok(submitted) => {
                self.breaker.record_success(&self.name);
                if let Some(ticket) = submitted.ticket {
                    tickets.insert(
                        key,
                        TicketEntry {
                            ticket,
                            created_at: Instant::now(),
                        },
                    );
                }
                Ok(submitted.outcome)
            }
            Err(err) => {
                self.record_pool_error(&err);
                Err(ProjectError::Pool(Box::new(err)))
            }
        }
    }

    /// Polls a message ticket without blocking.
    pub fn poll(&self, thread_id: &str, msg_id: &str) -> Result<TicketStatus, ProjectError> {
        if !valid_id(thread_id) || !valid_id(msg_id) {
            return Err(ProjectError::InvalidInput("invalid id".to_string()));
        }
        let key = (thread_id.to_string(), msg_id.to_string());
        let ticket = {
            let tickets = self.tickets.lock().unwrap();
            tickets.get(&key).map(|entry| entry.ticket.clone())
        };
        let Some(ticket) = ticket else {
            return Ok(TicketStatus::Unknown);
        };
        match ticket.wait(Duration::ZERO) {
            None => Ok(TicketStatus::Pending),
            Some(Completed::Ok(bytes)) => {
                self.tickets.lock().unwrap().remove(&key);
                self.breaker.record_success(&self.name);
                Ok(TicketStatus::Ok(
                    String::from_utf8_lossy(&bytes).into_owned(),
                ))
            }
            Some(Completed::Failed(err)) => {
                self.tickets.lock().unwrap().remove(&key);
                self.record_pool_error(&err);
                Ok(TicketStatus::Failed(err.to_string()))
            }
            Some(Completed::Cancelled) => {
                self.tickets.lock().unwrap().remove(&key);
                Ok(TicketStatus::Cancelled)
            }
        }
    }

    /// Cancels every queued and in-flight message on a thread.
    pub fn cancel_thread(&self, thread_id: &str) -> Result<CancelReport, ProjectError> {
        if !valid_id(thread_id) {
            return Err(ProjectError::InvalidInput("invalid id".to_string()));
        }
        match self.pool.cancel_thread(thread_id) {
            Ok(report) => {
                self.tickets
                    .lock()
                    .unwrap()
                    .retain(|(tid, _), _| tid != thread_id);
                Ok(report)
            }
            Err(err) => Err(ProjectError::Pool(Box::new(err))),
        }
    }

    /// Cancels every message of the thread and closes the thread when idle, returning the
    /// cancel report. A signalled in-flight message can leave the thread open until it
    /// finishes; the report still accounts for every cancelled or signalled message.
    pub fn delete_thread(&self, thread_id: &str) -> Result<CancelReport, ProjectError> {
        if !valid_id(thread_id) {
            return Err(ProjectError::InvalidInput("invalid id".to_string()));
        }
        let report = self
            .pool
            .cancel_thread(thread_id)
            .map_err(|err| ProjectError::Pool(Box::new(err)))?;
        self.tickets
            .lock()
            .unwrap()
            .retain(|(tid, _), _| tid != thread_id);
        match self.pool.close_thread(thread_id) {
            Ok(()) | Err(ChatError::ThreadBusy(_)) => {}
            Err(err) => return Err(ProjectError::Pool(Box::new(err))),
        }
        Ok(report)
    }

    /// Current circuit-breaker snapshot for this project.
    pub fn circuit(&self) -> BreakerSnapshot {
        self.breaker.snapshot(&self.name)
    }

    /// Resets this project's circuit breaker to closed with zeroed counters.
    pub fn reset_circuit(&self) {
        self.breaker.reset(&self.name);
    }

    /// Summary used by `GET /v1/projects` and the NIF `list_projects`.
    pub fn summary(&self) -> ProjectSummary {
        let snapshot = self.circuit();
        ProjectSummary {
            name: self.name.clone(),
            state: snapshot.state,
            consecutive_failures: snapshot.consecutive_failures,
            failures_total: snapshot.failures_total,
            successes_total: snapshot.successes_total,
            rejections_total: snapshot.rejections_total,
            remaining_cooldown_ms: snapshot.remaining_cooldown_ms,
            live_tickets: self.tickets.lock().unwrap().len(),
        }
    }
}

/// Registry of isolated projects sharing one [`ProjectConfig`].
#[derive(Clone)]
pub struct ProjectRegistry {
    config: ProjectConfig,
    admission: ScopeAdmission,
    projects: Arc<RwLock<HashMap<String, Arc<Project>>>>,
}

impl ProjectRegistry {
    /// Creates a registry and eagerly builds the [`DEFAULT_PROJECT`].
    pub fn new(config: ProjectConfig) -> Result<Self, ChatError> {
        let registry = Self {
            config,
            admission: ScopeAdmission::new(),
            projects: Arc::new(RwLock::new(HashMap::new())),
        };
        let default = registry.build_project(DEFAULT_PROJECT)?;
        registry
            .projects
            .write()
            .unwrap()
            .insert(DEFAULT_PROJECT.to_string(), default);
        Ok(registry)
    }

    /// Wraps an existing pool as the [`DEFAULT_PROJECT`]. New projects the registry creates
    /// inherit the pool's runtime configuration and budget port, plus `breaker`.
    pub fn with_pool(pool: Arc<ChatPool>, breaker: BreakerConfig) -> Self {
        let runtime = pool.runtime_config().clone();
        let budget = pool.budget_port();
        let admission = ScopeAdmission::new();
        let default_id =
            ProjectId::parse(DEFAULT_PROJECT).expect("DEFAULT_PROJECT is a valid project name");
        let scope = admission.admit(default_id);
        let project = Arc::new(Project {
            name: scope.project_name().to_string(),
            scope,
            pool,
            breaker: BreakerRegistry::new(breaker),
            tickets: Mutex::new(HashMap::new()),
        });
        let mut projects = HashMap::new();
        projects.insert(DEFAULT_PROJECT.to_string(), project);
        Self {
            config: ProjectConfig {
                runtime,
                breaker,
                budget: Some(budget),
                max_projects: DEFAULT_MAX_PROJECTS,
            },
            admission,
            projects: Arc::new(RwLock::new(projects)),
        }
    }

    /// Builds a fresh project from the registry configuration.
    fn build_project(&self, name: &str) -> Result<Arc<Project>, ChatError> {
        let budget: Arc<dyn BudgetPort> = self
            .config
            .budget
            .clone()
            .unwrap_or_else(|| Arc::new(AcceptAllBudget));
        let pool = Arc::new(ChatPool::new(self.config.runtime.clone(), budget)?);
        let id = ProjectId::parse(name).map_err(|err| ChatError::InvalidConfig(err.message()))?;
        let scope = self.admission.admit(id);
        Ok(Arc::new(Project {
            name: scope.project_name().to_string(),
            scope,
            pool,
            breaker: BreakerRegistry::new(self.config.breaker),
            tickets: Mutex::new(HashMap::new()),
        }))
    }

    /// Returns the project named `name`, creating it on first use.
    pub fn get_or_create(&self, name: &str) -> Result<Arc<Project>, ProjectError> {
        let id = ProjectId::parse(name)?;
        let name = id.as_str();
        if let Some(project) = self.projects.read().unwrap().get(name) {
            return Ok(project.clone());
        }
        let mut projects = self.projects.write().unwrap();
        if let Some(project) = projects.get(name) {
            return Ok(project.clone());
        }
        if projects.len() >= self.config.max_projects.max(1) {
            return Err(ProjectError::TooManyProjects);
        }
        let project = self
            .build_project(name)
            .map_err(|err| ProjectError::Pool(Box::new(err)))?;
        projects.insert(name.to_string(), project.clone());
        Ok(project)
    }

    /// Returns the project named `name` when it exists.
    pub fn get(&self, name: &str) -> Option<Arc<Project>> {
        self.projects.read().unwrap().get(name).cloned()
    }

    /// Lists every project summary, sorted by name.
    pub fn list(&self) -> Vec<ProjectSummary> {
        let mut summaries: Vec<ProjectSummary> = self
            .projects
            .read()
            .unwrap()
            .values()
            .map(|project| project.summary())
            .collect();
        summaries.sort_by(|a, b| a.name.cmp(&b.name));
        summaries
    }

    /// Removes a non-default project; returns whether it existed.
    pub fn remove(&self, name: &str) -> bool {
        if name == DEFAULT_PROJECT {
            return false;
        }
        self.projects.write().unwrap().remove(name).is_some()
    }

    /// Number of projects currently tracked.
    pub fn len(&self) -> usize {
        self.projects.read().unwrap().len()
    }

    /// Whether the registry tracks no projects.
    pub fn is_empty(&self) -> bool {
        self.projects.read().unwrap().is_empty()
    }

    /// Sorted names of projects whose circuit breaker is currently open.
    pub fn open_breakers(&self) -> Vec<String> {
        let projects = self.projects.read().unwrap();
        let mut open: Vec<String> = projects
            .values()
            .filter(|project| project.breaker.state(&project.name) == CircuitState::Open)
            .map(|project| project.name.clone())
            .collect();
        open.sort();
        open
    }

    /// Shuts every project's pool down concurrently with `grace`, returning each report with
    /// its project name. Pools drain in parallel, so total shutdown latency is about one grace
    /// period rather than one per project.
    pub fn shutdown_all(&self, grace: Duration) -> Vec<(String, ShutdownReport)> {
        let mut projects: Vec<Arc<Project>> =
            self.projects.read().unwrap().values().cloned().collect();
        projects.sort_by(|a, b| a.name.cmp(&b.name));
        std::thread::scope(|scope| {
            let handles: Vec<_> = projects
                .iter()
                .map(|project| {
                    let pool = Arc::clone(&project.pool);
                    let name = project.name.clone();
                    scope.spawn(move || (name, pool.shutdown(grace)))
                })
                .collect();
            handles
                .into_iter()
                .filter_map(|handle| handle.join().ok())
                .collect()
        })
    }
}
