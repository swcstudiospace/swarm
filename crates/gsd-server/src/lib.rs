//! HTTP front end for [`ChatPool`].
//!
//! A thin translation layer: each route maps to one pool call and each pool
//! error to one HTTP status. Tickets from [`ChatPool::submit`] are held in
//! server state keyed by `(thread_id, msg_id)` so a later `GET` can poll the
//! outcome. This crate reads no signing keys and no key material of any kind;
//! it only ever talks to the pool.

use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use axum::{
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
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

/// Server state shared by every route.
#[derive(Clone)]
struct AppState {
    pool: Arc<ChatPool>,
    tickets: Arc<Mutex<HashMap<(String, String), TicketEntry>>>,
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
    let state = AppState {
        pool,
        tickets: Arc::new(Mutex::new(HashMap::new())),
        token,
    };
    Router::new()
        .route("/health", get(health))
        .route("/threads", post(create_thread))
        .route("/threads/:id/messages", post(submit_message))
        .route("/threads/:id/messages/:msg_id/result", get(get_result))
        .route("/threads/:id", delete(delete_thread))
        .with_state(state)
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

/// Evicts completed tickets and expired entries. A ticket counts as
/// completed when `wait(ZERO)` returns `Some`; this also bounds the map
/// when callers submit without ever polling the result.
fn prune_tickets(map: &mut HashMap<(String, String), TicketEntry>) {
    let now = Instant::now();
    map.retain(|_, entry| {
        let completed = entry.ticket.wait(Duration::ZERO).is_some();
        !completed && now.duration_since(entry.created_at) < TICKET_TTL
    });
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

async fn health() -> Json<HealthResp> {
    Json(HealthResp {
        status: "ok".to_string(),
    })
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
