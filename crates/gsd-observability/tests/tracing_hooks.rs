//! The crate's own tracing hooks, proven with a test subscriber (no new exporter).
//!
//! `GraphEvent::emit` emits one structured `tracing` record and `CorrelationContext::span` opens a
//! `tracing` span; a counting layer around [`tracing_subscriber::Registry`] sees both. The metrics
//! functions and the [`EventRecorder` deliberately have no tracing hook: each keeps its own
//! in-crate channel (`MetricsRegistry` counters, recorded events), and these tests pin that
//! reality instead of inventing emissions.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;

use gsd_observability::{
    CorrelationContext, EventKind, EventRecorder, GraphEvent, MetricsRegistry,
};
use tracing_subscriber::layer::{Context as LayerContext, Layer, SubscriberExt};
use tracing_subscriber::Registry;

/// Counts the events and spans a subscriber receives, and nothing else about them.
#[derive(Clone, Default)]
struct Collector {
    events: Arc<AtomicUsize>,
    spans: Arc<AtomicUsize>,
}

impl Collector {
    fn events(&self) -> usize {
        self.events.load(Ordering::SeqCst)
    }

    fn spans(&self) -> usize {
        self.spans.load(Ordering::SeqCst)
    }
}

impl<S: tracing::Subscriber> Layer<S> for Collector {
    fn on_event(&self, _event: &tracing::Event<'_>, _ctx: LayerContext<'_, S>) {
        self.events.fetch_add(1, Ordering::SeqCst);
    }

    fn on_new_span(
        &self,
        _attrs: &tracing::span::Attributes<'_>,
        _id: &tracing::span::Id,
        _ctx: LayerContext<'_, S>,
    ) {
        self.spans.fetch_add(1, Ordering::SeqCst);
    }
}

fn event() -> GraphEvent {
    GraphEvent::new(
        EventKind::Transition,
        CorrelationContext::new("corr-1").with_node("node-1"),
    )
}

#[test]
fn graph_event_emit_reaches_the_tracing_subscriber() {
    // A scoped `with_default` does not rebuild the global callsite interest cache, so a
    // parallel no-subscriber emit can leave this callsite disabled (0 records). Setting
    // the process-global default rebuilds interest; scoped tests below still shadow it.
    let collector = Collector::default();
    let subscriber = Registry::default().with(collector.clone());
    let _ = tracing::subscriber::set_global_default(subscriber);

    event().emit();

    assert_eq!(
        collector.events(),
        1,
        "emit emits exactly one tracing record"
    );
}

#[test]
fn graph_event_emit_outside_a_subscriber_is_silent_and_safe() {
    // No subscriber: emit must neither fail nor panic (dispatch-path contract).
    event().emit();
    event().with_detail("detail text").emit();
}

#[test]
fn correlation_span_is_opened_under_the_tracing_subscriber() {
    let collector = Collector::default();
    let subscriber = Registry::default().with(collector.clone());

    tracing::subscriber::with_default(subscriber, || {
        let span = CorrelationContext::new("corr-2").with_tool("review").span();
        let _entered = span.enter();
    });

    assert_eq!(
        collector.spans(),
        1,
        "span() opens exactly one tracing span"
    );
    assert_eq!(collector.events(), 0, "span() emits no event of its own");
}

#[test]
fn metric_functions_keep_their_own_counter_channel() {
    let collector = Collector::default();
    let registry = MetricsRegistry::new();

    tracing::subscriber::with_default(Registry::default().with(collector.clone()), || {
        registry.inc_graph_submitted();
        registry.inc_graph_submitted();
    });

    assert_eq!(
        registry.counter("gsd_graphs_submitted_total"),
        2,
        "the metrics functions emit through the registry counters"
    );
    assert_eq!(
        collector.events(),
        0,
        "the metrics functions have no tracing hook: their channel is the registry"
    );
}

#[test]
fn event_recorder_keeps_its_own_channel() {
    let collector = Collector::default();
    let recorder = EventRecorder::new();

    tracing::subscriber::with_default(Registry::default().with(collector.clone()), || {
        recorder.record(&event());
        recorder.record(&event().with_error_code("E-CONTRACT"));
    });

    assert_eq!(
        recorder.len(),
        2,
        "record stores every event in the recorder"
    );
    assert_eq!(recorder.count(EventKind::Transition), 2);
    assert_eq!(
        collector.events(),
        0,
        "the recorder has no tracing hook: its channel is the stored events"
    );
}
