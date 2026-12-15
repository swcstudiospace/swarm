//! Route round trip through a one-worker pool: health, thread creation and
//! its duplicate refusal, message submission, polling the result until the
//! echoed payload lands, and cancelling the thread.

use std::sync::Arc;
use std::time::Duration;

use axum::{
    body::Body,
    http::{Request, StatusCode},
    Router,
};
use gsd_pool::{ChatPool, ChatRuntimeConfig};
use gsd_server::AcceptAllBudget;
use serde_json::{json, Value};
use tower::ServiceExt;

/// One worker, one warm slot, a two-thread cap: the smallest pool the routes need.
fn config() -> ChatRuntimeConfig {
    ChatRuntimeConfig {
        workers: 1,
        per_thread_queue: 8,
        dedupe_window: 16,
        max_threads: 2,
        warm_pool_size: 1,
        drop_grace_ms: 100,
    }
}

/// Sends one request through the router in-process and returns its status
/// and JSON body.
async fn call(router: Router, method: &str, uri: &str, body: Option<Value>) -> (StatusCode, Value) {
    let mut builder = Request::builder().method(method).uri(uri);
    let body = match body {
        Some(value) => {
            builder = builder.header("content-type", "application/json");
            Body::from(value.to_string())
        }
        None => Body::empty(),
    };
    let request = builder.body(body).expect("request builds");
    let response = router.oneshot(request).await.expect("router responds");
    let status = response.status();
    let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
        .await
        .expect("body collects");
    let value = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
    (status, value)
}

#[tokio::test]
async fn health_thread_message_result_and_delete_round_trip() {
    let pool = Arc::new(ChatPool::new(config(), Arc::new(AcceptAllBudget)).expect("pool starts"));
    let router = gsd_server::router(pool);

    // Health: the server is up.
    let (status, body) = call(router.clone(), "GET", "/health", None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["status"], "ok");

    // Open a thread, then refuse the same id a second time.
    let (status, body) = call(
        router.clone(),
        "POST",
        "/threads",
        Some(json!({ "id": "t-1", "subagent_type": "coder" })),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    assert_eq!(body["id"], "t-1");

    let (status, body) = call(
        router.clone(),
        "POST",
        "/threads",
        Some(json!({ "id": "t-1", "subagent_type": "coder" })),
    )
    .await;
    assert_eq!(status, StatusCode::CONFLICT);
    assert!(body["error"].is_string());

    // Submit a message to the thread.
    let (status, body) = call(
        router.clone(),
        "POST",
        "/threads/t-1/messages",
        Some(json!({ "msg_id": "m-1", "session_id": "s-1", "payload": "hello" })),
    )
    .await;
    assert_eq!(status, StatusCode::ACCEPTED);
    assert_eq!(body["msg_id"], "m-1");
    assert_eq!(body["thread_id"], "t-1");
    assert_eq!(body["outcome"], "Enqueued");

    // Poll the result until the worker echoes the payload back.
    let mut result = Value::Null;
    for _ in 0..40 {
        let (status, body) = call(
            router.clone(),
            "GET",
            "/threads/t-1/messages/m-1/result",
            None,
        )
        .await;
        result = body;
        if status == StatusCode::OK {
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    assert_eq!(result["payload"], "hello");

    // Cancelling the idle thread succeeds and reports nothing pending.
    let (status, body) = call(router.clone(), "DELETE", "/threads/t-1", None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body["removed"], json!([]));
    assert_eq!(body["signalled"], json!([]));
}
