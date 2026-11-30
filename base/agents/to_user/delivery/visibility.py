from typing import LiteralString

from psycopg import Connection, sql

from base.deploy.schema.forward_markers import RUNTIME_PUBLICATION_REFERENCE


def reference_schema(conn: Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name=%s", (RUNTIME_PUBLICATION_REFERENCE,)
        ).fetchone()
        is not None
    )


def present_sql(table: LiteralString = "agent_publications", *, expanded: bool) -> sql.Composed:
    alias = sql.Identifier(table)
    if expanded:
        return sql.SQL("({0}.content IS NOT NULL OR {0}.runtime_source_key IS NOT NULL)").format(
            alias
        )
    return sql.SQL("{}.content IS NOT NULL").format(alias)
