use std::fmt;

/// A message carried over a Nexus topic, tagged for request/response correlation.
#[derive(Clone, PartialEq, Eq)]
pub struct NexusMessage {
    /// Topic the message is published on.
    pub topic: String,
    /// Identifier linking a response to the request that produced it.
    pub correlation_id: String,
    /// Opaque message body.
    pub payload: Vec<u8>,
}

impl fmt::Debug for NexusMessage {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("NexusMessage")
            .field("topic", &self.topic)
            .field("correlation_id", &self.correlation_id)
            .field("payload_len", &self.payload.len())
            .finish()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Skeleton reality (R21/SPE-39179): the crate exposes `NexusMessage`, `NexusError` and the
    /// `NexusPublisher`/`NexusSubscriber` traits as declarations only — no publish/subscribe
    /// behaviour exists yet (`lib.rs`: barrier join and any transport implementation are out of
    /// scope for the skeleton), so there is no live round-trip to exercise. The smallest live
    /// shape the crate does expose is the envelope contract itself: a message clones and compares
    /// with exact field identity, and the identity is not vacuous.
    #[test]
    fn message_round_trips_with_exact_field_identity() {
        let msg = NexusMessage {
            topic: "agent.task".to_owned(),
            correlation_id: "corr-9".to_owned(),
            payload: vec![0, 1, 254, 255],
        };
        let clone = msg.clone();
        assert_eq!(clone, msg, "Clone preserves the whole envelope");
        assert_eq!(clone.topic, "agent.task");
        assert_eq!(clone.correlation_id, "corr-9");
        assert_eq!(clone.payload, vec![0, 1, 254, 255]);
        // A different correlation id is a different message, so equality is real identity.
        let other = NexusMessage {
            correlation_id: "corr-10".to_owned(),
            ..msg.clone()
        };
        assert_ne!(other, msg);
    }

    #[test]
    fn debug_omits_payload_bytes() {
        let msg = NexusMessage {
            topic: "agent.task".to_owned(),
            correlation_id: "corr-1".to_owned(),
            payload: b"SECRET".to_vec(),
        };
        let text = format!("{msg:?}");
        assert!(text.contains("agent.task"), "{text}");
        assert!(text.contains("corr-1"), "{text}");
        assert!(text.contains("payload_len: 6"), "{text}");
        assert!(
            !text.contains("[83"),
            "payload bytes leaked into Debug: {text}"
        );
    }
}
