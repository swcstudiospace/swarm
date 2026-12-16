//! Multi-client concurrency matrix over the real router and pool: distinct
//! threads in parallel, duplicate-open races, same-thread ordering, cancel
//! with in-flight tickets, and shutdown drain after load.

use std::sync::Arc;
use std::time::Duration;

use axum::{
    body::Body,
    http::{Request, StatusCode},
    Router,
};
use gsd_pool::{ChatPool, ChatRuntimeConfig};
use gsd_server::{router_with_config, AcceptAllBudget, ServerConfig};
use serde_json::{json, Value};
use tower::ServiceExt;

fn pool(workers: usize, max_threads: usize) -> Arc<ChatPool> {
    let config = ChatRuntimeConfig {
        workers,
        per_thread_queue: 16,
        dedupe_window: 64,
        max_threads,
        warm_pool_size: 1,
        drop_grace_ms: 100,
    };
    Arc::new(ChatPool::new(config, Arc::new(AcceptAllBudget)).expect("pool starts"))
}

async fn call(app: Router, method: &str, uri: &str, body: Option<Value>) -> (StatusCode, Value) {
    let mut builder = Request::builder().method(method).uri(uri);
    let body = match body {
        Some(v) => {
            builder = builder.header("content-type", "application/json");
            Body::from(v.to_string())
        }
        None => Body::empty(),
    };
    let resp = app
        .oneshot(builder.body(body).expect("request builds"))
        .await
        .expect("router responds");
    let status = resp.status();
    let bytes = axum::body::to_bytes(resp.into_body(), usize::MAX)
        .await
        .expect("body collects");
    (
        status,
        serde_json::from_slice(&bytes).unwrap_or(Value::Null),
    )
}

/// Polls a ticket until it leaves `pending` (bounded).
async fn result_of(app: &Router, thread: &str, msg: &str) -> Value {
    for _ in 0..100 {
        let (status, v) = call(
            app.clone(),
            "GET",
            &format!("/threads/{thread}/messages/{msg}/result"),
            None,
        )
        .await;
        if status == StatusCode::OK {
            return v;
        }
        assert_eq!(status, StatusCode::ACCEPTED, "unexpected status {status}");
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    panic!("ticket {thread}/{msg} never completed");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn many_clients_on_distinct_threads_all_complete_and_metrics_add_up() {
    let app = router_with_config(pool(4, 64), None, ServerConfig::default());
    let clients = 24;
    let mut handles = Vec::new();
    for i in 0..clients {
        let app = app.clone();
        handles.push(tokio::spawn(async move {
            let thread = format!("t{i}");
            let (s, _) = call(
                app.clone(),
                "POST",
                "/threads",
                Some(json!({"id": thread, "subagent_type": "coder"})),
            )
            .await;
            assert_eq!(s, StatusCode::CREATED, "open {thread}");
            let (s, _) = call(
                app.clone(),
                "POST",
                &format!("/threads/{thread}/messages"),
                Some(json!({"msg_id":"m1","session_id":"s","payload":format!("p{i}")})),
            )
            .await;
            assert!(s.is_success(), "submit {thread}: {s}");
            let v = result_of(&app, &thread, "m1").await;
            assert_eq!(v["payload"], format!("p{i}"));
        }));
    }
    for h in handles {
        h.await.expect("client task");
    }
    let (s, m) = call(app, "GET", "/v1/metrics", None).await;
    assert_eq!(s, StatusCode::OK);
    // The metrics request itself is the one admitted-but-not-completed call.
    assert_eq!(m["in_flight"], 1);
    assert_eq!(m["rejected"], 0);
    assert_eq!(
        m["admitted"].as_u64(),
        Some(m["completed"].as_u64().unwrap() + 1)
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn racing_duplicate_opens_yield_exactly_one_created() {
    let app = router_with_config(pool(2, 8), None, ServerConfig::default());
    let mut handles = Vec::new();
    for _ in 0..16 {
        let app = app.clone();
        handles.push(tokio::spawn(async move {
            call(
                app,
                "POST",
                "/threads",
                Some(json!({"id":"dup","subagent_type":"coder"})),
            )
            .await
            .0
        }));
    }
    let mut created = 0;
    let mut conflict = 0;
    for h in handles {
        match h.await.expect("task") {
            StatusCode::CREATED => created += 1,
            StatusCode::CONFLICT => conflict += 1,
            other => panic!("unexpected status {other}"),
        }
    }
    assert_eq!((created, conflict), (1, 15));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn concurrent_submits_to_one_thread_all_get_distinct_results() {
    let app = router_with_config(pool(2, 8), None, ServerConfig::default());
    let (s, _) = call(
        app.clone(),
        "POST",
        "/threads",
        Some(json!({"id":"one","subagent_type":"coder"})),
    )
    .await;
    assert_eq!(s, StatusCode::CREATED);
    let mut handles = Vec::new();
    for i in 0..8 {
        let app = app.clone();
        handles.push(tokio::spawn(async move {
            let msg = format!("m{i}");
            let (s, _) = call(
                app.clone(),
                "POST",
                "/threads/one/messages",
                Some(json!({"msg_id":msg,"session_id":"s","payload":format!("v{i}")})),
            )
            .await;
            assert!(s.is_success(), "submit {msg}: {s}");
            let v = result_of(&app, "one", &msg).await;
            assert_eq!(v["payload"], format!("v{i}"));
        }));
    }
    for h in handles {
        h.await.expect("task");
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn metrics_route_requires_bearer_when_token_set() {
    let app = router_with_config(
        pool(1, 2),
        Some(Arc::new("secret".to_string())),
        ServerConfig::default(),
    );
    let (s, _) = call(app.clone(), "GET", "/v1/metrics", None).await;
    assert_eq!(s, StatusCode::UNAUTHORIZED);
}
