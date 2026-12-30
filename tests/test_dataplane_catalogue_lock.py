"""The sqlite CF-SWARM lifecycles equal the substrate catalogue (packages/mcp-server/src/dataplane/catalogue/swarm.ts).

The literals are the catalogue's `states` and the edge of each `transitions` line; a change on either side is made here
too. Nothing is derived from `CHARTS`."""
from __future__ import annotations

import pytest

from swarm.dataplane.core import CHARTS

CATALOGUE = {
    "CF-SWARM-05": (
        "owned suspect orphaned adopted cancelled",
        "owned>suspect suspect>owned suspect>orphaned orphaned>adopted orphaned>cancelled adopted>suspect"),
    "CF-SWARM-09": (
        "offered accepted running returned expired",
        "offered>accepted accepted>running running>returned offered>expired running>expired accepted>expired"),
    "CF-SWARM-16": (
        "single racing settled cancelled",
        "single>racing racing>settled settled>cancelled racing>single cancelled>single"),
}


@pytest.mark.parametrize("feature", sorted(CATALOGUE))
def test_the_chart_is_the_catalogues(feature: str) -> None:
    states, edges = CATALOGUE[feature]
    initial, moves = CHARTS[feature]
    assert {f"{a}>{b}" for a, b in moves} == set(edges.split())
    assert {initial, *(state for edge in moves for state in edge)} == set(states.split())
