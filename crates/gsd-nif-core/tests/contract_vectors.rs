//! Golden-vector consumer (Rust, gsd-nif-core) for `swarm.contract_vectors.v1` (U17).
//!
//! Loads the single canonical file `tests/fixtures/swarm_contract_vectors.json` and asserts
//! the `version_payload` cases and `typed_errors` round-trips against the public
//! `VersionPayload` / `NifError` API, plus spot-checks the `orch_status_invoke` shapes
//! against the U22 schema's required fields (the orch codec itself is consumed by
//! `crates/gsd-route/tests/contract_vectors.rs`). Editing any pinned value in the
//! canonical file fails the named case here.

use gsd_nif_core::{NifError, VersionPayload};
use serde_json::Value;

fn vectors() -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../tests/fixtures/swarm_contract_vectors.json"
    );
    let text = std::fs::read_to_string(path).expect("canonical vector file readable");
    serde_json::from_str(&text).expect("canonical vector file is valid JSON")
}

fn cases<'a>(vectors: &'a Value, section: &str) -> &'a [Value] {
    vectors[section]["cases"]
        .as_array()
        .unwrap_or_else(|| panic!("{section}.cases must be an array"))
}

#[test]
fn version_payload_vectors_match_typed_decoder() {
    let vectors = vectors();
    assert_eq!(vectors["schema"], "swarm.contract_vectors.v1");
    for case in cases(&vectors, "version_payload") {
        let id = case["id"].as_str().expect("case id");
        let wire = case["input"].to_string();
        let expect = &case["expect"];
        if expect["result"] == "ok" {
            let payload = VersionPayload::decode(&wire).unwrap_or_else(|e| panic!("{id}: {e}"));
            assert_eq!(payload.api, expect["api"].as_str().unwrap(), "{id}");
            assert_eq!(
                payload.crate_version,
                expect["crate"].as_str().unwrap(),
                "{id}"
            );
            assert_eq!(
                payload.encode().expect("encode"),
                format!(
                    "{{\"api\":\"{}\",\"crate\":\"{}\"}}",
                    expect["api"].as_str().unwrap(),
                    expect["crate"].as_str().unwrap()
                ),
                "{id}: encode bytes"
            );
        } else {
            let err =
                VersionPayload::decode(&wire).expect_err(&format!("{id}: decode must reject"));
            let code = expect["code"].as_str().expect("expect code");
            assert_eq!(err.code(), Some(code), "{id}");
            assert!(
                err.message()
                    .contains(expect["message_contains"].as_str().unwrap()),
                "{id}: {err}"
            );
            assert!(
                err.to_string().starts_with(&format!("{code}: ")),
                "{id}: {err}"
            );
        }
    }
}

#[test]
fn typed_error_vectors_round_trip_verbatim() {
    let vectors = vectors();
    for case in vectors["typed_errors"].as_array().expect("typed_errors") {
        let id = case["id"].as_str().expect("case id");
        let wire = case["wire"].as_str().expect("wire");
        let parsed = NifError::from_wire(wire);
        let expect_code = case["code"].as_str();
        assert_eq!(parsed.code(), expect_code, "{id}");
        assert_eq!(parsed.message(), case["message"].as_str().unwrap(), "{id}");
        assert_eq!(parsed.to_string(), wire, "{id}: Display round-trip");
        assert_eq!(parsed.to_wire_string(), wire, "{id}: to_wire_string");
        assert_eq!(NifError::from_wire(&parsed.to_string()), parsed, "{id}");
    }
}

#[test]
fn orch_status_shapes_carry_u22_required_fields() {
    let vectors = vectors();
    let section = &vectors["orch_status_invoke"];
    let request_required = [
        "mode",
        "agent",
        "script",
        "correlation",
        "db_path",
        "swarm_dir",
        "events",
        "tasks",
        "verdicts",
        "history",
    ];
    for case in section["requests_valid"]
        .as_array()
        .expect("requests_valid")
    {
        let id = case["id"].as_str().expect("case id");
        let input = case["input"].as_object().expect("request object");
        for key in request_required {
            assert!(input.contains_key(key), "{id}: missing required {key}");
        }
        let mode = input["mode"].as_str().expect("mode string");
        assert!(mode == "list" || mode == "history", "{id}: mode {mode}");
        assert!(input["agent"].is_string(), "{id}: agent");
        assert!(input["events"].is_number(), "{id}: events");
        assert!(input["tasks"].is_array(), "{id}: tasks");
        assert!(input["verdicts"].is_array(), "{id}: verdicts");
        let expect = &case["expect"];
        assert_eq!(input["mode"], expect["mode"], "{id}");
        assert_eq!(input["agent"], expect["agent"], "{id}");
        assert_eq!(input["events"], expect["events"], "{id}");
    }
    for case in section["reply_wire_valid"].as_array().expect("reply valid") {
        let id = case["id"].as_str().expect("case id");
        let input = case["input"].as_object().expect("reply object");
        assert_eq!(input.len(), 2, "{id}: reply holds exactly exit_code+stdout");
        assert!(input["exit_code"].is_i64(), "{id}: exit_code");
        assert!(input["stdout"].is_string(), "{id}: stdout");
    }
    for case in section["errors"].as_array().expect("errors") {
        let id = case["id"].as_str().expect("case id");
        let input = case["input"].as_object().expect("error object");
        for key in ["code", "message", "details", "handling"] {
            assert!(input.contains_key(key), "{id}: missing {key}");
        }
        let code = input["code"].as_str().expect("code");
        assert!(
            input["message"]
                .as_str()
                .unwrap()
                .starts_with(&format!("{code}: ")),
            "{id}: message must carry its code prefix"
        );
    }
}
