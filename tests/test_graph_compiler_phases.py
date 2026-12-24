"""U7 (FSM-CORE): Ultrathink node-kind mapping yields verdict-bearing phases.

Proves the G2 predicate: a fixture Ultrathink graph covering every mapped
node-kind compiles to phases with the pinned phase-kinds and verdict slots,
an unknown kind is refused loudly, and compilation is deterministic.
Also pins the negative control: kindless existing inputs and the
graph_planner/graph_mirror path behave as before.
"""
from __future__ import annotations

import pytest

from swarm.errors import SwarmError
from swarm.graph_compiler import NODE_KIND_TO_PHASE_KIND, compile_graph
from swarm.scheduler_ports import PhaseVerdict, WorkflowStage

KINDS = ["understand", "compare", "decompose", "generate", "refine", "critique", "synthesize"]


def _fixture() -> dict:
    nodes = []
    prev = None
    for i, kind in enumerate(KINDS, 1):
        nodes.append({"id": f"n{i}", "kind": kind, "depends_on": [prev] if prev else []})
        prev = f"n{i}"
    return {"graph_id": "ut-u7", "nodes": nodes}


def test_mapping_covers_seven_kinds_with_workflow_stage_values():
    assert set(NODE_KIND_TO_PHASE_KIND) == set(KINDS)
    assert set(NODE_KIND_TO_PHASE_KIND.values()) <= {s.value for s in WorkflowStage}
    assert NODE_KIND_TO_PHASE_KIND == {
        "understand": "discussing",
        "compare": "discussing",
        "decompose": "planning",
        "generate": "executing",
        "refine": "executing",
        "critique": "verification",
        "synthesize": "planned",
    }


def test_compile_yields_verdict_bearing_phases():
    record = compile_graph(_fixture(), origin="ultrathink")
    phases = record["phases"]
    assert [p["id"] for p in phases] == [f"n{i}" for i in range(1, 8)]
    assert [p["kind"] for p in phases] == KINDS
    assert [p["phase_kind"] for p in phases] == [NODE_KIND_TO_PHASE_KIND[k] for k in KINDS]
    allowed = [v.value for v in PhaseVerdict]
    for phase in phases:
        assert phase["verdict"] == PhaseVerdict.UNVERIFIED.value
        assert phase["allowed_verdicts"] == allowed
        assert "passed" in phase["allowed_verdicts"]
    assert phases[0]["depends_on"] == []
    assert phases[1]["depends_on"] == ["n1"]


def test_native_node_id_and_step_id_kinds_resolve():
    for key in ("node_id", "step_id"):
        record = compile_graph([{key: "a", "kind": "critique"}])
        assert record["phases"][0]["kind"] == "critique"
        assert record["phases"][0]["phase_kind"] == "verification"
    with pytest.raises(SwarmError) as ei:
        compile_graph([{"node_id": "a", "kind": "explore"}])
    assert "graph-unknown-node-kind" in str(ei.value) and "a" in str(ei.value)
    # Mixed node_id/id tasks keep their own kinds (wave-id keying only).
    mixed = compile_graph([{"node_id": "a", "kind": "critique"}, {"id": "b"}])
    assert [(p["id"], p["kind"]) for p in mixed["phases"]] == [("None", "critique"), ("b", None)]
    # Two node_id-only tasks collide on scheduled id "None": refused
    # loudly (duplicate-id on the compile path, bad-shape in _node_kinds),
    # never order-dependently overwritten onto one kind.
    with pytest.raises(SwarmError):
        compile_graph([{"node_id": "a", "kind": "critique"}, {"node_id": "b"}])
    from swarm.graph_compiler import _node_kinds
    with pytest.raises(SwarmError, match="graph-bad-shape"):
        _node_kinds([{"node_id": "a", "kind": "critique"}, {"node_id": "b"}])


def test_unknown_kind_refused_loudly():
    doc = {"nodes": [{"id": "n1", "kind": "explore", "depends_on": []}]}
    with pytest.raises(SwarmError) as ei:
        compile_graph(doc, origin="ultrathink")
    msg = str(ei.value)
    assert "graph-unknown-node-kind" in msg
    assert "n1" in msg and "explore" in msg


def test_compile_twice_identical_and_dep_order_insensitive():
    a = compile_graph(_fixture(), origin="ultrathink")
    b = compile_graph(_fixture(), origin="ultrathink")
    assert a == b
    shuffled = {"graph_id": "ut-u7", "nodes": [
        {"id": "n2", "kind": "compare", "depends_on": ["n1"]},
        {"id": "n1", "kind": "understand", "depends_on": []},
    ]}
    record = compile_graph(shuffled, origin="ultrathink")
    assert [p["id"] for p in record["phases"]] == ["n1", "n2"]


def test_kindless_existing_inputs_unchanged_with_default_phase():
    record = compile_graph([{"id": "a", "depends_on": []}, {"id": "b", "depends_on": ["a"]}])
    assert record["nodes"] == ["a", "b"]
    assert record["waves"] == [["a"], ["b"]]
    assert [p["phase_kind"] for p in record["phases"]] == ["undiscussed", "undiscussed"]
    assert [p["kind"] for p in record["phases"]] == [None, None]
    assert all(p["verdict"] == "unverified" for p in record["phases"])


@pytest.mark.parametrize("key", ["deps", "after", "dependencies"])
def test_phase_depends_on_normalises_alternative_dep_keys(key):
    # Alternative dep keys are a document-path normalisation; the phases
    # must carry exactly what the scheduler scheduled.
    record = compile_graph({"nodes": [{"id": "a"}, {"id": "b", key: ["a", "a"]}]})
    phases = {p["id"]: p for p in record["phases"]}
    assert phases["a"]["depends_on"] == []
    assert phases["b"]["depends_on"] == ["a"]
    assert record["waves"] == [["a"], ["b"]]


def test_native_alt_dep_keys_do_not_create_unchecked_phase_deps():
    # Native lists stay uninterpreted (oracle parity): an alt key the
    # scheduler ignores must not reappear as a phase dependency.
    record = compile_graph([{"id": "a"}, {"id": "b", "deps": ["ghost"]}])
    phases = {p["id"]: p for p in record["phases"]}
    assert phases["b"]["depends_on"] == []
    assert record["waves"] == [["a", "b"]]


def test_digest_binds_phases_graph_id_origin_and_coerced_ids():
    import hashlib
    import json

    from swarm.graph_compiler import _digest, _digest_v1

    base = compile_graph([{"id": 1, "kind": "critique"}], origin="ultrathink")
    assert base["phases"][0]["id"] == "1"
    assert base["phases"][0]["phase_kind"] == "verification"
    # The cited ``digest`` keeps the v1 formula (id+depends_on only), so
    # pre-existing plan records/corpus citations still recompute for
    # verifiers that never dispatch on compiler_version.
    v1 = hashlib.sha256(json.dumps(
        [{"id": "1", "depends_on": []}], sort_keys=True, separators=(",", ":")
    ).encode("utf-8")).hexdigest()
    assert base["digest"] == v1 == _digest_v1([{"id": "1", "depends_on": []}])
    # Legacy v1 sorted deps (the old ``_digest`` used
    # ``sorted(t["depends_on"])``): an out-of-order dep list digests
    # sorted, so existing citations still recompute.
    ordered = compile_graph([{"id": "a"}, {"id": "c"}, {"id": "b", "depends_on": ["c", "a"]}])
    legacy = hashlib.sha256(json.dumps(
        [{"id": "a", "depends_on": []}, {"id": "c", "depends_on": []},
         {"id": "b", "depends_on": ["a", "c"]}], sort_keys=True, separators=(",", ":")
    ).encode("utf-8")).hexdigest()
    assert ordered["digest"] == legacy
    assert base["digest"] == compile_graph([{"id": 1}], origin="ultrathink")["digest"]
    assert base["digest"] == compile_graph(
        [{"id": 1, "kind": "critique"}], origin="swarm"
    )["digest"]
    # The full tamper-evident binding lives in ``digest_v2``.
    assert base["digest_v2"] != compile_graph([{"id": 1}], origin="ultrathink")["digest_v2"]
    assert base["digest_v2"] != compile_graph(
        {"graph_id": "g2", "nodes": [{"id": 1, "kind": "critique"}]}, origin="ultrathink"
    )["digest_v2"]
    assert base["digest_v2"] != compile_graph(
        [{"id": 1, "kind": "critique"}], origin="swarm"
    )["digest_v2"]
    view = [{"id": "1", "depends_on": []}]
    good = _digest(view, base["phases"], base["waves"], origin="ultrathink")
    tampered = [dict(base["phases"][0], verdict="passed", allowed_verdicts=["passed"])]
    assert good != _digest(view, tampered, base["waves"], origin="ultrathink")
    # A missing or duplicate phase REFUSES (no kindless fallback, no
    # first-copy binding): direct _digest callers get a loud refusal.
    with pytest.raises(SwarmError, match="graph-bad-shape"):
        _digest(view, [], base["waves"], origin="ultrathink")
    with pytest.raises(SwarmError, match="graph-bad-shape"):
        _digest(view, base["phases"] + base["phases"], base["waves"], origin="ultrathink")
    assert _digest([{"id": 1, "depends_on": []}], base["phases"], base["waves"],
                   origin="ultrathink") == good
    # Identical str() keying everywhere: 1 and "1" are the same node, so
    # the pair is a duplicate, refused by validate_graph before phases.
    with pytest.raises(SwarmError, match="graph-duplicate-id"):
        compile_graph([{"id": 1}, {"id": "1"}])


def test_sequence_and_mapping_sources_accepted():
    from types import MappingProxyType

    record = compile_graph((MappingProxyType({"id": "a"}),))
    assert record["nodes"] == ["a"]
    doc = compile_graph({"nodes": ({"id": "a"}, {"id": "b", "deps": ["a"]})})
    assert doc["waves"] == [["a"], ["b"]]


def test_digest_covers_node_kinds():
    base = {"id": "n1", "depends_on": []}
    critique = compile_graph([{**base, "kind": "critique"}])
    generate = compile_graph([{**base, "kind": "generate"}])
    kindless = compile_graph([base])
    # Kinds bind in digest_v2; the cited v1 ``digest`` (id+depends_on
    # only) is kind-insensitive by design, so old citations recompute.
    assert critique["digest_v2"] != generate["digest_v2"]
    assert critique["digest_v2"] != kindless["digest_v2"]
    assert critique["digest"] == generate["digest"] == kindless["digest"]
    # Kinds mapping to the same phase_kind still digest differently.
    understand = compile_graph([{**base, "kind": "understand"}])
    compare = compile_graph([{**base, "kind": "compare"}])
    assert understand["digest_v2"] != compare["digest_v2"]


def test_compiler_version_bumped_for_digest_formula_change():
    from swarm.graph_compiler import COMPILER_VERSION

    # Schema v2 gains phases + digest_v2 (which binds graph_id/origin/
    # waves/phases); the cited ``digest`` stays on the v1 formula so
    # existing records recompute without compiler_version dispatch.
    assert COMPILER_VERSION == "2"
    record = compile_graph([{"id": "a"}])
    assert record["compiler_version"] == "2"
    assert record["digest_v2"] != record["digest"]


def test_native_lazy_iterables_accepted_document_path_unchanged():
    # Native path previously passed lazy iterables through to validate_graph.
    assert compile_graph((t for t in [{"id": "a"}, {"id": "b", "depends_on": ["a"]}]))["waves"] == [["a"], ["b"]]
    assert compile_graph(iter([{"id": "a"}]))["nodes"] == ["a"]
    with pytest.raises(SwarmError):
        compile_graph({"nodes": (t for t in [{"id": "a"}])})
    # Sets, other Sequences and Mappings refuse type-named on both paths
    # (not per-item shape errors); generators stay native-only above.
    for bad in ({"a"}, frozenset({"a"}), bytearray(b"a"), range(1), memoryview(b"a")):
        with pytest.raises(SwarmError, match=r"graph tasks must be a list, got"):
            compile_graph(bad)
    with pytest.raises(SwarmError, match=r"graph tasks must be a list, got dict"):
        compile_graph({"nodes": {"a": {"id": "a"}}})


@pytest.mark.parametrize(
    "bad",
    [None, 42, "n1", [42], {"nodes": [42]}, {"nodes": "a"}],
)
def test_malformed_sources_refuse_with_typed_bad_shape(bad):
    with pytest.raises(SwarmError) as ei:
        compile_graph(bad)
    assert "graph-bad-shape" in str(ei.value)


def test_planner_and_mirror_negative_control():
    from swarm.graph_mirror import python_graph_order
    from swarm.graph_planner import plan_graph

    plan = plan_graph([{"id": "a"}, {"id": "b", "dependencies": ["a"]}])
    assert list(plan.order) == ["a", "b"]
    assert python_graph_order(["a", "b"], [("a", "b")]) == ["a", "b"]
