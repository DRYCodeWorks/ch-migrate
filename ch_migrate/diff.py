"""Schema comparison: field-by-field structured diff between two Schema objects."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal

from ch_migrate.introspect import (
    ColumnDefinition,
    Schema,
    TableDefinition,
)


@dataclass
class SchemaDiff:
    name: str
    obj_type: str  # "table", "view", "materialized_view", "dictionary"
    status: DiffStatus
    field_diffs: list[FieldDiff] = field(default_factory=list)


class DiffStatus(str, Enum):
    IN_SYNC = "in_sync"
    MODIFIED = "modified"
    LOCAL_ONLY = "local_only"
    REMOTE_ONLY = "remote_only"


@dataclass
class FieldDiff:
    field_name: str
    local_value: str | None
    remote_value: str | None
    message: str


# The column fields compared, in order: attribute, its name in a message, and whether the
# message shows both values.
_COLUMN_FIELDS = (
    ("type", "type", True),
    ("default_kind", "default kind", False),
    ("default_expr", "default expression", False),
    ("codec", "codec", True),
)


def compare_schemas(local: Schema, live: Schema) -> list[SchemaDiff]:
    """Compare two Schema objects and return a list of differences.

    Args:
        local: Schema from local snapshot files.
        live: Schema from the live database.

    Returns:
        List of SchemaDiff objects. Empty list means schemas are in sync.
    """
    results: list[SchemaDiff] = []

    type_map: list[tuple[str, dict, dict]] = [
        ("table", local.tables, live.tables),
        ("view", local.views, live.views),
        ("materialized_view", local.materialized_views, live.materialized_views),
        ("dictionary", local.dictionaries, live.dictionaries),
    ]

    for obj_type, local_objs, live_objs in type_map:
        for name in dict.fromkeys([*local_objs, *live_objs]):
            local_obj = local_objs.get(name)
            live_obj = live_objs.get(name)
            field_diffs: list[FieldDiff] = []

            if local_obj and not live_obj:
                status = DiffStatus.LOCAL_ONLY
            elif live_obj and not local_obj:
                status = DiffStatus.REMOTE_ONLY
            else:
                # Both exist — compare
                field_diffs = _field_diffs(obj_type, local_obj, live_obj)
                status = DiffStatus.MODIFIED if field_diffs else DiffStatus.IN_SYNC

            results.append(
                SchemaDiff(name=name, obj_type=obj_type, status=status, field_diffs=field_diffs)
            )

    return results


def _field_diffs(obj_type: str, local_obj: Any, live_obj: Any) -> list[FieldDiff]:
    """How one object's two definitions differ: a table's fields, else its raw DDL."""
    if (
        obj_type == "table"
        and isinstance(local_obj, TableDefinition)
        and isinstance(live_obj, TableDefinition)
    ):
        return _compare_tables(local_obj, live_obj)
    # Fallback to raw DDL comparison for views, MVs, dicts
    local_ddl = getattr(local_obj, "raw_ddl", "")
    live_ddl = getattr(live_obj, "raw_ddl", "")
    return _compare_raw_ddl(local_ddl, live_ddl)


def _compare_tables(local: TableDefinition, remote: TableDefinition) -> list[FieldDiff]:
    """Field-by-field comparison of two TableDefinitions."""
    diffs: list[FieldDiff] = []

    # Engine
    if local.engine != remote.engine:
        diffs.append(
            FieldDiff(
                field_name="engine",
                local_value=local.engine,
                remote_value=remote.engine,
                message=f"engine differs: {local.engine} vs {remote.engine}",
            )
        )

    # Columns
    diffs.extend(_compare_columns(local.columns, remote.columns))

    # ORDER BY
    if local.order_by != remote.order_by:
        diffs.append(
            FieldDiff(
                field_name="order_by",
                local_value=", ".join(local.order_by),
                remote_value=", ".join(remote.order_by),
                message=f"ORDER BY differs",
            )
        )

    # PARTITION BY
    if local.partition_by != remote.partition_by:
        diffs.append(
            FieldDiff(
                field_name="partition_by",
                local_value=local.partition_by,
                remote_value=remote.partition_by,
                message=f"PARTITION BY differs",
            )
        )

    # TTL
    if local.ttl != remote.ttl:
        diffs.append(
            FieldDiff(
                field_name="ttl",
                local_value=local.ttl,
                remote_value=remote.ttl,
                message=f"TTL differs",
            )
        )

    # Settings
    if local.settings != remote.settings:
        diffs.append(
            FieldDiff(
                field_name="settings",
                local_value=str(local.settings),
                remote_value=str(remote.settings),
                message=f"SETTINGS differ",
            )
        )

    return diffs


def _compare_columns(
    local_cols: list[ColumnDefinition],
    remote_cols: list[ColumnDefinition],
) -> list[FieldDiff]:
    """Compare column lists field-by-field."""
    diffs: list[FieldDiff] = []
    local_map = {c.name: c for c in local_cols}
    remote_map = {c.name: c for c in remote_cols}

    all_names = dict.fromkeys([c.name for c in local_cols] + [c.name for c in remote_cols])

    for name in all_names:
        local_col = local_map.get(name)
        remote_col = remote_map.get(name)

        if local_col and not remote_col:
            diffs.append(
                FieldDiff(
                    field_name=f"column '{name}'",
                    local_value=local_col.type,
                    remote_value=None,
                    message=f"column '{name}' {local_col.type} is in the snapshot but not in the database",
                )
            )
        elif remote_col and not local_col:
            diffs.append(
                FieldDiff(
                    field_name=f"column '{name}'",
                    local_value=None,
                    remote_value=remote_col.type,
                    message=f"column '{name}' {remote_col.type} is in the database but not in the snapshot",
                )
            )
        elif local_col and remote_col:
            diffs.extend(_column_diffs(name, local_col, remote_col))

    return diffs


def _column_diffs(
    name: str, local_col: ColumnDefinition, remote_col: ColumnDefinition
) -> list[FieldDiff]:
    """How one column's two definitions differ, field by field in _COLUMN_FIELDS order."""
    diffs: list[FieldDiff] = []
    for attr, what, with_values in _COLUMN_FIELDS:
        mine, theirs = getattr(local_col, attr), getattr(remote_col, attr)
        if mine != theirs:
            values = f": {mine} vs {theirs}" if with_values else ""
            diffs.append(
                FieldDiff(
                    field_name=f"column '{name}' {attr}",
                    local_value=mine,
                    remote_value=theirs,
                    message=f"column '{name}' {what} differs{values}",
                )
            )
    return diffs


def _compare_raw_ddl(local_ddl: str, remote_ddl: str) -> list[FieldDiff]:
    """Fallback: normalized string comparison for unparseable objects."""
    if _normalize_ddl(local_ddl) != _normalize_ddl(remote_ddl):
        return [
            FieldDiff(
                field_name="raw_ddl",
                local_value=local_ddl[:200] if local_ddl else None,
                remote_value=remote_ddl[:200] if remote_ddl else None,
                message="DDL definition differs (raw comparison)",
            )
        ]
    return []


def _normalize_ddl(raw: str) -> str:
    """Normalize raw DDL for fallback string comparison."""
    import re

    s = raw.strip()
    s = re.sub(r"\s+", " ", s)
    return s
