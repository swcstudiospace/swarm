//! The budget-exhaustion boundary: reservations flow until the session cap is exactly spent, the
//! next reservation is refused with [`GovernorError::BudgetExceeded`], and the documented refund
//! path ([`Governor::release_freed`]) restores the capacity so reservations flow again.

use gsd_governor::{Governor, GovernorConfig, GovernorError, ReleasedAmounts};
use gsd_proto::gsd::v1::{BudgetRequest, ChatThreadId, SessionId};

fn request(session: &str, thread: &str, tokens: i64) -> BudgetRequest {
    BudgetRequest {
        session_id: Some(SessionId {
            value: session.to_owned(),
        }),
        thread_id: Some(ChatThreadId {
            value: thread.to_owned(),
        }),
        tokens,
        wall_time_ms: 0,
        tool_calls: 0,
        cost_usd: 0.0,
    }
}

/// A governor whose session and thread caps both hold `max_tokens`, so the session cap is the
/// single threshold under test.
fn governor_with_cap(max_tokens: i64) -> Governor {
    let mut config = GovernorConfig::default();
    config.default_session_budget.max_tokens = max_tokens;
    config.default_thread_budget.max_tokens = max_tokens;
    Governor::new(config)
}

#[tokio::test]
async fn reservations_flow_to_the_cap_and_the_next_one_is_refused() {
    let gov = governor_with_cap(100);

    // Exactly to the cap: every grant up to and including the last token is accepted.
    for spent in [40i64, 40, 20] {
        let grant = gov
            .reserve_budget_checked(request("s", "t", spent))
            .await
            .expect("reservation at or under the cap is accepted");
        assert!(grant.granted);
        assert_eq!(grant.tokens_granted, spent);
    }
    let snapshot = gov
        .get_budget_snapshot("s")
        .expect("a granted reservation creates the session budget");
    assert_eq!(snapshot.tokens_used, 100);
    assert_eq!(snapshot.tokens_remaining, 0);

    // One token over the drained cap is refused with the governor's own budget error.
    let refused = gov.reserve_budget_checked(request("s", "t", 1)).await;
    match refused {
        Err(GovernorError::BudgetExceeded(message)) => {
            assert!(
                message.contains("tokens"),
                "refusal names the dimension: {message}"
            );
        }
        other => panic!("expected BudgetExceeded at the cap, got {other:?}"),
    }
    // The refusal moved nothing: the snapshot is still exactly at the cap.
    let snapshot = gov.get_budget_snapshot("s").expect("session budget exists");
    assert_eq!(snapshot.tokens_used, 100);
    assert_eq!(snapshot.tokens_remaining, 0);
}

#[tokio::test]
async fn release_refunds_the_cap_and_reservations_flow_again() {
    let gov = governor_with_cap(100);
    gov.reserve_budget_checked(request("s", "t", 100))
        .await
        .expect("reservation at the cap is accepted");
    assert!(
        gov.reserve_budget_checked(request("s", "t", 1))
            .await
            .is_err(),
        "the cap refuses while the reservation is held"
    );

    // The documented refund path: release_freed returns the held amounts and reports them.
    let ReleasedAmounts {
        tokens,
        wall_time_ms,
        tool_calls,
        cost_usd,
    } = gov
        .release_freed("s", "t", 100, 0, 0, 0.0)
        .await
        .expect("the held reservation is released");
    assert_eq!(tokens, 100);
    assert_eq!(wall_time_ms, 0);
    assert_eq!(tool_calls, 0);
    assert_eq!(cost_usd, 0.0);

    let snapshot = gov.get_budget_snapshot("s").expect("session budget exists");
    assert_eq!(snapshot.tokens_used, 0);
    assert_eq!(snapshot.tokens_remaining, 100);

    // The same pair reserves again: the refund restored the capacity.
    let grant = gov
        .reserve_budget_checked(request("s", "t", 100))
        .await
        .expect("reservation after the refund is accepted");
    assert!(grant.granted);
    assert_eq!(grant.tokens_granted, 100);
}

#[tokio::test]
async fn a_partial_refund_restores_only_what_was_freed() {
    let gov = governor_with_cap(100);
    gov.reserve_budget_checked(request("s", "t", 100))
        .await
        .expect("reservation at the cap is accepted");

    // A release above what the pair holds frees only what the pair holds.
    let freed = gov
        .release_freed("s", "t", 1_000, 0, 0, 0.0)
        .await
        .expect("the held reservation is released");
    assert_eq!(freed.tokens, 100);

    // One token of headroom exists again; the rest is still held until the cap is re-drained.
    gov.reserve_budget_checked(request("s", "t", 1))
        .await
        .expect("the refunded token is reservable again");
    gov.reserve_budget_checked(request("s", "t", 99))
        .await
        .expect("the remaining headroom reserves exactly to the cap");
    assert!(
        gov.reserve_budget_checked(request("s", "t", 1))
            .await
            .is_err(),
        "the cap refuses again once the headroom is spent"
    );
}
