"""Dependency graph analysis and migration validation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ch_migrate.introspect import (
    DependencyGraph,
    DepType,
    ObjectNode,
    get_dependencies,
)


@dataclass
class MigrationWarning:
    severity: str  # "error" or "warning"
    message: str
    affected_objects: list[str]


# Patterns that detect destructive operations
_RE_DROP_TABLE = re.compile(
    r"DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:`?(\w+)`?\.)?`?(\w+)`?",
    re.IGNORECASE,
)

_RE_DROP_VIEW = re.compile(
    r"DROP\s+(?:MATERIALIZED\s+)?VIEW\s+(?:IF\s+EXISTS\s+)?(?:`?(\w+)`?\.)?`?(\w+)`?",
    re.IGNORECASE,
)

_RE_DROP_DICT = re.compile(
    r"DROP\s+DICTIONARY\s+(?:IF\s+EXISTS\s+)?(?:`?(\w+)`?\.)?`?(\w+)`?",
    re.IGNORECASE,
)

# What a DROP TABLE breaks, by the type of each dependent's edge
_DROP_TABLE_BREAKS = (
    (DepType.SCHEMA, "error", "breaks schema dependencies:"),
    (DepType.DATA_FLOW, "warning", "breaks data flow to:"),
)


def validate_migration(sql: str, graph: DependencyGraph) -> list[MigrationWarning]:
    """Check if migration SQL would break dependencies in the graph.

    Args:
        sql: The migration SQL to validate.
        graph: A live DependencyGraph from introspect.get_dependencies().

    Returns:
        List of warnings about potential dependency breakage.
    """
    warnings: list[MigrationWarning] = []

    # Check DROP TABLE
    for m in _RE_DROP_TABLE.finditer(sql):
        warnings.extend(_drop_table_warnings(m.group(2), graph))

    # Check DROP VIEW / DROP MATERIALIZED VIEW, then DROP DICTIONARY
    for pattern, keyword in ((_RE_DROP_VIEW, "VIEW"), (_RE_DROP_DICT, "DICTIONARY")):
        for m in pattern.finditer(sql):
            name = m.group(2)
            if name in graph.nodes:
                affected = graph.affected_by_drop(name)
                if affected:
                    affected_names = [n.name for n in affected]
                    warnings.append(
                        MigrationWarning(
                            severity="warning",
                            message=f"DROP {keyword} {name} affects: {', '.join(affected_names)}",
                            affected_objects=affected_names,
                        )
                    )

    return warnings


def build_dependency_graph(client: Any, database: str) -> DependencyGraph:
    """Build a dependency graph from the live database.

    Convenience wrapper around introspect.get_dependencies().

    Args:
        client: clickhouse-connect client.
        database: Database name.

    Returns:
        A DependencyGraph with nodes and typed edges.
    """
    return get_dependencies(client, database)


def _drop_table_warnings(table_name: str, graph: DependencyGraph) -> list[MigrationWarning]:
    """Each kind of dependent a DROP TABLE breaks, named once per edge.

    Nothing when no dependent is itself in the graph, as `affected_by_drop` decides.
    """
    edges = [edge for edge in graph.edges if edge.source == table_name]
    if table_name not in graph.nodes or not any(edge.target in graph.nodes for edge in edges):
        return []
    warnings = []
    for dep_type, severity, breaks in _DROP_TABLE_BREAKS:
        targets = [edge.target for edge in edges if edge.dep_type == dep_type]
        if targets:
            message = f"DROP TABLE {table_name} {breaks} {', '.join(targets)}"
            warnings.append(MigrationWarning(severity, message, targets))
    return warnings
