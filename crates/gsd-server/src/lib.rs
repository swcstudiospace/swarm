//! HTTP front end for [`ChatPool`].
//!
//! A thin translation layer: each route maps to one pool call and each pool
//! error to one HTTP status. Tickets from [`ChatPool::submit`] are held in
//! server state keyed by `(thread_id, msg_id)` so a later `GET` can poll the
//! outcome. This crate reads no signing keys and no key material of any kind;
//! it only ever talks to the pool.

pub mod swarm_surface;

pub use swarm_surface::{SwarmConfig, SwarmSurface};

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use axum::{
    extract::{rejection::JsonRejection, Path, Request, State},
    http::{header, HeaderMap, HeaderValue, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{delete, get, post},
    Json, Router,
};
use gsd_pool::{
    BudgetPort, BudgetRefusal, BudgetReservation, ChatError, ChatMessage, ChatPool, Completed,
    SubmitOutcome, Ticket,
};
use gsd_proto::gsd::v1::SubagentType;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::sync::Semaphore;

/// Budget port that accepts every reservation. The standalone server carries
/// no governor, so nothing is ever refused; a deployment that needs budget
/// enforcement supplies its own [`BudgetPort`] to [`ChatPool::new`] instead.
/// The accept-all port is only safe behind bearer auth on loopback (see
/// [`router_with_token`]); without it any local process could exhaust the pool.
pub struct AcceptAllBudget;

impl BudgetPort for AcceptAllBudget {
    fn reserve(&self, _reservation: &BudgetReservation) -> Result<(), BudgetRefusal> {
        Ok(())
    }

    fn release(&self, _reservation: &BudgetReservation) -> Result<(), BudgetRefusal> {
        Ok(())
    }
}

/// Maximum live tickets retained in server state. Completed entries are
/// evicted on every submit; the cap bounds memory when callers never poll.
const MAX_TICKETS: usize = 1024;

/// How long an unpolled ticket is retained before it is evicted on the next
/// submit. Balances leak-bounding against long-running messages.
const TICKET_TTL: Duration = Duration::from_secs(300);

/// One stored ticket plus when it was accepted, for TTL eviction.
struct TicketEntry {
    ticket: Ticket,
    created_at: Instant,
}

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
    /// count and configured limits.  when the router carries no swarm
    /// surface (chat-only in-process routers keep the original body shape).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub swarm: Option<swarm_surface::SwarmHealth>,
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
    pool: Arc<ChatPool>,
    tickets: Arc<Mutex<HashMap<(String, String), TicketEntry>>>,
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
    router_with_swarm(pool, token, config, None)
}

/// Like [`router_with_config`], additionally serving the swarm dispatch
/// surface (`POST /swarm/dispatch`, `GET /swarm/tasks/:id`, and the swarm
/// slice of `GET /health`) when `swarm` is `Some`. Bearer auth applies to
/// the swarm routes unchanged.
///
/// # Panics
/// Panics when `config` fails [`ServerConfig::validate`].
pub fn router_with_swarm(
    pool: Arc<ChatPool>,
    token: Option<Arc<String>>,
    config: ServerConfig,
    swarm: Option<Arc<SwarmSurface>>,
) -> Router {
    config.validate().expect("invalid ServerConfig");
    let state = AppState {
        metrics: Arc::new(Metrics::default()),
        admission: Arc::new(Semaphore::new(config.max_in_flight)),
        config,
        pool,
        tickets: Arc::new(Mutex::new(HashMap::new())),
        swarm,
        token,
    };
    let mut app = Router::new()
        .route("/health", get(health))
        .route("/threads", post(create_thread))
        .route("/threads/:id/messages", post(submit_message))
        .route("/threads/:id/messages/:msg_id/result", get(get_result))
        .route("/threads/:id", delete(delete_thread))
        .route("/v1/metrics", get(metrics));
    if state.swarm.is_some() {
        app = app
            .route("/swarm/dispatch", post(swarm_dispatch))
            .route("/swarm/tasks/:id", get(swarm_get_task));
    }
    app.layer(middleware::from_fn_with_state(state.clone(), admit))
        .with_state(state)
}

/// Admission middleware: bounded concurrency plus a per-request deadline.
/// `GET /health` bypasses it so liveness probes still answer under load.
async fn admit(State(state): State<AppState>, req: Request, next: Next) -> Response {
    if req.uri().path() == "/health" {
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
    let outcome = tokio::time::timeout(state.config.request_timeout, next.run(req)).await;
    state.metrics.in_flight.fetch_sub(1, Ordering::Relaxed);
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

/// Returns `true` when `s` is a safe id: non-empty, at most 128 bytes, and
/// only `[A-Za-z0-9_-]`. Rejects `..`, `/`, whitespace and control chars that
/// could traverse paths or spoof other threads.
fn valid_id(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 128
        && s.chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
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
    let mut diff = 0u8;
    for (x, y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

/// Evicts TTL-expired tickets. Completed-but-unpolled tickets are kept so a
/// slow client's result is never dropped by another client's submit; they are
/// reclaimed only under cap pressure (a completed ticket counts as completed
/// when `wait(ZERO)` returns `Some`), which still bounds the map when callers
/// submit without ever polling.
fn prune_tickets(map: &mut HashMap<(String, String), TicketEntry>) {
    let now = Instant::now();
    map.retain(|_, entry| now.duration_since(entry.created_at) < TICKET_TTL);
    if map.len() >= MAX_TICKETS {
        map.retain(|_, entry| entry.ticket.wait(Duration::ZERO).is_none());
    }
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

async fn health(State(state): State<AppState>) -> Json<HealthResp> {
    Json(HealthResp {
        status: "ok".to_string(),
        swarm: state.swarm.as_ref().map(|s| s.health()),
    })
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
        Ok(task) => (
            StatusCode::OK,
            Json(serde_json::to_value(task).unwrap_or(Value::Null)),
        ),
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
) -> Result<(StatusCode, Json<CreatedThreadResp>), (StatusCode, Json<Value>)> {
    if let Some(resp) = check_auth(&state, &headers) {
        return Err(resp);
    }
    if !valid_id(&req.id) || !valid_id(&req.subagent_type) {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({ "error": "invalid id" })),
        ));
    }
    state
        .pool
        .open_thread(
            &req.id,
            SubagentType {
                value: req.subagent_type,
            },
        )
        .map_err(chat_error_response)?;
    tracing::info!(thread_id = %req.id, "thread opened");
    Ok((StatusCode::CREATED, Json(CreatedThreadResp { id: req.id })))
}

async fn submit_message(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(thread_id): Path<String>,
    Json(req): Json<SubmitReq>,
) -> Result<(StatusCode, Json<SubmitResp>), (StatusCode, Json<Value>)> {
    if let Some(resp) = check_auth(&state, &headers) {
        return Err(resp);
    }
    if !valid_id(&thread_id) || !valid_id(&req.msg_id) || !valid_id(&req.session_id) {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({ "error": "invalid id" })),
        ));
    }
    let msg = ChatMessage::new(
        req.msg_id.clone(),
        thread_id.clone(),
        req.session_id,
        req.payload.into_bytes(),
    );
    // Ticket-cap admission is checked before `submit`, holding the tickets
    // lock across submit + store so the check and the insert are atomic: a
    // cap refusal must not leave an enqueued message with no stored ticket
    // (which would make a retry `AlreadyAccepted` with nothing pollable).
    // A re-submit whose ticket is already stored consumes no new slot.
    let mut tickets = state.tickets.lock().unwrap();
    prune_tickets(&mut tickets);
    if !tickets.contains_key(&(thread_id.clone(), req.msg_id.clone()))
        && tickets.len() >= MAX_TICKETS
    {
        return Err((
            StatusCode::TOO_MANY_REQUESTS,
            Json(json!({ "error": "too many pending tickets" })),
        ));
    }
    let submitted = state.pool.submit(msg).map_err(chat_error_response)?;
    let outcome = match submitted.outcome {
        SubmitOutcome::Enqueued { .. } => "Enqueued",
        SubmitOutcome::AlreadyAccepted { .. } => "AlreadyAccepted",
    }
    .to_string();
    if let Some(ticket) = submitted.ticket {
        tickets.insert(
            (thread_id.clone(), req.msg_id.clone()),
            TicketEntry {
                ticket,
                created_at: Instant::now(),
            },
        );
    }
    Ok((
        StatusCode::ACCEPTED,
        Json(SubmitResp {
            msg_id: req.msg_id,
            thread_id,
            outcome,
        }),
    ))
}

async fn get_result(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path((thread_id, msg_id)): Path<(String, String)>,
) -> (StatusCode, Json<Value>) {
    if let Some(resp) = check_auth(&state, &headers) {
        return resp;
    }
    if !valid_id(&thread_id) || !valid_id(&msg_id) {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "error": "invalid id" })),
        );
    }
    let ticket = {
        let tickets = state.tickets.lock().unwrap();
        tickets
            .get(&(thread_id.clone(), msg_id.clone()))
            .map(|e| e.ticket.clone())
    };
    let ticket = match ticket {
        Some(ticket) => ticket,
        None => {
            return (
                StatusCode::NOT_FOUND,
                Json(json!({ "error": "unknown ticket" })),
            )
        }
    };
    // `Ticket::wait` blocks the calling thread; keep it off the async runtime.
    let waited = tokio::task::spawn_blocking(move || ticket.wait(Duration::from_secs(2))).await;
    match waited {
        Ok(Some(Completed::Ok(bytes))) => {
            state.tickets.lock().unwrap().remove(&(thread_id, msg_id));
            (
                StatusCode::OK,
                Json(json!({ "payload": String::from_utf8_lossy(&bytes).into_owned() })),
            )
        }
        Ok(Some(Completed::Failed(err))) => {
            state.tickets.lock().unwrap().remove(&(thread_id, msg_id));
            (StatusCode::OK, Json(json!({ "failed": err.to_string() })))
        }
        Ok(Some(Completed::Cancelled)) => {
            state.tickets.lock().unwrap().remove(&(thread_id, msg_id));
            (StatusCode::OK, Json(json!({ "cancelled": true })))
        }
        Ok(None) => (StatusCode::ACCEPTED, Json(json!({ "pending": true }))),
        Err(err) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "error": err.to_string() })),
        ),
    }
}

async fn delete_thread(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(thread_id): Path<String>,
) -> Result<(StatusCode, Json<CancelResp>), (StatusCode, Json<Value>)> {
    if let Some(resp) = check_auth(&state, &headers) {
        return Err(resp);
    }
    if !valid_id(&thread_id) {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({ "error": "invalid id" })),
        ));
    }
    // Evict only after a successful cancel: evicting first would strand
    // tickets unpollable when `cancel_thread` refuses (e.g. unknown thread).
    let report = state
        .pool
        .cancel_thread(&thread_id)
        .map_err(chat_error_response)?;
    state
        .tickets
        .lock()
        .unwrap()
        .retain(|(tid, _), _| tid != &thread_id);
    let to_resp = |refs: Vec<gsd_pool::MessageRef>| {
        refs.into_iter()
            .map(|r| MessageRefResp {
                thread_id: r.thread_id,
                msg_id: r.msg_id,
            })
            .collect()
    };
    Ok((
        StatusCode::OK,
        Json(CancelResp {
            removed: to_resp(report.removed),
            signalled: to_resp(report.signalled),
        }),
    ))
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
        AppState {
            metrics: Arc::new(Metrics::default()),
            admission: Arc::new(Semaphore::new(config.max_in_flight)),
            config,
            pool: Arc::new(ChatPool::new(pool_config, Arc::new(AcceptAllBudget)).unwrap()),
            tickets: Arc::new(Mutex::new(HashMap::new())),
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
}
