//! The GSD-Core guest: the `gsd:core@0.1.0` world, exporting `invoke` over the pure route logic.
//!
//! The guest has no filesystem, network or clock access. Its only input is the request bytes the
//! host passes to `invoke`; every failure is returned as an `invoke-error`, never a trap.

wit_bindgen::generate!({
    path: "wit",
    world: "gsd-core",
});

struct GsdCore;

impl Guest for GsdCore {
    fn invoke(input: Vec<u8>) -> Result<Vec<u8>, InvokeError> {
        // Default build: the read-only `orch_status` route answers every request. `write-routes` build: `core_invoke` first
        // sends a `transition` request to the transition decision and hands every other request to the same read route.
        #[cfg(not(feature = "write-routes"))]
        let reply = gsd_route::orch_status_invoke(&input);
        #[cfg(feature = "write-routes")]
        let reply = gsd_route::core_invoke(&input);
        reply.map_err(|error| InvokeError {
            code: wit_code(error.code()),
            message: error.message().to_owned(),
        })
    }
}

/// Maps one taxonomy code to its WIT counterpart; every code has exactly one arm.
fn wit_code(code: gsd_codes::ErrorCode) -> ErrorCode {
    match code {
        gsd_codes::ErrorCode::Input => ErrorCode::Input,
        gsd_codes::ErrorCode::Timeout => ErrorCode::Timeout,
        gsd_codes::ErrorCode::Dep => ErrorCode::Dep,
        gsd_codes::ErrorCode::Capacity => ErrorCode::Capacity,
        gsd_codes::ErrorCode::Contract => ErrorCode::Contract,
        gsd_codes::ErrorCode::Policy => ErrorCode::Policy,
        gsd_codes::ErrorCode::Internal => ErrorCode::Internal,
    }
}

export!(GsdCore);

#[cfg(test)]
mod tests {
    use super::*;

    /// R15 (SPE-39176): one invoke-error test per feature flag. The bad call is text that is not
    /// JSON: on the read-only default build `orch_status_invoke` refuses it, on the `write-routes`
    /// build `core_invoke` hands every request that does not parse to the same read route, so the
    /// refusal is identical on both. The guest must return the error reply — an `InvokeError` with
    /// the route's `E-INPUT` code — and never trap (a trap here would panic or abort, which is
    /// itself the never-trap assertion this test encodes).
    #[test]
    fn a_bad_call_returns_an_invoke_error_reply_never_a_trap() {
        for bad_call in [
            // not JSON at all
            &b"{"[..],
            // not UTF-8
            &b"\xff\xfe"[..],
        ] {
            match <GsdCore as Guest>::invoke(bad_call.to_vec()) {
                Ok(reply) => panic!(
                    "a bad call must be refused, got {} reply bytes",
                    reply.len()
                ),
                Err(error) => {
                    assert_eq!(
                        error.code,
                        ErrorCode::Input,
                        "a bad call must carry the route's E-INPUT, got {:?}: {}",
                        error.code,
                        error.message
                    );
                    assert!(
                        !error.message.is_empty(),
                        "the error reply carries a message"
                    );
                }
            }
        }
    }

    /// The same never-trap contract for a call that parses but asks for nothing the route knows:
    /// still an error reply, still `E-INPUT`, on both feature builds.
    #[test]
    fn an_unknown_request_is_an_invoke_error_reply_never_a_trap() {
        let unknown = br#"{"mode":"no-such-mode","agent":"A01"}"#;
        match <GsdCore as Guest>::invoke(unknown.to_vec()) {
            Ok(reply) => panic!(
                "an unknown request must be refused, got {} reply bytes",
                reply.len()
            ),
            Err(error) => assert_eq!(
                error.code,
                ErrorCode::Input,
                "an unknown request must carry E-INPUT, got {:?}: {}",
                error.code,
                error.message
            ),
        }
    }
}
