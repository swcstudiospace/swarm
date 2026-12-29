//! HTTP front end for [`ChatPool`].
//!
//! A thin translation layer: each route maps to one pool call and each pool
//! error to one HTTP status. Tickets from [`ChatPool::submit`] are held in
//! server state keyed by `(thread_id, msg_id)` so a later `GET` can poll the
//! outcome. This crate reads no signing keys and no key material of any kind;
//! it only ever talks to the pool.

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use axum::{
    extract::{rejection::JsonRejection, Path, Request, State},
    http::{header, HeaderMap, HeaderValue, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{delete, get, post},
    Json, Router,
};
use gsd_failure::BreakerConfig;
use gsd_pool::{ChatError, ChatPool};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::sync::Semaphore;

pub mod projects;
pub mod scope;
pub mod swarm_surface;

pub use projects::{
    valid_id, valid_project_name, AcceptAllBudget, Project, ProjectConfig, ProjectError,
    ProjectRegistry, ProjectSummary, TicketStatus, DEFAULT_PROJECT,
};
use swarm_surface::InFlightGuard;
pub use swarm_surface::{SwarmConfig, SwarmSurface};

/// Request body for `POST /threads`.
#[derive(Debug, Deserialize)]
pub struct OpenThreadReq {
    /// Caller-supplied thread id.
    pub id: String,
    /// Subagent type the thread runs.
    pub subagent_type: String,
}

/// Request body for `POST /threads/{id}/messages`.
#[derive(Debug, Deserialize)]
pub struct SubmitReq {
    /// Caller-supplied message id, unique per thread.
    pub msg_id: String,
    /// Session the thread belongs to; budget reservations are charged to it.
    pub session_id: String,
    /// Opaque payload. The pool's built-in executor returns it unchanged.
    pub payload: String,
}

/// Response body for `GET /health`.
#[derive(Debug, Serialize)]
pub struct HealthResp {
    /// Always `"ok"` while the server is up.
    pub status: String,
    /// Swarm-surface state (PR-1): dispatch-accepting vs draining, in-flight
    /// count and configured limits. Omitted when the router carries no swarm
    /// surface (chat-only in-process routers keep the original body shape).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub swarm: Option<swarm_surface::SwarmHealth>,
}

/// Response body for `GET /ready` (readiness, distinct from liveness `/health`).
#[derive(Debug, Serialize)]
pub struct ReadyResp {
    /// `"ready"` when no project circuit is open, `"degraded"` otherwise.
    pub status: &'static str,
    /// Whether at least one project circuit breaker is open.
    pub degraded: bool,
    /// Sorted names of projects whose circuit breaker is open.
    pub open_circuits: Vec<String>,
    /// Number of projects currently tracked by the registry.
    pub projects: usize,
}

/// Request body for `POST /swarm/tasks/{id}/transition`.
#[derive(Debug, Deserialize)]
pub struct TransitionReq {
    /// Target task state in the Task Store FSM.
    pub to_state: String,
    /// Optional human-readable reason recorded with the transition.
    #[serde(default)]
    pub reason: String,
}

/// Response body for a created thread.
#[derive(Debug, Serialize)]
pub struct CreatedThreadResp {
    /// The opened thread id.
    pub id: String,
}

/// Response body for an accepted message submission.
#[derive(Debug, Serialize)]
pub struct SubmitResp {
    /// The submitted message id.
    pub msg_id: String,
    /// The thread the message was submitted to.
    pub thread_id: String,
    /// Name of the [`SubmitOutcome`] variant (`"Enqueued"` or `"AlreadyAccepted"`).
    pub outcome: String,
}

/// One message named in a [`CancelResp`](gsd_pool::CancelReport) report.
#[derive(Debug, Serialize)]
pub struct MessageRefResp {
    /// Thread the message belonged to.
    pub thread_id: String,
    /// Message id on that thread.
    pub msg_id: String,
}

/// Response body for `DELETE /threads/{id}`: the [`gsd_pool::CancelReport`]
/// fields, serialized.
#[derive(Debug, Serialize)]
pub struct CancelResp {
    /// Queued messages removed from the thread, in queue order.
    pub removed: Vec<MessageRefResp>,
    /// In-flight messages whose cancel token was set.
    pub signalled: Vec<MessageRefResp>,
}

/// Hard upper bound on `ServerConfig::max_in_flight`; larger requests are
/// rejected by [`ServerConfig::validate`] so a typo cannot disable admission.
pub const MAX_IN_FLIGHT_CAP: usize = 65_536;

/// Admission and timeout limits for the HTTP front end.
///
/// Concurrency model: handlers run on the tokio multi-thread runtime; blocking
/// pool calls use `spawn_blocking`. `max_in_flight` bounds concurrently
/// admitted requests (everything except `GET /health`); the next request is
/// refused immediately with `503` + `Retry-After` instead of queueing without
/// bound. Per-thread message ordering is owned by `gsd_pool` (a thread's queue
/// is FIFO); the server adds no reordering.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ServerConfig {
    /// Maximum concurrently admitted requests.
    pub max_in_flight: usize,
    /// Per-request deadline; exceeded requests answer `504`.
    pub request_timeout: Duration,
}

impl Default for ServerConfig {
    fn default() -> Self {
        Self {
            max_in_flight: 256,
            request_timeout: Duration::from_secs(30),
        }
    }
}

impl ServerConfig {
    /// Rejects a config that would disable admission or time out instantly.
    pub fn validate(&self) -> Result<(), String> {
        if self.max_in_flight == 0 || self.max_in_flight > MAX_IN_FLIGHT_CAP {
            return Err(format!(
                "max_in_flight must be in 1..={MAX_IN_FLIGHT_CAP}, got {}",
                self.max_in_flight
            ));
        }
        if self.request_timeout.is_zero() {
            return Err("request_timeout must be non-zero".into());
        }
        Ok(())
    }
}

/// Monotonic request counters exposed by `GET /v1/metrics`.
#[derive(Default)]
struct Metrics {
    admitted: AtomicU64,
    rejected: AtomicU64,
    in_flight: AtomicU64,
    completed: AtomicU64,
    timed_out: AtomicU64,
}

/// Server state shared by every route.
#[derive(Clone)]
struct AppState {
    metrics: Arc<Metrics>,
    admission: Arc<Semaphore>,
    config: ServerConfig,
    registry: Arc<ProjectRegistry>,
    /// Swarm dispatch surface; `None` on chat-only routers.
    swarm: Option<Arc<SwarmSurface>>,
    /// Bearer token required on every route except `GET /health`.
    /// `None` disables auth (localhost dev only); production sets it.
    token: Option<Arc<String>>,
}

/// Builds the HTTP router around `pool`, reading the bearer token from
/// `GSD_SERVER_TOKEN` when set. In-process tests use this; the standalone
/// binary uses [`router_with_token`] and fails fast when the token is unset
/// or empty. Callers that need a hard auth guarantee should prefer
/// [`router_with_token`] with an explicit token so a missing credential
/// fails fast rather than serving unauthenticated.
pub fn router(pool: Arc<ChatPool>) -> Router {
    let token = std::env::var("GSD_SERVER_TOKEN")
        .ok()
        .filter(|s| !s.is_empty())
        .map(Arc::new);
    router_with_token(pool, token)
}

/// Builds the HTTP router around `pool`, requiring `Authorization: Bearer
/// <token>` on every route except `GET /health` when `token` is `Some`.
/// Pass `None` only for in-process tests; the standalone binary always
/// requires a token so no local process can spoof or read other threads.
pub fn router_with_token(pool: Arc<ChatPool>, token: Option<Arc<String>>) -> Router {
    router_with_config(pool, token, ServerConfig::default())
}

/// Like [`router_with_token`] with explicit admission/timeout limits.
///
/// # Panics
/// Panics when `config` fails [`ServerConfig::validate`]; the binary validates
/// first so this only fires on programmer error.
pub fn router_with_config(
    pool: Arc<ChatPool>,
    token: Option<Arc<String>>,
    config: ServerConfig,
) -> Router {
    let registry = Arc::new(ProjectRegistry::with_pool(pool, BreakerConfig::default()));
    router_with_projects(registry, token, config)
}

/// Builds the HTTP router around `pool` with an optional swarm dispatch
/// surface (`POST /swarm/dispatch`, `GET /swarm/tasks/:id`, and the swarm
/// slice of `GET /health`) when `swarm` is `Some`. Bearer auth applies to the
/// swarm routes unchanged.
///
/// # Panics
/// Panics when `config` fails [`ServerConfig::validate`].
pub fn router_with_swarm(
    pool: Arc<ChatPool>,
    token: Option<Arc<String>>,
    config: ServerConfig,
    swarm: Option<Arc<SwarmSurface>>,
) -> Router {
    let registry = Arc::new(ProjectRegistry::with_pool(pool, BreakerConfig::default()));
    router_with_projects_and_swarm(registry, token, config, swarm)
}

/// Builds the HTTP router around a multi-project registry.
///
/// The legacy `/threads...` routes operate on [`DEFAULT_PROJECT`]; the
/// `/v1/projects/:project/...` routes address any project (created on first
/// use) and expose the per-project circuit breaker.
///
/// # Panics
/// Panics when `config` fails [`ServerConfig::validate`].
pub fn router_with_projects(
    registry: Arc<ProjectRegistry>,
    token: Option<Arc<String>>,
    config: ServerConfig,
) -> Router {
    router_with_projects_and_swarm(registry, token, config, None)
}

/// Builds the HTTP router around a multi-project registry and an optional
/// swarm dispatch surface.
///
/// # Panics
/// Panics when `config` fails [`ServerConfig::validate`].
pub fn router_with_projects_and_swarm(
    registry: Arc<ProjectRegistry>,
    token: Option<Arc<String>>,
    config: ServerConfig,
    swarm: Option<Arc<SwarmSurface>>,
) -> Router {
    config.validate().expect("invalid ServerConfig");
    let state = AppState {
        metrics: Arc::new(Metrics::default()),
        admission: Arc::new(Semaphore::new(config.max_in_flight)),
        config,
        registry,
        swarm,
        token,
    };
    let mut app = Router::new()
        .route("/health", get(health))
        .route("/ready", get(ready))
        .route("/threads", post(create_thread))
        .route("/threads/:id/messages", post(submit_message))
        .route("/threads/:id/messages/:msg_id/result", get(get_result))
        .route("/threads/:id", delete(delete_thread))
        .route("/v1/metrics", get(metrics))
        .route("/v1/projects", get(list_projects))
        .route("/v1/projects/:project", delete(delete_project))
        .route(
            "/v1/projects/:project/threads",
            post(create_thread_in_project),
        )
        .route(
            "/v1/projects/:project/threads/:id/messages",
            post(submit_message_in_project),
        )
        .route(
            "/v1/projects/:project/threads/:id/messages/:msg_id/result",
            get(get_result_in_project),
        )
        .route(
            "/v1/projects/:project/threads/:id",
            delete(delete_thread_in_project),
        )
        .route("/v1/projects/:project/circuit", get(get_circuit))
        .route("/v1/projects/:project/circuit/reset", post(reset_circuit))
        .route("/swarm/tasks/:id/transition", post(swarm_transition));
    if state.swarm.is_some() {
        app = app
            .route("/swarm/dispatch", post(swarm_dispatch))
            .route("/swarm/tasks/:id", get(swarm_get_task));
    }
    app.layer(middleware::from_fn_with_state(state.clone(), admit))
        .with_state(state)
}

/// Admission middleware: bounded concurrency plus a per-request deadline.
/// `GET /health` and `GET /ready` bypass it so probes still answer under load.
async fn admit(State(state): State<AppState>, req: Request, next: Next) -> Response {
    if matches!(req.uri().path(), "/health" | "/ready") {
        return next.run(req).await;
    }
    let Ok(permit) = state.admission.clone().try_acquire_owned() else {
        state.metrics.rejected.fetch_add(1, Ordering::Relaxed);
        let mut resp = (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({ "error": "server at capacity" })),
        )
            .into_response();
        resp.headers_mut()
            .insert(header::RETRY_AFTER, HeaderValue::from_static("1"));
        return resp;
    };
    state.metrics.admitted.fetch_add(1, Ordering::Relaxed);
    state.metrics.in_flight.fetch_add(1, Ordering::Relaxed);
    // A client disconnect drops this future mid-await: the guard still releases the gauge.
    let gauge = InFlightGuard {
        counter: &state.metrics.in_flight,
    };
    let outcome = tokio::time::timeout(state.config.request_timeout, next.run(req)).await;
    drop(gauge);
    drop(permit);
    match outcome {
        Ok(resp) => {
            state.metrics.completed.fetch_add(1, Ordering::Relaxed);
            resp
        }
        Err(_) => {
            state.metrics.timed_out.fetch_add(1, Ordering::Relaxed);
            (
                StatusCode::GATEWAY_TIMEOUT,
                Json(json!({ "error": "request timed out" })),
            )
                .into_response()
        }
    }
}

/// `GET /v1/metrics`: monotonic counters plus the current in-flight gauge.
async fn metrics(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, (StatusCode, Json<Value>)> {
    if let Some(resp) = check_auth(&state, &headers) {
        return Err(resp);
    }
    let m = &state.metrics;
    Ok(Json(json!({
        "admitted": m.admitted.load(Ordering::Relaxed),
        "rejected": m.rejected.load(Ordering::Relaxed),
        "in_flight": m.in_flight.load(Ordering::Relaxed),
        "completed": m.completed.load(Ordering::Relaxed),
        "timed_out": m.timed_out.load(Ordering::Relaxed),
        "max_in_flight": state.config.max_in_flight,
    })))
}

/// Checks `Authorization: Bearer <token>` when the server requires a token.
/// Returns `Some(response)` when the check fails, else `None` to proceed.
fn check_auth(state: &AppState, headers: &HeaderMap) -> Option<(StatusCode, Json<Value>)> {
    let Some(expected) = &state.token else {
        return None;
    };
    let provided = headers
        .get(axum::http::header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    let ok = provided
        .strip_prefix("Bearer ")
        .is_some_and(|t| constant_time_eq(t, expected));
    if ok {
        None
    } else {
        Some((
            StatusCode::UNAUTHORIZED,
            Json(json!({ "error": "unauthorized" })),
        ))
    }
}

fn constant_time_eq(a: &str, b: &str) -> bool {
    let (a, b) = (a.as_bytes(), b.as_bytes());
    if a.len() != b.len() {
        return false;
    }
    let diff = a
        .iter()
        .zip(b.iter())
        .fold(0u8, |diff, (x, y)| diff | (x ^ y));
    diff == 0
}

/// Maps a pool error to its HTTP status and `{"error": ...}` body. The three
/// named variants have dedicated statuses; every other [`ChatError`] is a
/// client error (`400`) carrying the error's message.
fn chat_error_response(err: ChatError) -> (StatusCode, Json<Value>) {
    let status = match &err {
        ChatError::ThreadExists(_) => StatusCode::CONFLICT,
        ChatError::Capacity { .. } => StatusCode::TOO_MANY_REQUESTS,
        ChatError::ShuttingDown => StatusCode::SERVICE_UNAVAILABLE,
        _ => StatusCode::BAD_REQUEST,
    };
    (status, Json(json!({ "error": err.to_string() })))
}

/// Builds a JSON response with the given status.
fn json_resp(status: StatusCode, body: Value) -> Response {
    (status, Json(body)).into_response()
}

/// Maps a [`ProjectError`] to its HTTP response. A circuit-open refusal answers
/// `503` with a `Retry-After` header; a ticket-cap refusal answers `429`; the
/// remaining cases map to `400` or the pool error's status.
fn error_response(err: ProjectError) -> Response {
    match err {
        ProjectError::CircuitOpen { retry_after_ms } => {
            let retry_secs = retry_after_ms.saturating_add(999) / 1000;
            let retry_secs = retry_secs.max(1);
            let message =
                format!("E-CIRCUIT: circuit breaker open (retry after {retry_after_ms} ms)");
            let mut resp = json_resp(
                StatusCode::SERVICE_UNAVAILABLE,
                json!({ "error": message, "retry_after_ms": retry_after_ms }),
            );
            resp.headers_mut().insert(
                header::RETRY_AFTER,
                HeaderValue::from_str(&retry_secs.to_string())
                    .unwrap_or_else(|_| HeaderValue::from_static("1")),
            );
            resp
        }
        ProjectError::InvalidInput(message) => {
            json_resp(StatusCode::BAD_REQUEST, json!({ "error": message }))
        }
        ProjectError::TooManyTickets => json_resp(
            StatusCode::TOO_MANY_REQUESTS,
            json!({ "error": "too many pending tickets" }),
        ),
        ProjectError::TooManyProjects => json_resp(
            StatusCode::TOO_MANY_REQUESTS,
            json!({ "error": "too many projects" }),
        ),
        ProjectError::CrossProject { expected, actual } => json_resp(
            StatusCode::FORBIDDEN,
            json!({
                "error": format!(
                    "E-POLICY: cross-project access denied (scope {expected}, requested {actual})"
                ),
                "code": "E-POLICY",
                "expected": expected,
                "actual": actual,
            }),
        ),
        ProjectError::ScopeEscape(message) => json_resp(
            StatusCode::FORBIDDEN,
            json!({
                "error": format!("E-POLICY: scope path escape rejected: {message}"),
                "code": "E-POLICY",
            }),
        ),
        ProjectError::Pool(err) => {
            let (status, Json(body)) = chat_error_response(*err);
            (status, Json(body)).into_response()
        }
    }
}

/// A failed project lookup: invalid name, unknown project, or a registry refusal.
enum LookupError {
    InvalidName,
    Unknown,
    Refused(ProjectError),
}

impl From<LookupError> for Response {
    fn from(err: LookupError) -> Response {
        match err {
            LookupError::InvalidName => json_resp(
                StatusCode::BAD_REQUEST,
                json!({ "error": "invalid project name" }),
            ),
            LookupError::Unknown => {
                json_resp(StatusCode::NOT_FOUND, json!({ "error": "unknown project" }))
            }
            LookupError::Refused(err) => error_response(err),
        }
    }
}

/// Looks a project up (creating it on first use), mapping a refusal to an error.
fn project_of(state: &AppState, name: &str) -> Result<Arc<Project>, LookupError> {
    state
        .registry
        .get_or_create(name)
        .map_err(LookupError::Refused)
}

/// Looks an existing project up without creating one.
fn existing_project(state: &AppState, name: &str) -> Result<Arc<Project>, LookupError> {
    if !valid_project_name(name) {
        return Err(LookupError::InvalidName);
    }
    state.registry.get(name).ok_or(LookupError::Unknown)
}

async fn health(State(state): State<AppState>) -> Json<HealthResp> {
    Json(HealthResp {
        status: "ok".to_string(),
        swarm: match &state.swarm {
            Some(s) => Some(s.health().await),
            None => None,
        },
    })
}

/// `GET /ready`: readiness probe (no auth, bypasses admission).
///
/// Answers `200 {"status":"ready","degraded":false,...}` while no project circuit breaker is
/// open and `503 {"status":"degraded","degraded":true,"open_circuits":[...],...}` as soon as one
/// is. Liveness (`/health`) stays 200 through degradation.
async fn ready(State(state): State<AppState>) -> (StatusCode, Json<ReadyResp>) {
    let open_circuits = state.registry.open_breakers();
    let projects = state.registry.len();
    let degraded = !open_circuits.is_empty();
    let status = if degraded { "degraded" } else { "ready" };
    let code = if degraded {
        StatusCode::SERVICE_UNAVAILABLE
    } else {
        StatusCode::OK
    };
    (
        code,
        Json(ReadyResp {
            status,
            degraded,
            open_circuits,
            projects,
        }),
    )
}

fn open_thread_resp(project: &Project, req: OpenThreadReq) -> Response {
    match project.open_thread(&req.id, &req.subagent_type) {
        Ok(()) => {
            tracing::info!(project = %project.name, thread_id = %req.id, "thread opened");
            (StatusCode::CREATED, Json(CreatedThreadResp { id: req.id })).into_response()
        }
        Err(err) => error_response(err),
    }
}

/// `POST /swarm/dispatch`: validate, record in the Task Store, return the id.
async fn swarm_dispatch(
    State(state): State<AppState>,
    headers: HeaderMap,
    payload: Result<Json<swarm_surface::DispatchReq>, JsonRejection>,
) -> (StatusCode, Json<Value>) {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp;
    }
    let Some(swarm) = &state.swarm else {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({ "error": "swarm surface not configured", "code": "E_UNAVAILABLE" })),
        );
    };
    let req = match payload {
        Ok(Json(req)) => req,
        Err(rejection) => {
            let err = swarm.record_malformed_body(&rejection.to_string());
            return (
                StatusCode::from_u16(err.status()).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR),
                Json(swarm_surface::error_body(&err)),
            );
        }
    };
    match swarm.dispatch(&req).await {
        Ok(resp) => (
            StatusCode::CREATED,
            Json(json!({ "task_id": resp.task_id, "state": resp.state })),
        ),
        Err(err) => (
            StatusCode::from_u16(err.status()).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR),
            Json(swarm_surface::error_body(&err)),
        ),
    }
}

/// `POST /swarm/tasks/{id}/transition`: apply one FSM transition to an existing task.
async fn swarm_transition(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(task_id): Path<String>,
    Json(req): Json<TransitionReq>,
) -> (StatusCode, Json<Value>) {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp;
    }
    let Some(swarm) = &state.swarm else {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({ "error": "swarm surface not configured", "code": "E_UNAVAILABLE" })),
        );
    };
    match swarm.transition(&task_id, &req.to_state, &req.reason).await {
        Ok(task) => match serde_json::to_value(task) {
            Ok(value) => (StatusCode::OK, Json(value)),
            Err(err) => (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({ "error": err.to_string(), "code": "E-INTERNAL" })),
            ),
        },
        Err(err) => (
            StatusCode::from_u16(err.status()).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR),
            Json(swarm_surface::error_body(&err)),
        ),
    }
}

/// `GET /swarm/tasks/{id}`: task state read from the Task Store.
async fn swarm_get_task(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(task_id): Path<String>,
) -> (StatusCode, Json<Value>) {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp;
    }
    let Some(swarm) = &state.swarm else {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({ "error": "swarm surface not configured", "code": "E_UNAVAILABLE" })),
        );
    };
    match swarm.get_task(&task_id).await {
        Ok(task) => match serde_json::to_value(task) {
            Ok(value) => (StatusCode::OK, Json(value)),
            Err(err) => (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({ "error": err.to_string(), "code": "E-INTERNAL" })),
            ),
        },
        Err(err) => (
            StatusCode::from_u16(err.status()).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR),
            Json(swarm_surface::error_body(&err)),
        ),
    }
}

async fn create_thread(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(req): Json<OpenThreadReq>,
) -> Response {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp.into_response();
    }
    match project_of(&state, DEFAULT_PROJECT) {
        Ok(project) => open_thread_resp(&project, req),
        Err(err) => err.into(),
    }
}

async fn create_thread_in_project(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(project): Path<String>,
    Json(req): Json<OpenThreadReq>,
) -> Response {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp.into_response();
    }
    match project_of(&state, &project) {
        Ok(project) => open_thread_resp(&project, req),
        Err(err) => err.into(),
    }
}

fn submit_resp(project: &Project, thread_id: &str, req: SubmitReq) -> Response {
    match project.submit(thread_id, &req.msg_id, &req.session_id, &req.payload) {
        Ok(outcome) => {
            let outcome = match outcome {
                gsd_pool::SubmitOutcome::Enqueued { .. } => "Enqueued",
                gsd_pool::SubmitOutcome::AlreadyAccepted { .. } => "AlreadyAccepted",
            }
            .to_string();
            (
                StatusCode::ACCEPTED,
                Json(SubmitResp {
                    msg_id: req.msg_id,
                    thread_id: thread_id.to_string(),
                    outcome,
                }),
            )
                .into_response()
        }
        Err(err) => error_response(err),
    }
}

async fn submit_message(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(thread_id): Path<String>,
    Json(req): Json<SubmitReq>,
) -> Response {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp.into_response();
    }
    match project_of(&state, DEFAULT_PROJECT) {
        Ok(project) => submit_resp(&project, &thread_id, req),
        Err(err) => err.into(),
    }
}

async fn submit_message_in_project(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path((project, thread_id)): Path<(String, String)>,
    Json(req): Json<SubmitReq>,
) -> Response {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp.into_response();
    }
    match existing_project(&state, &project) {
        Ok(project) => submit_resp(&project, &thread_id, req),
        Err(err) => err.into(),
    }
}

fn result_resp(project: &Project, thread_id: &str, msg_id: &str) -> Response {
    match project.poll(thread_id, msg_id) {
        Ok(TicketStatus::Unknown) => {
            json_resp(StatusCode::NOT_FOUND, json!({ "error": "unknown ticket" }))
        }
        Ok(TicketStatus::Pending) => json_resp(StatusCode::ACCEPTED, json!({ "pending": true })),
        Ok(TicketStatus::Ok(payload)) => json_resp(StatusCode::OK, json!({ "payload": payload })),
        Ok(TicketStatus::Failed(err)) => json_resp(StatusCode::OK, json!({ "failed": err })),
        Ok(TicketStatus::Cancelled) => json_resp(StatusCode::OK, json!({ "cancelled": true })),
        Err(err) => error_response(err),
    }
}

async fn get_result(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path((thread_id, msg_id)): Path<(String, String)>,
) -> Response {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp.into_response();
    }
    match project_of(&state, DEFAULT_PROJECT) {
        Ok(project) => result_resp(&project, &thread_id, &msg_id),
        Err(err) => err.into(),
    }
}

async fn get_result_in_project(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path((project, thread_id, msg_id)): Path<(String, String, String)>,
) -> Response {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp.into_response();
    }
    match existing_project(&state, &project) {
        Ok(project) => result_resp(&project, &thread_id, &msg_id),
        Err(err) => err.into(),
    }
}

fn cancel_resp(project: &Project, thread_id: &str) -> Response {
    match project.cancel_thread(thread_id) {
        Ok(report) => {
            let to_resp = |refs: Vec<gsd_pool::MessageRef>| {
                refs.into_iter()
                    .map(|r| MessageRefResp {
                        thread_id: r.thread_id,
                        msg_id: r.msg_id,
                    })
                    .collect()
            };
            (
                StatusCode::OK,
                Json(CancelResp {
                    removed: to_resp(report.removed),
                    signalled: to_resp(report.signalled),
                }),
            )
                .into_response()
        }
        Err(err) => error_response(err),
    }
}

async fn delete_thread(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(thread_id): Path<String>,
) -> Response {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp.into_response();
    }
    match project_of(&state, DEFAULT_PROJECT) {
        Ok(project) => cancel_resp(&project, &thread_id),
        Err(err) => err.into(),
    }
}

async fn delete_thread_in_project(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path((project, thread_id)): Path<(String, String)>,
) -> Response {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp.into_response();
    }
    match existing_project(&state, &project) {
        Ok(project) => match project.delete_thread(&thread_id) {
            Ok(report) => {
                let to_resp = |refs: Vec<gsd_pool::MessageRef>| {
                    refs.into_iter()
                        .map(|r| MessageRefResp {
                            thread_id: r.thread_id,
                            msg_id: r.msg_id,
                        })
                        .collect()
                };
                (
                    StatusCode::OK,
                    Json(CancelResp {
                        removed: to_resp(report.removed),
                        signalled: to_resp(report.signalled),
                    }),
                )
                    .into_response()
            }
            Err(err) => error_response(err),
        },
        Err(err) => err.into(),
    }
}

async fn list_projects(State(state): State<AppState>, headers: HeaderMap) -> Response {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp.into_response();
    }
    let projects = state.registry.list();
    (StatusCode::OK, Json(json!({ "projects": projects }))).into_response()
}

async fn delete_project(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(project): Path<String>,
) -> Response {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp.into_response();
    }
    if !valid_project_name(&project) {
        return json_resp(
            StatusCode::BAD_REQUEST,
            json!({ "error": "invalid project name" }),
        );
    }
    let removed = state.registry.remove(&project);
    (StatusCode::OK, Json(json!({ "removed": removed }))).into_response()
}

async fn get_circuit(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(project): Path<String>,
) -> Response {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp.into_response();
    }
    let project = match existing_project(&state, &project) {
        Ok(project) => project,
        Err(err) => return err.into(),
    };
    match serde_json::to_value(project.circuit()) {
        Ok(value) => (StatusCode::OK, Json(value)).into_response(),
        Err(err) => json_resp(
            StatusCode::INTERNAL_SERVER_ERROR,
            json!({ "error": err.to_string() }),
        ),
    }
}

async fn reset_circuit(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(project): Path<String>,
) -> Response {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp.into_response();
    }
    let project = match existing_project(&state, &project) {
        Ok(project) => project,
        Err(err) => return err.into(),
    };
    project.reset_circuit();
    (StatusCode::OK, Json(json!({ "reset": true }))).into_response()
}

#[cfg(test)]
mod admission_tests {
    use super::*;
    use axum::body::Body;
    use tokio::sync::Notify;
    use tower::ServiceExt;

    fn test_state(config: ServerConfig) -> AppState {
        let pool_config = gsd_pool::ChatRuntimeConfig {
            workers: 1,
            per_thread_queue: 8,
            dedupe_window: 16,
            max_threads: 2,
            warm_pool_size: 1,
            drop_grace_ms: 100,
        };
        let pool = Arc::new(ChatPool::new(pool_config, Arc::new(AcceptAllBudget)).unwrap());
        AppState {
            metrics: Arc::new(Metrics::default()),
            admission: Arc::new(Semaphore::new(config.max_in_flight)),
            config,
            registry: Arc::new(ProjectRegistry::with_pool(pool, BreakerConfig::default())),
            swarm: None,
            token: None,
        }
    }

    fn get_req(uri: &str) -> axum::http::Request<Body> {
        axum::http::Request::builder()
            .uri(uri)
            .body(Body::empty())
            .unwrap()
    }

    #[test]
    fn config_validation_rejects_zero_and_oversized() {
        let ok = ServerConfig::default();
        assert!(ok.validate().is_ok());
        assert!(ServerConfig {
            max_in_flight: 0,
            ..ok
        }
        .validate()
        .is_err());
        assert!(ServerConfig {
            max_in_flight: MAX_IN_FLIGHT_CAP + 1,
            ..ok
        }
        .validate()
        .is_err());
        assert!(ServerConfig {
            request_timeout: Duration::ZERO,
            ..ok
        }
        .validate()
        .is_err());
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn full_admission_sheds_with_503_retry_after_and_health_bypasses() {
        let state = test_state(ServerConfig {
            max_in_flight: 1,
            request_timeout: Duration::from_secs(30),
        });
        let entered = Arc::new(Notify::new());
        let release = Arc::new(Notify::new());
        let (e, r) = (entered.clone(), release.clone());
        let app = Router::new()
            .route(
                "/slow",
                get(move || {
                    let (e, r) = (e.clone(), r.clone());
                    async move {
                        e.notify_one();
                        r.notified().await;
                        "done"
                    }
                }),
            )
            .route("/health", get(|| async { "ok" }))
            .layer(middleware::from_fn_with_state(state.clone(), admit));

        let held = tokio::spawn(app.clone().oneshot(get_req("/slow")));
        entered.notified().await;

        let shed = app.clone().oneshot(get_req("/slow")).await.unwrap();
        assert_eq!(shed.status(), StatusCode::SERVICE_UNAVAILABLE);
        assert_eq!(shed.headers().get(header::RETRY_AFTER).unwrap(), "1");
        let health = app.clone().oneshot(get_req("/health")).await.unwrap();
        assert_eq!(health.status(), StatusCode::OK);
        assert_eq!(state.metrics.in_flight.load(Ordering::Relaxed), 1);

        release.notify_one();
        assert_eq!(held.await.unwrap().unwrap().status(), StatusCode::OK);
        let m = &state.metrics;
        assert_eq!(m.in_flight.load(Ordering::Relaxed), 0);
        assert_eq!(m.admitted.load(Ordering::Relaxed), 1);
        assert_eq!(m.rejected.load(Ordering::Relaxed), 1);
        assert_eq!(m.completed.load(Ordering::Relaxed), 1);
        // Capacity is released: the next request is admitted again.
        release.notify_one();
        let again = app.oneshot(get_req("/slow")).await.unwrap();
        assert_eq!(again.status(), StatusCode::OK);
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn slow_request_times_out_with_504_and_frees_its_permit() {
        let state = test_state(ServerConfig {
            max_in_flight: 1,
            request_timeout: Duration::from_millis(50),
        });
        let app = Router::new()
            .route(
                "/hang",
                get(|| async {
                    tokio::time::sleep(Duration::from_secs(60)).await;
                    "never"
                }),
            )
            .layer(middleware::from_fn_with_state(state.clone(), admit));
        let resp = app.clone().oneshot(get_req("/hang")).await.unwrap();
        assert_eq!(resp.status(), StatusCode::GATEWAY_TIMEOUT);
        assert_eq!(state.metrics.timed_out.load(Ordering::Relaxed), 1);
        assert_eq!(state.metrics.in_flight.load(Ordering::Relaxed), 0);
        assert_eq!(state.admission.available_permits(), 1);
    }

    #[tokio::test]
    async fn a_dropped_request_releases_the_in_flight_gauge() {
        let state = test_state(ServerConfig::default());
        let entered = Arc::new(Notify::new());
        let e = entered.clone();
        let app = Router::new()
            .route(
                "/hang",
                get(move || {
                    let e = e.clone();
                    async move {
                        e.notify_one();
                        std::future::pending::<()>().await;
                    }
                }),
            )
            .layer(middleware::from_fn_with_state(state.clone(), admit));
        let request = tokio::spawn(app.oneshot(get_req("/hang")));
        entered.notified().await;
        request.abort();
        assert!(request.await.unwrap_err().is_cancelled());
        assert_eq!(state.metrics.in_flight.load(Ordering::Relaxed), 0);
    }
}
