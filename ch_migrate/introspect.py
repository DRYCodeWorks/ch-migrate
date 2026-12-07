"""ClickHouse schema introspection: structured DDL parsing and live schema capture."""

from __future__ import annotations

import re
import warnings
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal

# Alembic's bookkeeping table: not part of the user's schema, so snapshot, diff
# and deps leave it out.
VERSION_TABLE = "alembic_version"


@dataclass
class Schema:
    tables: dict[str, TableDefinition] = field(default_factory=dict)
    views: dict[str, ViewDefinition] = field(default_factory=dict)
    materialized_views: dict[str, MVDefinition] = field(default_factory=dict)
    dictionaries: dict[str, DictDefinition] = field(default_factory=dict)
    database: str = ""
    ch_version: str | None = None


@dataclass
class TableDefinition:
    name: str
    engine: str
    columns: list[ColumnDefinition] = field(default_factory=list)
    order_by: list[str] = field(default_factory=list)
    partition_by: str | None = None
    ttl: str | None = None
    settings: dict[str, str] = field(default_factory=dict)
    raw_ddl: str = ""


@dataclass
class ColumnDefinition:
    name: str
    type: str
    default_kind: str | None = None  # DEFAULT, MATERIALIZED, ALIAS
    default_expr: str | None = None
    codec: str | None = None
    comment: str | None = None


@dataclass
class ViewDefinition:
    name: str
    select_query: str
    raw_ddl: str = ""


@dataclass
class MVDefinition:
    name: str
    target_table: str | None = None
    source_tables: list[str] = field(default_factory=list)
    select_query: str = ""
    engine: str | None = None
    raw_ddl: str = ""


@dataclass
class DictDefinition:
    name: str
    primary_key: str | None = None
    source_type: str | None = None  # e.g. "clickhouse", "mysql", "http"
    source_table: str | None = None
    source_db: str | None = None
    source_query: str | None = None
    layout: str | None = None
    lifetime: str | None = None
    structure_keys: list[str] = field(default_factory=list)
    structure_attributes: list[str] = field(default_factory=list)
    raw_ddl: str = ""


@dataclass
class DependencyGraph:
    nodes: dict[str, ObjectNode] = field(default_factory=dict)
    edges: list[DependencyEdge] = field(default_factory=list)

    def topological_order(self) -> list[str]:
        """Return names in safe drop/recreate order (leaves first).

        Deprecated: nothing in ch-migrate uses it. It will be removed in 1.0.
        """
        warnings.warn(
            "ch_migrate.introspect.DependencyGraph.topological_order is deprecated and will be "
            "removed in 1.0.",
            FutureWarning,
            stacklevel=2,
        )
        in_degree: dict[str, int] = {name: 0 for name in self.nodes}
        adj: dict[str, list[str]] = {name: [] for name in self.nodes}
        for edge in self.edges:
            if edge.target in in_degree and edge.source in adj:
                adj[edge.source].append(edge.target)
                in_degree[edge.target] += 1

        queue = deque(n for n, d in in_degree.items() if d == 0)
        result: list[str] = []
        while queue:
            node = queue.popleft()
            result.append(node)
            for neighbor in adj.get(node, []):
                in_degree[neighbor] -= 1
                if in_degree[neighbor] == 0:
                    queue.append(neighbor)

        # Append any remaining nodes (cycles) at the end
        for name in self.nodes:
            if name not in result:
                result.append(name)

        return result

    def affected_by_drop(self, name: str) -> list[ObjectNode]:
        """Return direct dependents that would be affected by dropping the given object."""
        seen: set[str] = set()
        affected: list[ObjectNode] = []
        for edge in self.edges:
            if edge.source == name and edge.target in self.nodes and edge.target not in seen:
                seen.add(edge.target)
                affected.append(self.nodes[edge.target])
        return affected


@dataclass
class DependencyEdge:
    source: str
    target: str
    dep_type: DepType


class DepType(str, Enum):
    SCHEMA = "schema"
    DATA_FLOW = "data_flow"


@dataclass
class ObjectNode:
    name: str
    obj_type: Literal["table", "view", "materialized_view", "dictionary"]


# Regex patterns for parsing CREATE statements
_RE_CREATE_TABLE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:`?(\w+)`?\.)?`?(\w+)`?"
    r"\s*(?:ON\s+CLUSTER\s+\S+\s*)?\(",
    re.IGNORECASE,
)

_RE_ENGINE = re.compile(r"ENGINE\s*=\s*(\w+(?:\(.*?\))?)", re.IGNORECASE)

_RE_ORDER_BY = re.compile(r"ORDER\s+BY\s+(.+?)(?=\s*(?:PARTITION|TTL|SETTINGS|$))", re.IGNORECASE)

_RE_PARTITION_BY = re.compile(
    r"PARTITION\s+BY\s+(.+?)(?=\s*(?:ORDER|TTL|SETTINGS|$))", re.IGNORECASE
)

_RE_TTL = re.compile(r"TTL\s+(.+?)(?=\s*(?:SETTINGS|$))", re.IGNORECASE)

_RE_SETTINGS = re.compile(r"SETTINGS\s+(.+)$", re.IGNORECASE | re.MULTILINE)

_RE_CREATE_VIEW = re.compile(
    r"CREATE\s+VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?" r"(?:`?(\w+)`?\.)?`?(\w+)`?" r"\s+AS\s+",
    re.IGNORECASE,
)

_RE_CREATE_MV = re.compile(
    r"CREATE\s+MATERIALIZED\s+VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:`?(\w+)`?\.)?`?(\w+)`?"
    r"\s*(?:ON\s+CLUSTER\s+\S+\s*)?",
    re.IGNORECASE,
)

_RE_MV_TO = re.compile(r"TO\s+(?:`?(\w+)`?\.)?`?(\w+)`?", re.IGNORECASE)

_RE_CREATE_DICT = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?DICTIONARY\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:`?(\w+)`?\.)?`?(\w+)`?"
    r"\s*(?:ON\s+CLUSTER\s+\S+\s*)?\(",
    re.IGNORECASE,
)


def parse_create_statement(
    ddl: str,
) -> TableDefinition | ViewDefinition | MVDefinition | DictDefinition | None:
    """Parse any CREATE statement into the appropriate definition type.

    Returns None if the DDL cannot be parsed.
    """
    ddl_stripped = ddl.strip()

    if re.match(r"CREATE\s+MATERIALIZED\s+VIEW\b", ddl_stripped, re.IGNORECASE):
        return parse_create_mv(ddl_stripped)
    if re.match(r"CREATE\s+(?:OR\s+REPLACE\s+)?DICTIONARY\b", ddl_stripped, re.IGNORECASE):
        return parse_create_dictionary(ddl_stripped)
    if re.match(r"CREATE\s+VIEW\b", ddl_stripped, re.IGNORECASE):
        return parse_create_view(ddl_stripped)
    if re.match(r"CREATE\s+TABLE\b", ddl_stripped, re.IGNORECASE):
        return parse_create_table(ddl_stripped)

    return None


def get_dependencies(client: Any, database: str) -> DependencyGraph:
    """Build a dependency graph from the live database.

    Queries system.tables for materialized views and system.dictionaries for
    dictionary source tables. Edges are typed as schema or data_flow.

    Args:
        client: clickhouse-connect client.
        database: Database name.

    Returns:
        A DependencyGraph with nodes and typed edges.
    """
    graph = DependencyGraph()
    schema = get_live_schema(client, database)

    # Add all objects as nodes
    for name in schema.tables:
        graph.nodes[name] = ObjectNode(name=name, obj_type="table")
    for name in schema.views:
        graph.nodes[name] = ObjectNode(name=name, obj_type="view")
    for name in schema.materialized_views:
        graph.nodes[name] = ObjectNode(name=name, obj_type="materialized_view")
    for name in schema.dictionaries:
        graph.nodes[name] = ObjectNode(name=name, obj_type="dictionary")

    # MV dependencies
    for name, mv in schema.materialized_views.items():
        for src in mv.source_tables:
            # Normalize: strip db prefix if it matches current database
            src_name = src.split(".")[-1]
            if src_name in graph.nodes:
                # Data flow: MV triggers on INSERT to source
                graph.edges.append(
                    DependencyEdge(source=src_name, target=name, dep_type=DepType.DATA_FLOW)
                )
            # Schema dependency: MV SELECT references this table
            graph.edges.append(
                DependencyEdge(source=src_name, target=name, dep_type=DepType.SCHEMA)
            )

        # TO table dependency
        tgt_name = (mv.target_table or "").split(".")[-1]
        if mv.target_table and tgt_name in graph.nodes:
            graph.edges.append(
                DependencyEdge(source=name, target=tgt_name, dep_type=DepType.DATA_FLOW)
            )

    # Dictionary dependencies: its source table, else the tables its source query reads
    for name, d in schema.dictionaries.items():
        if d.source_table:
            sources = [d.source_table]
        else:
            sources = [src.split(".")[-1] for src in _extract_from_tables(d.source_query or "")]
        graph.edges.extend(
            DependencyEdge(source=src, target=name, dep_type=DepType.SCHEMA)
            for src in sources
            if src in graph.nodes
        )

    return graph


def get_live_schema(client: Any, database: str) -> Schema:
    """Capture the full schema from a live ClickHouse database.

    Args:
        client: clickhouse-connect client.
        database: Database name.

    Returns:
        A Schema object with all tables, views, MVs, and dictionaries.
    """
    # Detect CH version
    version_result = client.query("SELECT version()")
    ch_version = version_result.result_rows[0][0] if version_result.result_rows else None

    schema = Schema(database=database, ch_version=ch_version)

    # Tables
    for name in list_objects(client, database, "table"):
        ddl = get_create_statement(client, database, name, "table")
        # Fallback: store raw DDL in a minimal TableDefinition
        schema.tables[name] = parse_create_table(ddl) or TableDefinition(
            name=name, engine="", raw_ddl=ddl
        )

    # Views
    for name in list_objects(client, database, "view"):
        ddl = get_create_statement(client, database, name, "table")
        schema.views[name] = parse_create_view(ddl) or ViewDefinition(
            name=name, select_query="", raw_ddl=ddl
        )

    # Materialized views
    for name in list_objects(client, database, "materialized_view"):
        ddl = get_create_statement(client, database, name, "table")
        schema.materialized_views[name] = parse_create_mv(ddl) or MVDefinition(
            name=name, raw_ddl=ddl
        )

    # Dictionaries
    for name in list_objects(client, database, "dictionary"):
        ddl = get_create_statement(client, database, name, "dictionary")
        schema.dictionaries[name] = parse_create_dictionary(ddl) or DictDefinition(
            name=name, raw_ddl=ddl
        )

    return schema


def parse_create_table(ddl: str) -> TableDefinition | None:
    """Parse a CREATE TABLE statement into a TableDefinition."""
    m = _RE_CREATE_TABLE.search(ddl)
    if not m:
        return None

    name = m.group(2)
    paren_pos = ddl.index("(", m.end() - 1)
    columns_block = _extract_columns_block(ddl, paren_pos)
    columns = _parse_columns(columns_block)

    # Everything after the closing paren of columns
    after_columns = ddl[paren_pos + len(columns_block) + 2 :]

    engine_match = _RE_ENGINE.search(after_columns)
    engine = engine_match.group(1) if engine_match else ""

    order_by: list[str] = []
    ob_match = _RE_ORDER_BY.search(after_columns)
    if ob_match:
        order_by = _parse_order_by(ob_match.group(1))

    partition_by = None
    pb_match = _RE_PARTITION_BY.search(after_columns)
    if pb_match:
        partition_by = pb_match.group(1).strip()

    ttl = None
    ttl_match = _RE_TTL.search(after_columns)
    if ttl_match:
        ttl = ttl_match.group(1).strip()

    settings: dict[str, str] = {}
    settings_match = _RE_SETTINGS.search(after_columns)
    if settings_match:
        settings = _parse_settings(settings_match.group(1))

    return TableDefinition(
        name=name,
        engine=engine,
        columns=columns,
        order_by=order_by,
        partition_by=partition_by,
        ttl=ttl,
        settings=settings,
        raw_ddl=ddl,
    )


def parse_create_view(ddl: str) -> ViewDefinition | None:
    """Parse a CREATE VIEW statement into a ViewDefinition."""
    m = _RE_CREATE_VIEW.search(ddl)
    if not m:
        return None

    name = m.group(2)
    select_query = ddl[m.end() :].strip()

    return ViewDefinition(name=name, select_query=select_query, raw_ddl=ddl)


def parse_create_mv(ddl: str) -> MVDefinition | None:
    """Parse a CREATE MATERIALIZED VIEW statement into an MVDefinition."""
    m = _RE_CREATE_MV.search(ddl)
    if not m:
        return None

    name = m.group(2)
    rest = ddl[m.end() :]

    # Check for TO clause (target table)
    target_table = None
    to_match = _RE_MV_TO.search(rest)
    if to_match:
        target_db = to_match.group(1)
        target_tbl = to_match.group(2)
        target_table = f"{target_db}.{target_tbl}" if target_db else target_tbl

    # Find the AS SELECT part
    as_match = re.search(r"\bAS\s+(?=SELECT\b)", rest, re.IGNORECASE)
    select_query = ""
    if as_match:
        select_query = rest[as_match.end() :].strip()

    # Extract engine if present (between TO and AS, or before AS)
    engine = _group(r"ENGINE\s*=\s*(\w+(?:\([^)]*\))?)", rest)

    source_tables = _extract_from_tables(select_query) if select_query else []

    return MVDefinition(
        name=name,
        target_table=target_table,
        source_tables=source_tables,
        select_query=select_query,
        engine=engine,
        raw_ddl=ddl,
    )


def parse_create_dictionary(ddl: str) -> DictDefinition | None:
    """Parse a CREATE DICTIONARY statement into a DictDefinition."""
    m = _RE_CREATE_DICT.search(ddl)
    if not m:
        return None

    # TABLE, DB and QUERY are read from SOURCE(CLICKHOUSE(TABLE '...' DB '...')) onward.
    source_match = re.search(r"SOURCE\s*\(\s*(\w+)\s*\(", ddl, re.IGNORECASE)
    source = ddl[source_match.start() :] if source_match else ""
    lifetime = _group(r"LIFETIME\s*\((.+?)\)", ddl)

    return DictDefinition(
        name=m.group(2),
        primary_key=_group(r"PRIMARY\s+KEY\s+(\w+)", ddl),
        source_type=source_match.group(1).lower() if source_match else None,
        source_table=_group(r"TABLE\s+'([^']+)'", source),
        source_db=_group(r"DB\s+'([^']+)'", source),
        source_query=_group(r"QUERY\s+'((?:[^'\\]|\\.)*)'", source),
        layout=_group(r"LAYOUT\s*\(\s*(\w+)", ddl),
        lifetime=None if lifetime is None else lifetime.strip(),
        raw_ddl=ddl,
    )


def list_objects(client: Any, database: str, obj_type: str = "table") -> list[str]:
    """List objects of a given type in a database.

    Args:
        client: clickhouse-connect client.
        database: Database name.
        obj_type: One of 'table', 'view', 'materialized_view', 'dictionary'.

    Returns:
        List of object names.
    """
    if obj_type == "dictionary":
        result = client.query(
            "SELECT name FROM system.dictionaries WHERE database = {db:String}",
            parameters={"db": database},
        )
        return [row[0] for row in result.result_rows]

    engine_filter = {
        "table": f"engine NOT IN ('View', 'MaterializedView') AND name != '{VERSION_TABLE}'",
        "view": "engine = 'View'",
        "materialized_view": "engine = 'MaterializedView'",
    }.get(obj_type, "1=1")

    result = client.query(
        f"SELECT name FROM system.tables " f"WHERE database = {{db:String}} AND {engine_filter}",
        parameters={"db": database},
    )
    return [row[0] for row in result.result_rows]


def get_create_statement(client: Any, database: str, name: str, obj_type: str = "table") -> str:
    """Get the CREATE statement for an object.

    Args:
        client: clickhouse-connect client.
        database: Database name.
        name: Object name.
        obj_type: One of 'table', 'view', 'materialized_view', 'dictionary'.

    Returns:
        The CREATE statement as a string.
    """
    if obj_type == "dictionary":
        show_type = "DICTIONARY"
    else:
        show_type = "TABLE"

    result = client.query(f"SHOW CREATE {show_type} `{database}`.`{name}`")
    if result.result_rows:
        return result.result_rows[0][0]
    return ""


def _parse_columns(columns_block: str) -> list[ColumnDefinition]:
    """Parse column definitions from the block between CREATE TABLE (...).

    Handles nested parentheses in types like Nullable(String), Tuple(a UInt8, b String).
    """
    # Split at the commas outside parentheses; the last column has no trailing comma.
    lines: list[str] = []
    depth = 0
    current: list[str] = []
    for char in columns_block:
        if char == "," and depth == 0:
            lines.append("".join(current).strip())
            current = []
            continue
        depth += {"(": 1, ")": -1}.get(char, 0)
        current.append(char)
    lines.append("".join(current).strip())

    columns = (_parse_single_column(line) for line in lines if line)
    return [col for col in columns if col]


def _parse_single_column(line: str) -> ColumnDefinition | None:
    """Parse a single column definition line."""
    line = line.strip()
    if not line:
        return None

    # Skip constraints (INDEX, PROJECTION, CONSTRAINT)
    if re.match(r"(?:INDEX|PROJECTION|CONSTRAINT)\s+", line, re.IGNORECASE):
        return None

    # Match: `name` Type [DEFAULT|MATERIALIZED|ALIAS expr] [CODEC(...)] [COMMENT '...']
    m = re.match(r"`?(\w+)`?\s+(.+)", line)
    if not m:
        return None

    name = m.group(1)
    rest = m.group(2)

    # Extract COMMENT
    comment = None
    comment_match = re.search(r"COMMENT\s+'((?:[^'\\]|\\.)*)'", rest, re.IGNORECASE)
    if comment_match:
        comment = comment_match.group(1)
        rest = rest[: comment_match.start()].rstrip()

    # Extract CODEC
    codec = None
    codec_match = re.search(r"CODEC\s*\((.+?)\)\s*$", rest, re.IGNORECASE)
    if codec_match:
        codec = codec_match.group(1)
        rest = rest[: codec_match.start()].rstrip()

    # Extract DEFAULT/MATERIALIZED/ALIAS
    default_kind = None
    default_expr = None
    default_match = re.search(r"\b(DEFAULT|MATERIALIZED|ALIAS)\s+(.+)$", rest, re.IGNORECASE)
    if default_match:
        default_kind = default_match.group(1).upper()
        default_expr = default_match.group(2).strip()
        rest = rest[: default_match.start()].rstrip()

    col_type = rest.strip()

    return ColumnDefinition(
        name=name,
        type=col_type,
        default_kind=default_kind,
        default_expr=default_expr,
        codec=codec,
        comment=comment,
    )


def _extract_columns_block(ddl: str, start_paren_pos: int) -> str:
    """Extract the columns block from CREATE TABLE, handling nested parens."""
    depth = 0
    i = start_paren_pos
    while i < len(ddl):
        if ddl[i] == "(":
            depth += 1
        elif ddl[i] == ")":
            depth -= 1
            if depth == 0:
                return ddl[start_paren_pos + 1 : i]
        i += 1
    return ddl[start_paren_pos + 1 :]


def _parse_order_by(expr: str) -> list[str]:
    """Parse ORDER BY expression into a list of key expressions."""
    expr = expr.strip()
    # Handle tuple syntax: (col1, col2, col3)
    if expr.startswith("("):
        expr = expr.strip("()")
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for char in expr:
        if char == "(":
            depth += 1
            current.append(char)
        elif char == ")":
            depth -= 1
            current.append(char)
        elif char == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    remaining = "".join(current).strip()
    if remaining:
        parts.append(remaining)
    return parts


def _parse_settings(settings_str: str) -> dict[str, str]:
    """Parse SETTINGS key=value pairs."""
    result: dict[str, str] = {}
    for pair in settings_str.split(","):
        pair = pair.strip()
        if "=" in pair:
            k, v = pair.split("=", 1)
            result[k.strip()] = v.strip()
    return result


def _extract_from_tables(select_query: str) -> list[str]:
    """Extract table references from a SELECT query (FROM and JOIN clauses)."""
    tables: list[str] = []
    # Match FROM db.table or FROM table (not subqueries or function calls)
    for m in re.finditer(
        r"(?:FROM|JOIN)\s+(?:`?(\w+)`?\.)?`?(\w+)`?(?!\s*\()", select_query, re.IGNORECASE
    ):
        db_part = m.group(1)
        table_name = m.group(2)
        # Skip system tables and subquery keywords
        if table_name.upper() in ("SELECT", "LATERAL", "EACH"):
            continue
        full_name = f"{db_part}.{table_name}" if db_part else table_name
        if full_name not in tables:
            tables.append(full_name)
    return tables


def _group(pattern: str, text: str) -> str | None:
    """The first group of `pattern`'s first match in `text`, ignoring case; None without one."""
    match = re.search(pattern, text, re.IGNORECASE)
    return match.group(1) if match else None
