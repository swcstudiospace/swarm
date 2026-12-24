"""U6 graph authority conformance: Rust canonical export and Python planner mirror agree; drift is caught."""
from __future__ import annotations

import pytest

from seeded_harness import seeded_rng
from swarm import graph_mirror
from swarm.graph_planner import CycleError, DuplicateNodeError, GraphError, UnknownDependencyError

NATIVE = graph_mirror._native_module()
requires_native = pytest.mark.skipif(NATIVE is None, reason="swarm._native is not built")


def _python_raises(nodes, edges) -> type[BaseException] | None:
    try:
        graph_mirror.python_graph_order(nodes, edges)
    except DuplicateNodeError:
        return DuplicateNodeError
    except UnknownDependencyError:
        return UnknownDependencyError
    except CycleError:
        return CycleError
    except GraphError:
        return GraphError
    return None


def _native_raises(nodes, edges) -> str | None:
    try:
        graph_mirror.native_graph_order(nodes, edges, legacy_fallback=False)
    except Exception as exc:
        text = str(exc)
        if "E-CONTRACT" in text:
            return "cycle"
        if "E-INPUT" in text:
            return "input"
        return text
    return None


@requires_native
def test_canonical_vectors_agree_between_native_authority_and_python_mirror() -> None:
    vectors = [
        (["a", "b", "c"], [("a", "b"), ("b", "c")]),
        (["a", "b", "c"], [("a", "b"), ("a", "c")]),
        (["a"], []),
        ([], []),
    ]
    for nodes, edges in vectors:
        native = graph_mirror.native_graph_order(nodes, edges)
        python = graph_mirror.python_graph_order(nodes, edges)
        graph_mirror.check_order(native, nodes, edges)
        graph_mirror.check_order(python, nodes, edges)


@requires_native
def test_invalid_graphs_refuse_with_matching_classes() -> None:
    cases = [
        (["a", "a"], [], "input", DuplicateNodeError),
        (["a"], [("a", "ghost")], "input", UnknownDependencyError),
        (["a", "b"], [("a", "b"), ("b", "a")], "cycle", CycleError),
    ]
    for nodes, edges, native_kind, python_class in cases:
        assert _native_raises(nodes, edges) == native_kind
        assert _python_raises(nodes, edges) is python_class


@requires_native
def test_generated_graphs_agree_and_drift_detector_catches_a_swapped_order() -> None:
    rng = seeded_rng("graph_authority_mirror", cases=60)
    for _ in range(60):
        count = rng.randint(2, 8)
        nodes = [f"n{i}" for i in range(count)]
        edges = []
        for i in range(count):
            for j in range(count):
                if i != j and rng.random() < 0.12:
                    edges.append((nodes[i], nodes[j]))
        native_kind = _native_raises(nodes, edges)
        python_kind = _python_raises(nodes, edges)
        # Python refuses cycles; native distinguishes input vs cycle.
        assert (native_kind == "cycle") == (python_kind is CycleError)
        if native_kind is None:
            assert python_kind is None
            native = graph_mirror.native_graph_order(nodes, edges)
            python = graph_mirror.python_graph_order(nodes, edges)
            graph_mirror.check_order(native, nodes, edges)
            graph_mirror.check_order(python, nodes, edges)
            if edges:
                source, target = edges[0]
                drifted = list(native)
                i, j = drifted.index(source), drifted.index(target)
                drifted[i], drifted[j] = drifted[j], drifted[i]
                with pytest.raises(graph_mirror.GraphMirrorMismatch):
                    graph_mirror.check_order(drifted, nodes, edges)


def test_drift_detector_rejects_a_deliberate_divergence() -> None:
    nodes = ["a", "b"]
    edges = [("a", "b")]
    with pytest.raises(graph_mirror.GraphMirrorMismatch):
        graph_mirror.check_order(["b", "a"], nodes, edges)
    with pytest.raises(graph_mirror.GraphMirrorMismatch):
        graph_mirror.check_order(["a"], nodes, edges)
