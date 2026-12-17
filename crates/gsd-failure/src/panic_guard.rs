//! Panic containment for native (FFI) entry points.
//!
//! A Rust panic must never unwind across an FFI boundary (the BEAM aborts the node). Every NIF
//! entry wraps its body in [`catch_nif`], which converts an unwind into the wire-coded
//! `E-INTERNAL` error string; ordinary `Ok`/`Err` results pass through unchanged.

use std::any::Any;
use std::panic::{catch_unwind, AssertUnwindSafe};

/// Runs `f`, catching any unwind and mapping it to a wire-coded error.
///
/// # Examples
///
/// ```
/// use gsd_failure::catch_nif;
/// let err = catch_nif::<_, ()>(|| panic!("boom")).unwrap_err();
/// assert!(err.starts_with("E-INTERNAL: panic in native call: boom"));
/// ```
pub fn catch_nif<F, T>(f: F) -> Result<T, String>
where
    F: FnOnce() -> Result<T, String>,
{
    match catch_unwind(AssertUnwindSafe(f)) {
        Ok(result) => result,
        Err(payload) => Err(format!(
            "E-INTERNAL: panic in native call: {}",
            panic_message(&payload)
        )),
    }
}

/// Extracts a printable message from a panic payload.
fn panic_message(payload: &Box<dyn Any + Send>) -> String {
    if let Some(message) = payload.downcast_ref::<&str>() {
        return (*message).to_string();
    }
    if let Some(message) = payload.downcast_ref::<String>() {
        return message.clone();
    }
    "non-string panic payload".to_string()
}

#[cfg(test)]
mod tests {
    use super::catch_nif;

    #[test]
    fn ok_passes_through() {
        assert_eq!(catch_nif(|| Ok(7)), Ok(7));
    }

    #[test]
    fn err_passes_through_unchanged() {
        assert_eq!(
            catch_nif::<_, ()>(|| Err("E-INPUT: bad".to_string())),
            Err("E-INPUT: bad".to_string())
        );
    }

    #[test]
    fn str_panic_maps_to_internal() {
        let err = catch_nif::<_, ()>(|| panic!("boom")).unwrap_err();
        assert!(
            err.starts_with("E-INTERNAL: panic in native call: boom"),
            "{err}"
        );
    }

    #[test]
    fn string_panic_maps_to_internal() {
        let err = catch_nif::<_, ()>(|| panic!("{}", "formatted")).unwrap_err();
        assert!(err.contains("formatted"), "{err}");
    }

    #[test]
    fn non_string_panic_payload_is_reported() {
        let err = catch_nif::<_, ()>(|| std::panic::panic_any(42_u32)).unwrap_err();
        assert!(err.contains("non-string panic payload"), "{err}");
    }

    #[test]
    fn guard_is_reusable_after_a_caught_panic() {
        let first = catch_nif::<_, ()>(|| panic!("first"));
        assert!(first.is_err());
        assert_eq!(catch_nif(|| Ok("second")), Ok("second"));
    }
}
