//! NIF panic containment: caught unwinds become wire-coded E-INTERNAL errors and the guard stays usable.

use gsd_failure::catch_nif;

#[test]
fn ok_and_err_pass_through_unchanged() {
    assert_eq!(catch_nif(|| Ok(41 + 1)), Ok(42));
    assert_eq!(
        catch_nif::<_, ()>(|| Err("E-INPUT: bad".to_string())),
        Err("E-INPUT: bad".to_string())
    );
}

#[test]
fn string_panic_becomes_internal_error() {
    let err = catch_nif::<_, ()>(|| panic!("boom")).unwrap_err();
    assert_eq!(err, "E-INTERNAL: panic in native call: boom");

    let owned = String::from("owned panic");
    let err = catch_nif::<_, ()>(|| panic!("{owned}")).unwrap_err();
    assert!(err.contains("owned panic"), "{err}");
}

#[test]
fn non_string_panic_payload_is_labelled() {
    let err = catch_nif::<_, ()>(|| std::panic::panic_any(42_u32)).unwrap_err();
    assert_eq!(
        err,
        "E-INTERNAL: panic in native call: non-string panic payload"
    );
}

#[test]
fn guard_works_again_after_a_panic() {
    assert!(catch_nif::<_, ()>(|| panic!("first")).is_err());
    assert_eq!(
        catch_nif(|| Ok("second".to_string())),
        Ok("second".to_string())
    );
}
