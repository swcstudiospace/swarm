//! Pure NIF leaf primitives: caps, bounded JSON, version payload, project names and tagged panics.

use gsd_nif_core::{
    check_id, check_payload_len, json_depth, parse_bounded_json, tagged, valid_project_name,
    validate_project_name, version_payload, MAX_ID_BYTES, MAX_INPUT_DEPTH, MAX_PAYLOAD_BYTES,
    MAX_PROJECT_NAME_BYTES, NIF_API_VERSION,
};

#[test]
fn version_payload_carries_api_and_crate() {
    let raw = version_payload().expect("version payload serializes");
    let value: serde_json::Value = serde_json::from_str(&raw).expect("valid json");
    assert_eq!(value["api"], NIF_API_VERSION);
    assert_eq!(value["api"], "swarm.nif.v1");
    assert_eq!(value["crate"], env!("CARGO_PKG_VERSION"));
}

#[test]
fn project_name_validation_accepts_and_rejects() {
    assert!(valid_project_name("alpha"));
    assert!(valid_project_name("a.b_c-1"));
    assert_eq!(validate_project_name("alpha"), Ok("alpha".to_string()));
    for bad in [
        "",
        ".",
        "..",
        "a/b",
        "a b",
        "a\\b",
        "é",
        &"a".repeat(MAX_PROJECT_NAME_BYTES + 1),
    ] {
        assert!(!valid_project_name(bad), "expected invalid: {bad:?}");
        assert_eq!(
            validate_project_name(bad),
            Err("E-INPUT: invalid project name".to_string())
        );
    }
    assert!(valid_project_name(&"a".repeat(MAX_PROJECT_NAME_BYTES)));
}

#[test]
fn id_and_payload_caps_enforce_boundaries() {
    assert_eq!(check_id("thread_id", "t1"), Ok(()));
    assert!(check_id("thread_id", "").unwrap_err().contains("E-INPUT"));
    assert_eq!(check_id("thread_id", &"x".repeat(MAX_ID_BYTES)), Ok(()));
    let too_long = check_id("thread_id", &"x".repeat(MAX_ID_BYTES + 1)).unwrap_err();
    assert!(too_long.contains("E-INPUT"));
    assert!(too_long.contains(&MAX_ID_BYTES.to_string()));

    assert_eq!(check_payload_len("hello"), Ok(()));
    assert_eq!(check_payload_len(&"p".repeat(MAX_PAYLOAD_BYTES)), Ok(()));
    let over = check_payload_len(&"p".repeat(MAX_PAYLOAD_BYTES + 1)).unwrap_err();
    assert!(over.contains("E-INPUT"));
    assert!(over.contains(&MAX_PAYLOAD_BYTES.to_string()));
}

#[test]
fn bounded_json_enforces_depth_bytes_and_shape() {
    let depth_ok = format!(
        "{}1{}",
        "[".repeat(MAX_INPUT_DEPTH),
        "]".repeat(MAX_INPUT_DEPTH)
    );
    let parsed = parse_bounded_json(&depth_ok).expect("depth at cap is accepted");
    assert_eq!(json_depth(&parsed), MAX_INPUT_DEPTH);
    let depth_bad = format!(
        "{}1{}",
        "[".repeat(MAX_INPUT_DEPTH + 1),
        "]".repeat(MAX_INPUT_DEPTH + 1)
    );
    let err = parse_bounded_json(&depth_bad).unwrap_err();
    assert!(err.contains("E-INPUT"));
    assert!(err.contains("depth"));
    assert!(parse_bounded_json("{not json")
        .unwrap_err()
        .contains("invalid json"));
    let big = format!("\"{}\"", "x".repeat(MAX_PAYLOAD_BYTES + 1));
    let over = parse_bounded_json(&big).unwrap_err();
    assert!(over.contains("E-INPUT"));
    assert!(over.contains("input too large"));
    assert_eq!(parse_bounded_json("{\"a\": [1, 2]}").unwrap()["a"][1], 2);
}

#[test]
fn json_depth_reports_over_deep_beyond_max() {
    // Regression: json_depth must not cap at MAX_INPUT_DEPTH for over-deep
    // values, or the post-parse check in parse_bounded_json stays dead code.
    let over = format!(
        "{}1{}",
        "[".repeat(MAX_INPUT_DEPTH + 1),
        "]".repeat(MAX_INPUT_DEPTH + 1)
    );
    let value: serde_json::Value = serde_json::from_str(&over).expect("valid json");
    assert_eq!(json_depth(&value), MAX_INPUT_DEPTH + 1);
    assert!(json_depth(&value) > MAX_INPUT_DEPTH);
}

#[test]
fn tagged_passes_ok_and_err_and_contains_panics() {
    assert_eq!(tagged(|| Ok(7)), Ok(7));
    assert_eq!(
        tagged::<_, ()>(|| Err("E-INPUT: bad".to_string())),
        Err("E-INPUT: bad".to_string())
    );
    let panicked = tagged::<_, ()>(|| panic!("boom str")).unwrap_err();
    assert_eq!(panicked, "E-INTERNAL: panic in native call");
    assert!(!panicked.contains("boom str"));
    let owned = tagged::<_, ()>(|| panic!("{}", String::from("owned boom"))).unwrap_err();
    assert_eq!(owned, "E-INTERNAL: panic in native call");
    assert!(!owned.contains("owned boom"));
    let non_string = tagged::<_, ()>(|| std::panic::panic_any(42u32)).unwrap_err();
    assert_eq!(non_string, "E-INTERNAL: panic in native call");
    assert_eq!(tagged(|| Ok("after".to_string())), Ok("after".to_string()));
}
