//! HTTP front end for [`ChatPool`].
//!
//! A thin translation layer: each route maps to one pool call and each pool
//! error to one HTTP status. Tickets from [`ChatPool::submit`] are held in
//! server state keyed by `(thread_id, msg_id)` so a later `GET` can poll the
//! outcome. This crate reads no signing keys and no key material of any kind;
//! it only ever talks to the pool.

use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use axum::{
    extract::{Path, State},
    http::StatusCode,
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
pub struct AcceptAllBudget;

impl BudgetPort for AcceptAllBudget {
    fn reserve(&self, _reservation: &BudgetReservation) -> Result<(), BudgetRefusal> {
        Ok(())
    }

    fn release(&self, _reservation: &BudgetReservation) -> Result<(), BudgetRefusal> {
        Ok(())
    }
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
    tickets: Arc<Mutex<HashMap<(String, String), Ticket>>>,
}

/// Builds the HTTP router around `pool`.
pub fn router(pool: Arc<ChatPool>) -> Router {
    let state = AppState {
        pool,
        tickets: Arc::new(Mutex::new(HashMap::new())),
    };
    Router::new()
        .route("/health", get(health))
        .route("/threads", post(create_thread))
        .route("/threads/:id/messages", post(submit_message))
        .route("/threads/:id/messages/:msg_id/result", get(get_result))
        .route("/threads/:id", delete(delete_thread))
        .with_state(state)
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
    Json(req): Json<OpenThreadReq>,
) -> Result<(StatusCode, Json<CreatedThreadResp>), (StatusCode, Json<Value>)> {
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
    Path(thread_id): Path<String>,
    Json(req): Json<SubmitReq>,
) -> Result<(StatusCode, Json<SubmitResp>), (StatusCode, Json<Value>)> {
    let msg = ChatMessage::new(
        req.msg_id.clone(),
        thread_id.clone(),
        req.session_id,
        req.payload.into_bytes(),
    );
    let submitted = state.pool.submit(msg).map_err(chat_error_response)?;
    let outcome = match submitted.outcome {
        SubmitOutcome::Enqueued { .. } => "Enqueued",
        SubmitOutcome::AlreadyAccepted { .. } => "AlreadyAccepted",
    }
    .to_string();
    if let Some(ticket) = submitted.ticket {
        state
            .tickets
            .lock()
            .unwrap()
            .insert((thread_id.clone(), req.msg_id.clone()), ticket);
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
    Path((thread_id, msg_id)): Path<(String, String)>,
) -> (StatusCode, Json<Value>) {
    let ticket = {
        let tickets = state.tickets.lock().unwrap();
        tickets.get(&(thread_id, msg_id)).cloned()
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
            state
                .tickets
                .lock()
                .unwrap()
                .remove(&(thread_id, msg_id));
            (
                StatusCode::OK,
                Json(json!({ "payload": String::from_utf8_lossy(&bytes).into_owned() })),
            )
        }
        Ok(Some(Completed::Failed(err))) => {
            state
                .tickets
                .lock()
                .unwrap()
                .remove(&(thread_id, msg_id));
            (StatusCode::OK, Json(json!({ "failed": err.to_string() })))
        }
        Ok(Some(Completed::Cancelled)) => {
            state
                .tickets
                .lock()
                .unwrap()
                .remove(&(thread_id, msg_id));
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
    Path(thread_id): Path<String>,
) -> Result<(StatusCode, Json<CancelResp>), (StatusCode, Json<Value>)> {
    state
        .tickets
        .lock()
        .unwrap()
        .retain(|(tid, _), _| tid != &thread_id);
    let report = state
        .pool
        .cancel_thread(&thread_id)
        .map_err(chat_error_response)?;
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
