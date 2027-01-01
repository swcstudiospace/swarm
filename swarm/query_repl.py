"""Generic table/column listing over a descriptor of column rows.

Each row is a mapping with ``table_name`` and ``column_name`` keys, as
returned by a catalog DESCRIBE. The generic branch must filter on the
row's own ``column_name`` value, never on ``table.column_name``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from .continuum import kernel


def _rows(descriptor: Any) -> list[Mapping[str, Any]]:
    if isinstance(descriptor, Mapping):
        rows = descriptor.get("columns") or descriptor.get("rows") or []
    else:
        rows = descriptor
    return [r for r in rows if isinstance(r, Mapping)]


def describe_table(descriptor: Any, table: str) -> list[str]:
    return [
        str(r["column_name"])
        for r in _rows(descriptor)
        if r.get("table_name") == table and r.get("column_name")
    ]


def show_tables(descriptor: Any) -> dict[str, list[str]]:
    tables: dict[str, list[str]] = {}

    def add_column(row: Mapping[str, Any]) -> None:
        table = row.get("table_name")
        column_name = row.get("column_name")
        if table and column_name:
            tables.setdefault(str(table), []).append(str(column_name))

    kernel.each(add_column, _rows(descriptor))
    return tables
