"""Pytest plugin for CI: ``-p scripts._ci_pytest_shard --shard I/N`` keeps the test files of shard I out of N.

Collection is the same as in a full run; the other shards' tests are deselected. A file's shard depends only on its path, so
the N shards cover every file exactly once even if their collected tests differ.
"""

from __future__ import annotations

import zlib
from itertools import compress
from operator import not_

import pytest


def parse_shard(spec: str) -> tuple[int, int]:
    index, _, total = spec.partition("/")
    if not (spec.isascii() and index.isdigit() and total.isdigit() and 1 <= int(index) <= int(total)):
        raise pytest.UsageError(f"--shard wants I/N with 1 <= I <= N, got {spec!r}")
    return int(index), int(total)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--shard", default=None, help="I/N: run only the test files of shard I out of N.")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    spec = config.getoption("--shard")
    if spec is None:
        return
    index, total = parse_shard(spec)
    mine = [zlib.crc32(item.nodeid.partition("::")[0].encode()) % total == index - 1 for item in items]
    dropped = list(compress(items, map(not_, mine)))
    items[:] = list(compress(items, mine))
    if dropped:
        config.hook.pytest_deselected(items=dropped)
