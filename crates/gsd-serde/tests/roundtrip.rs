//! Round-trip coverage for the crate's two storage formats: prost-reflect
//! dynamic messages and the bincode checkpoint path. One shared helper drives
//! both format cases; only the `SerdeConfig` and payload differ. The dynamic
//! case builds a small descriptor pool inline because gsd-proto's build does
//! not emit a `FileDescriptorSet`.

use gsd_proto::gsd::v1::Checkpoint;
use gsd_serde::{
    deserialize_checkpoint, serialize_checkpoint, Deserializer, SerdeConfig, Serializer,
};
// Two prost versions are in this graph: prost-reflect re-exports the 0.12
// trait its DynamicMessage implements, while prost_types 0.13 uses the direct
// 0.13 one. Each type implements exactly one, so both import anonymously.
use prost::Message as _;
use prost_reflect::prost::Message as _;
use prost_reflect::{DescriptorPool, DynamicMessage, MessageDescriptor, Value};
use prost_types::field_descriptor_proto::{Label, Type};
use prost_types::{DescriptorProto, FieldDescriptorProto, FileDescriptorProto, FileDescriptorSet};

/// A descriptor for one representative payload message, assembled the same way
/// `DescriptorRegistry::register_from_file` consumes descriptor sets.
fn payload_descriptor() -> MessageDescriptor {
    let file = FileDescriptorProto {
        name: Some("roundtrip.proto".to_string()),
        package: Some("roundtrip".to_string()),
        syntax: Some("proto3".to_string()),
        message_type: vec![DescriptorProto {
            name: Some("Payload".to_string()),
            field: vec![
                FieldDescriptorProto {
                    name: Some("name".to_string()),
                    number: Some(1),
                    label: Some(Label::Optional as i32),
                    r#type: Some(Type::String as i32),
                    json_name: Some("name".to_string()),
                    ..Default::default()
                },
                FieldDescriptorProto {
                    name: Some("count".to_string()),
                    number: Some(2),
                    label: Some(Label::Optional as i32),
                    r#type: Some(Type::Int64 as i32),
                    json_name: Some("count".to_string()),
                    ..Default::default()
                },
                FieldDescriptorProto {
                    name: Some("snapshot".to_string()),
                    number: Some(3),
                    label: Some(Label::Optional as i32),
                    r#type: Some(Type::Bytes as i32),
                    json_name: Some("snapshot".to_string()),
                    ..Default::default()
                },
            ],
            ..Default::default()
        }],
        ..Default::default()
    };
    let set = FileDescriptorSet { file: vec![file] };
    let pool = DescriptorPool::decode(set.encode_to_vec().as_slice())
        .expect("the inline descriptor set decodes");
    pool.get_message_by_name("roundtrip.Payload")
        .expect("the inline pool carries roundtrip.Payload")
}

/// The representative payload: checkpoint-shaped fields set through reflection.
fn payload_message(descriptor: &MessageDescriptor) -> DynamicMessage {
    let mut message = DynamicMessage::new(descriptor.clone());
    message.set_field_by_name("name", Value::String("checkpoint-7".to_string()));
    message.set_field_by_name("count", Value::I64(3));
    message.set_field_by_name("snapshot", Value::Bytes(vec![1u8, 2, 3].into()));
    message
}

/// The one shared helper: round-trips `message` through the crate's
/// Serializer/Deserializer under `config`, returning the wire bytes and the
/// decoded copy so each format case can assert equality and byte stability.
fn round_trip(
    config: SerdeConfig,
    descriptor: &MessageDescriptor,
    message: &DynamicMessage,
) -> (Vec<u8>, DynamicMessage) {
    let bytes = Serializer::with_config(config.clone())
        .serialize_dynamic(message)
        .expect("serialization succeeds for the representative payload");
    let decoded = Deserializer::with_config(config)
        .deserialize_dynamic(descriptor, &bytes)
        .expect("deserialization succeeds for the representative payload");
    (bytes, decoded)
}

/// Format case 1: prost-reflect dynamic messages over plain protobuf bytes.
#[test]
fn dynamic_payload_round_trips_as_protobuf() {
    let descriptor = payload_descriptor();
    let message = payload_message(&descriptor);

    let (bytes, decoded) = round_trip(
        SerdeConfig {
            use_bincode: false,
            ..SerdeConfig::default()
        },
        &descriptor,
        &message,
    );

    assert_eq!(decoded, message, "dynamic round-trip preserves the payload");
    let mut protobuf = Vec::new();
    message
        .encode(&mut protobuf)
        .expect("protobuf encoding succeeds for the representative payload");
    assert_eq!(
        bytes, protobuf,
        "with use_bincode disabled the bytes are the plain protobuf body"
    );
}

/// Format case 2: the bincode checkpoint path, whose bytes must be stable
/// across serializations; the same payload is checked over the typed
/// checkpoint API that stores checkpoints for replay.
#[test]
fn checkpoint_payload_round_trips_with_stable_bytes() {
    let descriptor = payload_descriptor();
    let message = payload_message(&descriptor);
    let config = SerdeConfig::default(); // use_bincode: true, the checkpoint framing

    let (first, first_decoded) = round_trip(config.clone(), &descriptor, &message);
    let (second, second_decoded) = round_trip(config, &descriptor, &message);
    assert_eq!(
        first_decoded, message,
        "bincode round-trip preserves the payload"
    );
    assert_eq!(second_decoded, message);
    assert_eq!(
        first, second,
        "checkpoint-framed bytes must be stable across serializations"
    );

    let checkpoint = Checkpoint {
        id: "checkpoint-7".to_string(),
        timestamp: None,
        thread_state_snapshot: vec![1u8, 2, 3],
        description: "representative checkpoint payload".to_string(),
    };
    let typed_first = serialize_checkpoint(&checkpoint).expect("checkpoint serialization succeeds");
    let typed_second =
        serialize_checkpoint(&checkpoint).expect("second checkpoint serialization succeeds");
    assert_eq!(
        typed_first, typed_second,
        "typed checkpoint bytes must be stable across serializations"
    );
    let decoded: Checkpoint =
        deserialize_checkpoint(&typed_first).expect("checkpoint deserialization succeeds");
    assert_eq!(
        decoded, checkpoint,
        "checkpoint round-trip preserves the payload"
    );
}
