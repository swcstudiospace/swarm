"""Pytest plugin for CI: ``-p scripts._ci_pytest_shard --shard I/N`` keeps the test files of shard I out of N.

Collection is the same as in a full run; the other shards' tests are deselected. A file's shard depends only on its path, so
the N shards cover every file exactly once even if their collected tests differ.
"""

from __future__ import annotations

import zlib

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
    kept: list[pytest.Item] = []
    dropped: list[pytest.Item] = []
    for item in items:
        path = item.nodeid.partition("::")[0]
        (kept if zlib.crc32(path.encode()) % total == index - 1 else dropped).append(item)
    items[:] = kept
    config.hook.pytest_deselected(items=dropped)
