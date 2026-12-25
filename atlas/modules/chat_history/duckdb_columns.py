"""Bring an existing DuckDB chat-history file up to the declared columns.

DuckDB is the local/dev backend, and Alembic has no DuckDB dialect: a DuckDB
database is built by ``Base.metadata.create_all`` at startup, which creates
missing *tables* but never adds a column to a table that already exists. A
developer's database from before a release that added columns would then fail
every query that names them.

Migrations are additive and new columns are nullable (issue #1328), so the
fix is the same ``ADD COLUMN`` the migration performs: for each declared,
nullable column without a server default that the table lacks, add it. Never
drops, renames or alters anything, and does nothing on any other backend --
PostgreSQL is migrated by Alembic (``schema_migration``), and adding columns
behind its back would make the migration fail.
"""

import logging

from sqlalchemy import MetaData
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)


def add_missing_duckdb_columns(engine: Engine, metadata: MetaData) -> int:
    """Add declared nullable columns a DuckDB table is missing; returns how many."""
    if engine.dialect.name != "duckdb":
        return 0
    added = 0
    with engine.begin() as conn:
        # duckdb-engine's inspector cannot reflect columns (it issues
        # PostgreSQL catalog queries DuckDB does not have): read DuckDB's own
        # catalog instead, for the default schema.
        present_by_table: dict = {}
        for table_name, column_name in conn.exec_driver_sql(
            "SELECT table_name, column_name FROM duckdb_columns() "
            "WHERE schema_name = current_schema()"
        ):
            present_by_table.setdefault(table_name, set()).add(column_name)
        for table in metadata.sorted_tables:
            present = present_by_table.get(table.name)
            if present is None:
                continue
            for column in table.columns:
                if column.name in present:
                    continue
                if not column.nullable or column.server_default is not None or column.primary_key:
                    logger.warning(
                        "DuckDB table %s lacks column %s, which cannot be added "
                        "automatically (not nullable or has a default)",
                        table.name, column.name,
                    )
                    continue
                type_sql = column.type.compile(dialect=engine.dialect)
                preparer = engine.dialect.identifier_preparer
                conn.exec_driver_sql(
                    f"ALTER TABLE {preparer.quote(table.name)} "
                    f"ADD COLUMN {preparer.quote(column.name)} {type_sql}"
                )
                added += 1
    if added:
        logger.info("Added %d missing column(s) to the DuckDB chat-history database", added)
    return added
