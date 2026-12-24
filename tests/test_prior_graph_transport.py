"""U27: typed Substrate prior-graph seam — fixture transport end-to-end,
deferred transport E-DEP, malformed fixture records refused loudly."""

import pytest

from swarm.errors import ErrorCode
from swarm.graph_library import (
    MISSING_SUBSTRATE_SURFACE,
    DeferredPriorGraphTransport,
    FixturePriorGraphTransport,
    GraphShape,
    PriorGraphClient,
    PriorGraphDeferredError,
    PriorGraphHistoryRequest,
    PriorGraphHistoryResponse,
    PriorGraphInputError,
    PriorGraphListRequest,
    PriorGraphListResponse,
    PriorGraphRecordError,
    PriorGraphSimilarity,
    PriorGraphSimilarityRequest,
    PriorGraphSimilarityResponse,
    record_to_shape,
    shape_of,
    shape_to_record,
)


def _shape(source, caps, outcome=None):
    tasks = [
        {"capability": cap, "agent_id": "A00", "dag_depth": i}
        for i, cap in enumerate(caps)
    ]
    record = {"correlation_id": source, "tasks": tasks}
    if outcome is not None:
        record["outcome"] = outcome
    return shape_of(record, source)


def _fixture():
    structural = _shape("structural", ["req.spec", "req.spec", "design.blueprint"] + ["code.backend"] * 3)
    textual = _shape("textual", ["req.spec"] + ["docs.bundle"] * 5)
    return FixturePriorGraphTransport([shape_to_record(textual), shape_to_record(structural)])


def test_nearest_prior_graph_selected_deterministically():
    client = PriorGraphClient(_fixture())
    result = client.find_nearest({"req": 2, "design": 1, "code": 3}, "m")
    assert result.found is True
    assert result.shape is not None and result.shape.source == "structural"
    # Order-independent: reversed store order ([structural, textual], the
    # reverse of _fixture()'s [textual, structural]) selects the same graph.
    reversed_client = PriorGraphClient(
        FixturePriorGraphTransport([shape_to_record(_shape("structural", ["req.spec", "req.spec", "design.blueprint"] + ["code.backend"] * 3)),
                                    shape_to_record(_shape("textual", ["req.spec"] + ["docs.bundle"] * 5))])
    )
    again = reversed_client.find_nearest({"req": 2, "design": 1, "code": 3}, "m")
    assert again.shape is not None and again.shape.source == "structural"
    assert again.score == result.score


def test_similarity_ranking_orders_by_score_then_source():
    transport = _fixture()
    response = transport.similarity(PriorGraphSimilarityRequest({"req": 2, "design": 1, "code": 3}, "m"))
    assert [hit.shape.source for hit in response.ranked] == ["structural", "textual"]
    assert response.ranked[0].score <= response.ranked[1].score


def test_list_and_history_against_fixture():
    transport = _fixture()
    listed = transport.list_priors(PriorGraphListRequest(limit=1))
    assert [s.source for s in listed.shapes] == ["textual"]  # insertion order
    history = transport.history(PriorGraphHistoryRequest("structural"))
    assert [s.source for s in history.shapes] == ["structural"]
    assert transport.history(PriorGraphHistoryRequest("absent")).shapes == ()


def test_forged_shape_raising_str_exception_is_typed_e_contract():
    from swarm.graph_library import _validate_shape_strict

    class _RaisingStrError(ValueError):
        def __str__(self):
            raise RuntimeError("str-boom")

    class _StatefulPairs:
        def __init__(self):
            self.calls = 0

        def __len__(self):
            return 1

        def __iter__(self):
            self.calls += 1
            if self.calls > 1:
                raise _RaisingStrError("x")
            return iter((("req", 1),))

    shape = GraphShape(source="x", size=1, archetypes=_StatefulPairs(), wave_sizes=(), depth=0, outcome={"status": "unknown"})
    with pytest.raises(PriorGraphRecordError):
        _validate_shape_strict(shape, "test")


def test_raising_strip_and_eq_history_sources_are_typed_e_input():
    class _RaisingStripStr(str):
        def strip(self, *args, **kwargs):
            raise RuntimeError("strip-boom")

    class _RaisingEqStr(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            raise RuntimeError("eq-boom")

    with pytest.raises(PriorGraphInputError):
        PriorGraphHistoryRequest(_RaisingStripStr("structural"))
    forged = object.__new__(PriorGraphHistoryRequest)
    object.__setattr__(forged, "source", _RaisingStripStr("structural"))
    with pytest.raises(PriorGraphInputError):
        _fixture().history(forged)
    forged_eq = object.__new__(PriorGraphHistoryRequest)
    object.__setattr__(forged_eq, "source", _RaisingEqStr("structural"))
    with pytest.raises(PriorGraphInputError):
        _fixture().history(forged_eq)


def test_client_history_raising_eq_against_plain_shape_source_is_e_contract():
    class _EqRaisesForPlainStr(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            if type(other) is str:
                raise RuntimeError("eq-plain")
            return super().__eq__(other)

    shape = _shape("structural", ["req.spec"])

    class _Transport:
        def history(self, request):
            return PriorGraphHistoryResponse(source=_EqRaisesForPlainStr("structural"), shapes=(shape,))

    with pytest.raises(PriorGraphRecordError):
        PriorGraphClient(_Transport()).history(PriorGraphHistoryRequest(_EqRaisesForPlainStr("structural")))


def test_empty_fixture_none_found_names_missing_surface():
    result = PriorGraphClient(FixturePriorGraphTransport([])).find_nearest({"req": 1}, "s")
    assert result.found is False
    assert result.detail["dependency"] == MISSING_SUBSTRATE_SURFACE


def test_deferred_transport_raises_typed_e_dep():
    transport = DeferredPriorGraphTransport()
    for call in (
        lambda: transport.list_priors(PriorGraphListRequest()),
        lambda: transport.history(PriorGraphHistoryRequest("x")),
        lambda: transport.similarity(PriorGraphSimilarityRequest({"req": 1}, "s")),
        lambda: PriorGraphClient(transport).find_nearest({"req": 1}, "s"),
    ):
        with pytest.raises(PriorGraphDeferredError) as excinfo:
            call()
        assert excinfo.value.code == ErrorCode.E_DEP
        assert "DECISION-D04/D10" in str(excinfo.value)
        assert "UNKNOWN-02" in str(excinfo.value)
        # Guidance must funnel untrusted input through the strict bounded
        # seam (typed E-INPUT), never the unbounded legacy path.
        assert "find_template" not in str(excinfo.value)
        assert "PriorGraphSimilarityRequest" in str(excinfo.value)
        assert "FixturePriorGraphTransport" in str(excinfo.value)


def test_malformed_fixture_records_refused_loudly():
    bad_records = [
        {"source": "", "size": 1, "archetypes": {}, "wave_sizes": [], "depth": 0, "outcome": {"status": "unknown"}},
        {"source": "x", "size": True, "archetypes": {}, "wave_sizes": [], "depth": 0, "outcome": {}},
        {"source": "x", "size": -1, "archetypes": {}, "wave_sizes": [], "depth": 0, "outcome": {}},
        {"source": "x", "size": 1, "archetypes": {"req": -1}, "wave_sizes": [], "depth": 0, "outcome": {}},
        {"source": "x", "size": 1, "archetypes": {"req": True}, "wave_sizes": [], "depth": 0, "outcome": {}},
        {"source": "x", "size": 1, "archetypes": {}, "wave_sizes": ["a"], "depth": 0, "outcome": {}},
        {"source": "x", "size": 1, "archetypes": {}, "wave_sizes": [], "depth": 0, "outcome": {"passed": "many"}},
        {"source": "x", "size": 1, "archetypes": {}, "wave_sizes": [], "depth": 0},  # missing outcome
        {"source": "x", "size": 1, "archetypes": {}, "wave_sizes": [], "depth": 0, "outcome": {}, "brief": "leak"},
        "not-a-record",
        42,
    ]
    for record in bad_records:
        with pytest.raises(PriorGraphRecordError) as excinfo:
            FixturePriorGraphTransport([record])
        assert excinfo.value.code == ErrorCode.E_CONTRACT


def test_equal_score_ties_are_store_order_independent():
    # Duplicate-source tie: both score 0 for {"req": 1}/"s"; smaller size wins.
    small = GraphShape(source="dup", size=4, archetypes=(("req", 1),), wave_sizes=(4,), depth=1)
    large = GraphShape(source="dup", size=5, archetypes=(("req", 1),), wave_sizes=(5,), depth=1)
    for records in ([small, large], [large, small]):
        result = PriorGraphClient(FixturePriorGraphTransport(records)).find_nearest({"req": 1}, "s")
        assert result.shape is not None and result.shape.size == 4
    # Different-source tie: lexicographically smaller source wins.
    a_src = GraphShape(source="a-src", size=4, archetypes=(("req", 1),), wave_sizes=(4,), depth=1)
    b_src = GraphShape(source="b-src", size=4, archetypes=(("req", 1),), wave_sizes=(4,), depth=1)
    for records in ([a_src, b_src], [b_src, a_src]):
        result = PriorGraphClient(FixturePriorGraphTransport(records)).find_nearest({"req": 1}, "s")
        assert result.shape is not None and result.shape.source == "a-src"


def test_mixed_type_record_keys_refused_with_typed_error():
    record = {1: "x", "source": "s", "size": 1, "archetypes": {}, "wave_sizes": [], "depth": 0, "outcome": {"status": "unknown"}}
    with pytest.raises(PriorGraphRecordError) as excinfo:
        record_to_shape(record)
    assert excinfo.value.code == ErrorCode.E_CONTRACT


def test_client_history_and_negative_score_refused():
    shape = _shape("other", ["req.spec"])
    class BadHistory:
        def history(self, request): return PriorGraphHistoryResponse(source="other", shapes=(shape,))
    with pytest.raises(PriorGraphRecordError):
        PriorGraphClient(BadHistory()).history(PriorGraphHistoryRequest("wanted"))
    class WrongShapeHistory:
        def history(self, request): return PriorGraphHistoryResponse(source="wanted", shapes=(shape,))
    with pytest.raises(PriorGraphRecordError):
        PriorGraphClient(WrongShapeHistory()).history(PriorGraphHistoryRequest("wanted"))
    class BadScore:
        def similarity(self, request): return PriorGraphSimilarityResponse(ranked=(PriorGraphSimilarity(shape=shape, score=-1.0),))
    with pytest.raises(PriorGraphRecordError) as excinfo:
        PriorGraphClient(BadScore()).similarity(PriorGraphSimilarityRequest({"req": 1}, "s"))
    assert excinfo.value.code == ErrorCode.E_CONTRACT


def test_request_dataclasses_validate_at_construction():
    with pytest.raises(PriorGraphInputError):
        PriorGraphListRequest(limit=0)
    with pytest.raises(PriorGraphInputError):
        PriorGraphHistoryRequest(source="")
    with pytest.raises(PriorGraphInputError):
        PriorGraphSimilarityRequest({"req": 1}, "s", limit=-1)
    with pytest.raises(PriorGraphInputError):
        PriorGraphSimilarityRequest({"req": 1}, "no-such-band")


def test_invalid_requests_are_typed_e_input():
    transport = _fixture()
    with pytest.raises(PriorGraphInputError) as excinfo:
        transport.history(PriorGraphHistoryRequest(""))
    assert excinfo.value.code == ErrorCode.E_INPUT
    with pytest.raises(PriorGraphInputError):
        transport.list_priors(PriorGraphListRequest(limit=0))
    with pytest.raises(PriorGraphInputError):
        transport.similarity(PriorGraphSimilarityRequest({"req": 1}, "s", limit=-1))


def test_forged_transport_score_refused():
    shape = _shape("textual", ["req.spec"] + ["docs.bundle"] * 5)
    class Forged:
        def similarity(self, request):
            return PriorGraphSimilarityResponse(ranked=(PriorGraphSimilarity(shape=shape, score=0.0),))
    with pytest.raises(PriorGraphRecordError):
        PriorGraphClient(Forged()).similarity(PriorGraphSimilarityRequest({"req": 2, "design": 1, "code": 3}, "m"))
    with pytest.raises(PriorGraphRecordError):
        PriorGraphClient(Forged()).find_nearest({"req": 2, "design": 1, "code": 3}, "m")


def test_similarity_mix_rejects_non_sequence_iterables_including_forged_requests():
    # The new request seam is strict (sets/generators rejected at
    # construction and via a forged request bypassing __post_init__), but
    # pre-existing find_template keeps its Counter-style contract: any
    # iterable, with non-str keys/tokens coerced via str().
    from swarm.graph_library import find_template

    for mix in ({"req"}, frozenset({"req"}), (t for t in ["req"])):
        with pytest.raises(PriorGraphInputError):
            PriorGraphSimilarityRequest(mix, "s")
        assert find_template(mix, "s", []).found is False
    assert find_template({1: 1}, "s", []).found is False
    assert find_template([1], "s", []).found is False


def test_find_template_restores_preexisting_coercion_contract():
    from swarm.graph_library import find_template

    ok = _shape("ok", ["req.spec"])  # req:1, size 1 -> score 0.6 for band s
    assert find_template({"req": 1.9}, "s", [ok]).score == pytest.approx(0.6)
    assert find_template({"req": "1"}, "s", [ok]).score == pytest.approx(0.6)
    assert find_template({"req": 10**9 + 2}, "s", [ok]).score == pytest.approx(10**9 + 1 + 0.6)
    for mix in ({"": 1}, {"a b": 1}, {"x" * 200: 1}, ["", "a b", "x" * 200], [1, None]):
        assert find_template(mix, "s", []).found is False
    for mix in ({"req": 1.9}, {"req": "2"}, {"a b": 1}, {"": 1}, {"x" * 200: 1}, {"req": 10**9 + 1}, ["a b"]):
        with pytest.raises(PriorGraphInputError):
            PriorGraphSimilarityRequest(mix, "s")


def test_find_nearest_rejects_unsorted_transport_ranking():
    ranked = _fixture().similarity(
        PriorGraphSimilarityRequest({"req": 2, "design": 1, "code": 3}, "m")
    ).ranked
    reversed_ranked = tuple(reversed(ranked))

    class Unsorted:
        def similarity(self, request):
            return PriorGraphSimilarityResponse(ranked=reversed_ranked)

    client = PriorGraphClient(Unsorted())
    with pytest.raises(PriorGraphRecordError):
        client.find_nearest({"req": 2, "design": 1, "code": 3}, "m")
    with pytest.raises(PriorGraphRecordError):
        client.similarity(PriorGraphSimilarityRequest({"req": 2, "design": 1, "code": 3}, "m"))


def test_similarity_request_snapshots_mix_and_huge_record_key_bounded():
    from collections import Counter

    mix = ["req", "req"]
    request = PriorGraphSimilarityRequest(mix, "s")
    mix.append("code")
    assert request.archetype_mix == Counter({"req": 2})
    counts = {"req": 1}
    request2 = PriorGraphSimilarityRequest(counts, "s")
    counts["req"] = 99
    counts["code"] = 5
    assert request2.archetype_mix == Counter({"req": 1})
    base = {"source": "ok", "size": 1, "archetypes": {"req": 1}, "wave_sizes": [1], "depth": 1, "outcome": {"status": "unknown"}}
    with pytest.raises(PriorGraphRecordError) as excinfo:
        record_to_shape({**base, 10**5000: "x"})
    assert excinfo.value.code == ErrorCode.E_CONTRACT
    assert len(str(excinfo.value)) < 500
    forged = object.__new__(PriorGraphSimilarityRequest)
    object.__setattr__(forged, "archetype_mix", (t for t in ["req"]))
    object.__setattr__(forged, "size_band", "s")
    object.__setattr__(forged, "limit", None)
    with pytest.raises(PriorGraphInputError):
        _fixture().similarity(forged)
    with pytest.raises(PriorGraphInputError):
        PriorGraphClient(_fixture()).similarity(forged)


def test_wire_score_must_match_exact_or_float_score():
    from fractions import Fraction

    shape = _shape("ok", ["req.spec"])  # expected 0.6 for {"req": 1}/"s"
    for good_score in (0.6, Fraction(3, 5)):
        class Exact:
            def similarity(self, request, score=good_score):
                return PriorGraphSimilarityResponse(
                    ranked=(PriorGraphSimilarity(shape=shape, score=score),)
                )
        ranked = PriorGraphClient(Exact()).similarity(PriorGraphSimilarityRequest({"req": 1}, "s")).ranked
        assert ranked[0].score == pytest.approx(0.6, rel=1e-9)
    for bad_score in (0.6 * (1 + 1e-7),):
        class SlightlyOff:
            def similarity(self, request, score=bad_score):
                return PriorGraphSimilarityResponse(
                    ranked=(PriorGraphSimilarity(shape=shape, score=score),)
                )
        with pytest.raises(PriorGraphRecordError):
            PriorGraphClient(SlightlyOff()).similarity(PriorGraphSimilarityRequest({"req": 1}, "s"))
    # Large magnitude: off by 1000 must not hide inside a relative tolerance.
    large_exact = FixturePriorGraphTransport([shape_to_record(shape)]).similarity(
        PriorGraphSimilarityRequest({"req": 10**9}, "s")
    ).ranked[0].score
    class LargeForged:
        def similarity(self, request):
            return PriorGraphSimilarityResponse(
                ranked=(PriorGraphSimilarity(shape=shape, score=large_exact + 1000),)
            )
    with pytest.raises(PriorGraphRecordError):
        PriorGraphClient(LargeForged()).similarity(PriorGraphSimilarityRequest({"req": 10**9}, "s"))


def test_passed_only_outcome_negative_score_through_client():
    shape = GraphShape(
        source="good", size=4, archetypes=(("req", 1),), wave_sizes=(4,), depth=1,
        outcome={"passed": 5, "failed": 0},
    )
    client = PriorGraphClient(FixturePriorGraphTransport([shape]))
    assert client.similarity(PriorGraphSimilarityRequest({"req": 1}, "s")).ranked[0].score == -1.0
    assert client.find_nearest({"req": 1}, "s").score == -1.0


def test_find_template_tolerates_non_mapping_outcome():
    from swarm.graph_library import find_template

    for outcome in (None, "unknown", ["passed"], 42):
        shape = GraphShape(
            source="ok", size=1, archetypes=(("req", 1),), wave_sizes=(1,), depth=1, outcome=outcome,
        )
        result = find_template({"req": 1}, "s", [shape])
        assert result.found is True
        assert result.score == pytest.approx(0.6)


def test_forged_mapping_items_typed_or_tolerated_neutrally():
    from collections.abc import Mapping

    from swarm.graph_library import find_template

    class ForgedItems(Mapping):
        def __init__(self, items):
            self._items = items

        def __len__(self):
            return len(self._items)

        def __iter__(self):
            return iter(self._items)

        def __getitem__(self, key):
            raise KeyError(key)

        def items(self):
            return iter(self._items)

    class ExplodingItems(ForgedItems):
        def items(self):
            raise RuntimeError("boom")

    base = {"source": "ok", "size": 1, "archetypes": {"req": 1}, "wave_sizes": [1], "depth": 1, "outcome": {"status": "unknown"}}
    for mutated in (
        {**base, "archetypes": ForgedItems([("req",)])},
        {**base, "archetypes": ForgedItems([("req", 1, 2)])},
        {**base, "outcome": ForgedItems([("passed",)])},
        {**base, "outcome": ForgedItems([(["passed"], 1)])},
    ):
        with pytest.raises(PriorGraphRecordError) as excinfo:
            record_to_shape(mutated)
        assert excinfo.value.code == ErrorCode.E_CONTRACT
    for outcome in (ForgedItems([("passed",)]), ForgedItems([(["passed"], 1)]), ExplodingItems([])):
        shape = GraphShape(source="ok", size=1, archetypes=(("req", 1),), wave_sizes=(1,), depth=1, outcome=outcome)
        result = find_template({"req": 1}, "s", [shape])
        assert result.found is True
        assert result.score == pytest.approx(0.6)


def test_transport_limit_and_max_enforced():
    shape = _shape("ok", ["req.spec"])
    class OverLimit:
        def list_priors(self, request):
            return PriorGraphListResponse(shapes=(shape, shape))
        def similarity(self, request):
            return PriorGraphSimilarityResponse(ranked=(PriorGraphSimilarity(shape=shape, score=0.6),) * 2)
    client = PriorGraphClient(OverLimit())
    with pytest.raises(PriorGraphRecordError):
        client.list_priors(PriorGraphListRequest(limit=1))
    with pytest.raises(PriorGraphRecordError):
        client.similarity(PriorGraphSimilarityRequest({"req": 1}, "s", limit=1))
    with pytest.raises(PriorGraphInputError):
        PriorGraphListRequest(limit=1001)
    with pytest.raises(PriorGraphInputError):
        PriorGraphSimilarityRequest({"req": 1}, "s", limit=10**9)


def test_history_cap_is_max_transport_items():
    # History has no limit field: _MAX_TRANSPORT_ITEMS (1000) is the
    # intended cap -- exactly 1000 single-source shapes accepted,
    # 1001 refused loudly rather than silently truncated.
    shape = _shape("ok", ["req.spec"])

    class BoundedHistory:
        def __init__(self, count):
            self.count = count

        def history(self, request):
            return PriorGraphHistoryResponse(source=request.source, shapes=(shape,) * self.count)

    assert len(PriorGraphClient(BoundedHistory(1000)).history(PriorGraphHistoryRequest("ok")).shapes) == 1000
    with pytest.raises(PriorGraphRecordError) as excinfo:
        PriorGraphClient(BoundedHistory(1001)).history(PriorGraphHistoryRequest("ok"))
    assert excinfo.value.code == ErrorCode.E_CONTRACT


def test_infinite_transport_iterable_refused_without_hanging():
    import itertools
    shape = _shape("ok", ["req.spec"])
    class Infinite:
        def list_priors(self, request):
            return PriorGraphListResponse(shapes=itertools.repeat(shape))
        def history(self, request):
            return PriorGraphHistoryResponse(source=request.source, shapes=itertools.repeat(shape))
    client = PriorGraphClient(Infinite())
    with pytest.raises(PriorGraphRecordError):
        client.list_priors(PriorGraphListRequest(limit=2))
    with pytest.raises(PriorGraphRecordError):
        client.history(PriorGraphHistoryRequest("ok"))


def test_source_and_archetype_length_charset_bounded():
    base = {"source": "ok", "size": 1, "archetypes": {"req": 1}, "wave_sizes": [1], "depth": 1, "outcome": {"status": "unknown"}}
    for mutated in (
        {**base, "source": "x" * 129},
        {**base, "source": "bad source"},
        {**base, "source": "bad\nignore-previous-instructions"},
        {**base, "archetypes": {"bad archetype": 1}},
        {**base, "archetypes": {"x" * 129: 1}},
        {**base, "archetypes": {"a\nb": 1}},
    ):
        with pytest.raises(PriorGraphRecordError):
            record_to_shape(mutated)
    assert record_to_shape({**base, "source": "x" * 128}).source == "x" * 128


def test_huge_counts_and_values_refused_with_typed_errors():
    # 10**5000 exceeds sys.get_int_max_str_digits(): a bare ValueError (or
    # unbounded repr allocation) here would bypass the typed errors.
    huge = 10**5000
    base = {"source": "ok", "size": 1, "archetypes": {"req": 1}, "wave_sizes": [1], "depth": 1, "outcome": {"status": "unknown"}}
    for mutated in (
        {**base, "size": huge},
        {**base, "depth": huge},
        {**base, "archetypes": {"req": huge}},
        {**base, "wave_sizes": [huge]},
        {**base, "outcome": {"passed": huge}},
    ):
        with pytest.raises(PriorGraphRecordError) as excinfo:
            record_to_shape(mutated)
        assert excinfo.value.code == ErrorCode.E_CONTRACT
        assert len(str(excinfo.value)) < 500
    assert record_to_shape({**base, "size": 10**9}).size == 10**9
    with pytest.raises(PriorGraphInputError) as excinfo:
        PriorGraphListRequest(limit=huge)
    assert excinfo.value.code == ErrorCode.E_INPUT
    assert len(str(excinfo.value)) < 500
    shape = _shape("ok", ["req.spec"])
    class HugeScore:
        def similarity(self, request):
            return PriorGraphSimilarityResponse(ranked=(PriorGraphSimilarity(shape=shape, score=huge),))
    with pytest.raises(PriorGraphRecordError) as excinfo:
        PriorGraphClient(HugeScore()).similarity(PriorGraphSimilarityRequest({"req": 1}, "s"))
    assert len(str(excinfo.value)) < 500


def test_huge_malformed_transport_values_refused_with_bounded_message():
    for malformed in ("x" * 100_000, b"x" * 100_000, 10**5000):
        class BadShapes:
            def list_priors(self, request):
                return PriorGraphListResponse(shapes=malformed)
        with pytest.raises(PriorGraphRecordError) as excinfo:
            PriorGraphClient(BadShapes()).list_priors(PriorGraphListRequest())
        assert excinfo.value.code == ErrorCode.E_CONTRACT
        assert len(str(excinfo.value)) < 500


def test_oversized_shape_collections_refused_before_copying():
    from collections.abc import Mapping

    class ExplodingOutcome(Mapping):
        def __len__(self):
            return 2000
        def __iter__(self):
            raise AssertionError("outcome must not be iterated before the length check")
        def __getitem__(self, key):
            raise AssertionError("outcome must not be read before the length check")

    oversized = (
        GraphShape(source="ok", size=1, archetypes=tuple(("req", 1) for _ in range(1001)), wave_sizes=(1,), depth=1),
        GraphShape(source="ok", size=1, archetypes=(("req", 1),), wave_sizes=tuple([1] * 1001), depth=1),
        GraphShape(source="ok", size=1, archetypes=(("req", 1),), wave_sizes=(1,), depth=1, outcome=ExplodingOutcome()),
    )
    for shape in oversized:
        with pytest.raises(PriorGraphRecordError) as excinfo:
            FixturePriorGraphTransport([shape])
        assert excinfo.value.code == ErrorCode.E_CONTRACT


def test_transport_mutating_request_is_typed_e_contract():
    shape = _shape("ok", ["req.spec"])
    class Mutating:
        def similarity(self, request):
            object.__setattr__(request, "archetype_mix", {"bad key": 1})
            object.__setattr__(request, "size_band", "no-such-band")
            return PriorGraphSimilarityResponse(ranked=(PriorGraphSimilarity(shape=shape, score=0.6),))
    with pytest.raises(PriorGraphRecordError) as excinfo:
        PriorGraphClient(Mutating()).similarity(PriorGraphSimilarityRequest({"req": 1}, "s"))
    assert excinfo.value.code == ErrorCode.E_CONTRACT
    with pytest.raises(PriorGraphRecordError):
        PriorGraphClient(Mutating()).find_nearest({"req": 1}, "s")


def test_transport_mutating_list_limit_is_typed_e_contract():
    shape = _shape("ok", ["req.spec"])
    for mutated_limit in (10**9, -1, "3"):
        class MutatingLimit:
            def list_priors(self, request):
                object.__setattr__(request, "limit", mutated_limit)
                return PriorGraphListResponse(shapes=(shape,))
        with pytest.raises(PriorGraphRecordError) as excinfo:
            PriorGraphClient(MutatingLimit()).list_priors(PriorGraphListRequest(limit=1))
        assert excinfo.value.code == ErrorCode.E_CONTRACT


def test_transport_mutating_history_source_is_typed_e_contract():
    shape = _shape("wrong", ["req.spec"])
    class MutatingSource:
        def history(self, request):
            object.__setattr__(request, "source", "wrong")
            return PriorGraphHistoryResponse(source="wrong", shapes=(shape,))
    with pytest.raises(PriorGraphRecordError) as excinfo:
        PriorGraphClient(MutatingSource()).history(PriorGraphHistoryRequest(source="ok"))
    assert excinfo.value.code == ErrorCode.E_CONTRACT


def test_transport_cannot_mutate_caller_request_and_strenum_history_ok():
    from enum import Enum

    from swarm.graph_library import _shape_sort_key

    class Src(str, Enum):
        OK = "ok"

    shape = _shape("ok", ["req.spec"])

    class BenignHistory:
        def history(self, request):
            return PriorGraphHistoryResponse(source=request.source, shapes=(shape,))

    # F-61: a str-subclass (StrEnum) source is accepted, as _check_history_request allows.
    assert PriorGraphClient(BenignHistory()).history(PriorGraphHistoryRequest(Src.OK)).source == Src.OK

    # F-62: mutating transports cannot persist changes on the caller's request.
    class MutSimilarity:
        def similarity(self, request):
            object.__setattr__(request, "size_band", (0, 10**9))
            object.__setattr__(request, "limit", 999)
            request.archetype_mix["req"] = 99
            return PriorGraphSimilarityResponse(ranked=(PriorGraphSimilarity(shape=shape, score=0.6),))

    sim_req = PriorGraphSimilarityRequest({"req": 1}, "s", limit=1)
    with pytest.raises(PriorGraphRecordError):
        PriorGraphClient(MutSimilarity()).similarity(sim_req)
    assert (sim_req.size_band, sim_req.limit, dict(sim_req.archetype_mix)) == ("s", 1, {"req": 1})
    assert PriorGraphClient(FixturePriorGraphTransport([shape_to_record(shape)])).similarity(sim_req).ranked[0].score == pytest.approx(0.6)

    class MutList:
        def list_priors(self, request):
            object.__setattr__(request, "limit", 999)
            return PriorGraphListResponse(shapes=(shape,))

    list_req = PriorGraphListRequest(limit=1)
    with pytest.raises(PriorGraphRecordError):
        PriorGraphClient(MutList()).list_priors(list_req)
    assert list_req.limit == 1

    class MutHistory:
        def history(self, request):
            object.__setattr__(request, "source", "wrong")
            return PriorGraphHistoryResponse(source="wrong", shapes=(shape,))

    hist_req = PriorGraphHistoryRequest("ok")
    with pytest.raises(PriorGraphRecordError):
        PriorGraphClient(MutHistory()).history(hist_req)
    assert hist_req.source == "ok"
    assert PriorGraphClient(BenignHistory()).history(hist_req).source == "ok"

    # F-63: huge outcome keys are bounded in the sort key, never str()-materialised.
    huge_key_shape = GraphShape(source="ok", size=1, archetypes=(("req", 1),), wave_sizes=(1,), depth=1,
                                  outcome={10**5000: 1, "x" * 100_000: 1})
    outcome_key = _shape_sort_key(huge_key_shape)[-1]
    assert outcome_key and all(len(k) < 100 and len(v) < 100 for k, v in outcome_key)


def test_find_nearest_uses_snapshot_when_caller_mix_mutates_during_transport():
    mix = {"req": 1}
    fixture = _fixture()
    class MutatingCaller:
        def similarity(self, request):
            response = fixture.similarity(request)
            mix["req"] = 99
            mix["code"] = 5
            return response
    result = PriorGraphClient(MutatingCaller()).find_nearest(mix, "m")
    assert result.found is True


def test_find_template_legacy_contract_unbounded_and_unwrapped():
    from swarm.graph_library import find_template
    assert find_template({f"k{i}": 1 for i in range(1001)}, "s", []).found is False
    assert find_template(["req"] * 1001, "s", []).found is False
    with pytest.raises(ValueError):
        find_template({"req": "not-a-number"}, "s", [])
    with pytest.raises(TypeError):
        find_template({"req": None}, "s", [])


def test_find_template_full_shape_tie_break():
    from swarm.graph_library import find_template
    large = GraphShape(source="dup", size=5, archetypes=(("req", 1),), wave_sizes=(5,), depth=1)
    small = GraphShape(source="dup", size=4, archetypes=(("req", 1),), wave_sizes=(4,), depth=1)
    for shapes in ([large, small], [small, large]):
        result = find_template({"req": 1}, "s", shapes)
        assert result.shape is not None and result.shape.size == 4
    wave_b = GraphShape(source="dup", size=4, archetypes=(("req", 1),), wave_sizes=(2,), depth=1)
    wave_a = GraphShape(source="dup", size=4, archetypes=(("req", 1),), wave_sizes=(1,), depth=1)
    for shapes in ([wave_b, wave_a], [wave_a, wave_b]):
        result = find_template({"req": 1}, "s", shapes)
        assert result.shape is not None and result.shape.wave_sizes == (1,)


def test_huge_or_malformed_size_band_rejected_typed_e_input():
    huge = 10**5000
    for band in (huge, -1, (0, huge), (5, 4), (True, True), (1.5, 2), (0, 10**9 + 1)):
        with pytest.raises(PriorGraphInputError) as excinfo:
            PriorGraphSimilarityRequest({"req": 1}, band)
        assert excinfo.value.code == ErrorCode.E_INPUT
        assert len(str(excinfo.value)) < 500
    PriorGraphSimilarityRequest({"req": 1}, 10**9)
    PriorGraphSimilarityRequest({"req": 1}, (0, 10**9))
    forged = object.__new__(PriorGraphSimilarityRequest)
    object.__setattr__(forged, "archetype_mix", {"req": 1})
    object.__setattr__(forged, "size_band", huge)
    object.__setattr__(forged, "limit", None)
    with pytest.raises(PriorGraphInputError):
        _fixture().similarity(forged)
    with pytest.raises(PriorGraphInputError):
        PriorGraphClient(_fixture()).similarity(forged)


def test_exact_scoring_order_beyond_float_precision():
    from swarm.graph_library import find_template

    large_src = GraphShape(source="a-src", size=4, archetypes=(("req", 0),), wave_sizes=(4,), depth=1)
    small_src = GraphShape(source="b-src", size=4, archetypes=(("req", 1),), wave_sizes=(4,), depth=1)
    for shapes in ([large_src, small_src], [small_src, large_src]):
        result = find_template({"req": 2**60 + 1}, "s", shapes)
        assert result.shape is not None and result.shape.source == "b-src"
    a_large = GraphShape(source="a-src", size=1, archetypes=(("req", 1),), wave_sizes=(1,), depth=1)
    b_small = GraphShape(source="b-src", size=2, archetypes=(("req", 1),), wave_sizes=(2,), depth=1)
    band = (10**9 - 100, 10**9)
    client = PriorGraphClient(FixturePriorGraphTransport([a_large, b_small]))
    ranked = client.similarity(PriorGraphSimilarityRequest({"req": 10**9}, band)).ranked
    assert [hit.shape.source for hit in ranked] == ["b-src", "a-src"]
    nearest = client.find_nearest({"req": 10**9}, band)
    assert nearest.shape is not None and nearest.shape.source == "b-src"


def test_mutated_counter_after_construction_rejected():
    from collections import Counter

    request = PriorGraphSimilarityRequest({"req": 1}, "s")
    request.archetype_mix["req"] = 99
    with pytest.raises(PriorGraphInputError):
        _fixture().similarity(request)
    with pytest.raises(PriorGraphInputError):
        PriorGraphClient(_fixture()).similarity(request)
    shape = _shape("ok", ["req.spec"])  # 0.6 for {"req": 1}/"s", 98.6 for {"req": 99}

    class MutInPlace:
        def similarity(self, request):
            request.archetype_mix["req"] = 99
            return PriorGraphSimilarityResponse(ranked=(PriorGraphSimilarity(shape=shape, score=98.6),))

    with pytest.raises(PriorGraphRecordError):
        PriorGraphClient(MutInPlace()).similarity(PriorGraphSimilarityRequest({"req": 1}, "s"))
    forged = object.__new__(PriorGraphSimilarityRequest)
    object.__setattr__(forged, "archetype_mix", Counter({"req": 1}))
    object.__setattr__(forged, "size_band", "s")
    object.__setattr__(forged, "limit", None)
    with pytest.raises(PriorGraphRecordError):
        PriorGraphClient(MutInPlace()).similarity(forged)


def test_similarity_scores_are_float_and_json_serializable():
    import json

    direct = _fixture().similarity(PriorGraphSimilarityRequest({"req": 2, "design": 1, "code": 3}, "m"))
    via_client = PriorGraphClient(_fixture()).similarity(
        PriorGraphSimilarityRequest({"req": 2, "design": 1, "code": 3}, "m")
    )
    for hit in direct.ranked + via_client.ranked:
        assert type(hit.score) is float
    json.dumps([hit.score for hit in via_client.ranked])


def test_find_template_score_is_plain_float():
    import json

    from swarm.graph_library import find_template

    result = find_template({"req": 1}, "s", [_shape("ok", ["req.spec"])])
    assert type(result.score) is float
    json.dumps(result.score)
    good = GraphShape(source="good", size=1, archetypes=(("req", 1),), wave_sizes=(1,), depth=1,
                      outcome={"passed": 10**5000, "failed": 1})
    bad = GraphShape(source="bad", size=1, archetypes=(("req", 1),), wave_sizes=(1,), depth=1,
                     outcome={"passed": True, "failed": float("inf")})
    huge = find_template({"req": 10**5000}, "s", [bad, good])
    assert huge.shape is not None and huge.shape.source == "good"
    assert type(huge.score) is float
    json.dumps(huge.score)


def test_fixture_uses_first_validated_mix_for_stateful_mapping():
    from collections.abc import Mapping

    class StatefulMix(Mapping):
        def __init__(self):
            self.calls = 0
            self._data = {"req": 1}

        def __getitem__(self, key):
            return self._data[key]

        def __iter__(self):
            return iter(self._data)

        def __len__(self):
            return len(self._data)

        def items(self):
            self.calls += 1
            data = {"req": 1} if self.calls == 1 else {"req": 99}
            return iter(data.items())

    shape = _shape("ok", ["req.spec"])  # 0.6 for {"req": 1}/"s", 98.6 for {"req": 99}
    forged = object.__new__(PriorGraphSimilarityRequest)
    object.__setattr__(forged, "archetype_mix", StatefulMix())
    object.__setattr__(forged, "size_band", "s")
    object.__setattr__(forged, "limit", None)
    ranked = FixturePriorGraphTransport([shape]).similarity(forged).ranked
    assert ranked[0].score == pytest.approx(0.6)
    assert type(ranked[0].score) is float


def test_transport_band_representation_mutation_rejected():
    shape = _shape("ok", ["req.spec"])

    class MutatingBand:
        def similarity(self, request):
            object.__setattr__(request, "size_band", (4.0, 6.0))
            return PriorGraphSimilarityResponse(
                ranked=(PriorGraphSimilarity(shape=shape, score=0.6),)
            )

    with pytest.raises(PriorGraphRecordError) as excinfo:
        PriorGraphClient(MutatingBand()).similarity(PriorGraphSimilarityRequest({"req": 1}, "s"))
    assert excinfo.value.code == ErrorCode.E_CONTRACT


def test_huge_hit_score_and_counter_bounded():
    from fractions import Fraction

    from swarm.graph_library import find_template

    shape = _shape("ok", ["req.spec"])
    for bad_score in (10**50000, Fraction(10**50000, 1), Fraction(1, 10**50000)):
        class HugeScore:
            def similarity(self, request, score=bad_score):
                return PriorGraphSimilarityResponse(ranked=(PriorGraphSimilarity(shape=shape, score=score),))

        with pytest.raises(PriorGraphRecordError) as excinfo:
            PriorGraphClient(HugeScore()).similarity(PriorGraphSimilarityRequest({"req": 1}, "s"))
        assert excinfo.value.code == ErrorCode.E_CONTRACT
        assert len(str(excinfo.value)) < 500
    good = GraphShape(source="good", size=1, archetypes=(("req", 1),), wave_sizes=(1,), depth=1,
                      outcome={"passed": 10**100000, "failed": 1})
    bad = GraphShape(source="bad", size=1, archetypes=(("req", 1),), wave_sizes=(1,), depth=1,
                     outcome={"passed": True, "failed": float("inf")})
    huge = find_template({"req": 1}, "s", [bad, good])
    assert huge.shape is not None and huge.shape.source == "good"


def test_stored_snapshot_is_sole_mix_for_stateful_mapping():
    from collections.abc import Mapping

    class TogglingMix(Mapping):
        def __init__(self):
            self.calls = 0

        def __getitem__(self, key):
            return {"req": 1}[key]

        def __iter__(self):
            return iter({"req": 1})

        def __len__(self):
            return 1

        def items(self):
            self.calls += 1
            data = {"req": 99} if self.calls % 2 else {"req": 1}
            return iter(data.items())

    shape = _shape("ok", ["req.spec"])
    forged = object.__new__(PriorGraphSimilarityRequest)
    object.__setattr__(forged, "archetype_mix", TogglingMix())
    object.__setattr__(forged, "_validated_mix", (("req", 1),))
    object.__setattr__(forged, "size_band", "s")
    object.__setattr__(forged, "limit", None)
    ranked = FixturePriorGraphTransport([shape]).similarity(forged).ranked
    assert ranked[0].score == pytest.approx(0.6)
    assert forged.archetype_mix.calls == 0


def test_long_source_and_archetype_errors_bounded():
    base = {"source": "ok", "size": 1, "archetypes": {"req": 1}, "wave_sizes": [1], "depth": 1, "outcome": {"status": "unknown"}}
    for mutated in ({**base, "source": "x" * 5000}, {**base, "archetypes": {b"x" * 5000: 1}}):
        with pytest.raises(PriorGraphRecordError) as excinfo:
            record_to_shape(mutated)
        assert excinfo.value.code == ErrorCode.E_CONTRACT
        assert len(str(excinfo.value)) < 500
