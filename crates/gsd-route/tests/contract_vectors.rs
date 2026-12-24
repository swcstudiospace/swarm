//! Golden-vector consumer (Rust, gsd-route orch codec) for the `orch_status_invoke`
//! segment of `swarm.contract_vectors.v1` (U17). Loads the single canonical file
//! `tests/fixtures/swarm_contract_vectors.json` with this crate's own JSON parser and
//! asserts decode/encode/error parity against `decode_request`, `encode_request`,
//! `decode_reply_wire` and `encode_reply_wire`. Editing any pinned value in the
//! canonical file fails the named case here.

use gsd_route::{
    decode_reply_wire, decode_request, encode_reply_wire, encode_request, parse_json,
    to_python_json, Json, OrchStatusMode,
};

fn vectors() -> Json {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../tests/fixtures/swarm_contract_vectors.json"
    );
    let text = std::fs::read_to_string(path).expect("canonical vector file readable");
    parse_json(&text).expect("canonical vector file is valid JSON")
}

fn get<'a>(value: &'a Json, key: &str) -> &'a Json {
    match value {
        Json::Obj(fields) => fields
            .iter()
            .find(|(name, _)| name == key)
            .map(|(_, field)| field)
            .unwrap_or_else(|| panic!("missing key {key}")),
        _ => panic!("expected object for key {key}"),
    }
}

fn as_str(value: &Json) -> &str {
    match value {
        Json::Str(text) => text,
        _ => panic!("expected string, got {value:?}"),
    }
}

fn as_int(value: &Json) -> i64 {
    match value {
        Json::Int(number) => *number,
        _ => panic!("expected integer, got {value:?}"),
    }
}

fn as_arr(value: &Json) -> &[Json] {
    match value {
        Json::Arr(items) => items,
        _ => panic!("expected array, got {value:?}"),
    }
}

fn section<'a>(vectors: &'a Json, key: &str) -> &'a [Json] {
    as_arr(get(get(vectors, "orch_status_invoke"), key))
}

#[test]
fn orch_status_valid_requests_decode_and_reencode() {
    let vectors = vectors();
    for case in section(&vectors, "requests_valid") {
        let id = as_str(get(case, "id"));
        let input = get(case, "input");
        let request = decode_request(input).unwrap_or_else(|e| panic!("{id}: {}", e.message()));
        let expect = get(case, "expect");
        assert_eq!(request.mode.as_str(), as_str(get(expect, "mode")), "{id}");
        assert_eq!(request.agent, as_str(get(expect, "agent")), "{id}");
        assert_eq!(request.events, as_int(get(expect, "events")), "{id}");
        // Encode -> parse -> decode round-trip keeps the pinned fields.
        let rendered = encode_request(&request).unwrap_or_else(|e| panic!("{id}: {e:?}"));
        let reparsed = parse_json(&rendered).unwrap_or_else(|e| panic!("{id}: {e:?}"));
        let again =
            decode_request(&reparsed).unwrap_or_else(|e| panic!("{id}: re-decode {}", e.message()));
        assert_eq!(again.mode, request.mode, "{id}");
        assert_eq!(again.agent, request.agent, "{id}");
        assert_eq!(again.events, request.events, "{id}");
        assert_eq!(again.tasks.len(), request.tasks.len(), "{id}");
        assert_eq!(again.verdicts.len(), request.verdicts.len(), "{id}");
        if request.mode == OrchStatusMode::History {
            let history = request.history.expect("history mode carries history");
            let input_history = get(input, "history");
            assert_eq!(
                history.task_id,
                as_str(get(input_history, "task_id")),
                "{id}"
            );
            assert_eq!(
                history.transitions.len(),
                as_arr(get(input_history, "transitions")).len(),
                "{id}"
            );
        }
    }
}

#[test]
fn orch_status_invalid_requests_fail_with_pinned_messages() {
    let vectors = vectors();
    for case in section(&vectors, "requests_invalid") {
        let id = as_str(get(case, "id"));
        let err = decode_request(get(case, "input"))
            .err()
            .unwrap_or_else(|| panic!("{id}: decode must reject"));
        assert_eq!(err.message(), as_str(get(case, "error")), "{id}");
    }
}

#[test]
fn reply_wire_vectors_match_codec() {
    let vectors = vectors();
    for case in section(&vectors, "reply_wire_valid") {
        let id = as_str(get(case, "id"));
        let input = get(case, "input");
        let reply = decode_reply_wire(to_python_json(input).as_bytes())
            .unwrap_or_else(|e| panic!("{id}: {}", e.message()));
        let expect = get(case, "expect");
        assert_eq!(
            reply.exit_code as i64,
            as_int(get(expect, "exit_code")),
            "{id}"
        );
        assert_eq!(reply.stdout, as_str(get(expect, "stdout")), "{id}");
        let again = decode_reply_wire(&encode_reply_wire(&reply))
            .unwrap_or_else(|e| panic!("{id}: {}", e.message()));
        assert_eq!(again, reply, "{id}");
    }
    for case in section(&vectors, "reply_wire_invalid") {
        let id = as_str(get(case, "id"));
        let err = decode_reply_wire(to_python_json(get(case, "input")).as_bytes())
            .err()
            .unwrap_or_else(|| panic!("{id}: decode must reject"));
        assert_eq!(err.message(), as_str(get(case, "error")), "{id}");
    }
}
