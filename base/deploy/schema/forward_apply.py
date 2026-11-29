# meiva:link base/deploy/schema/docs/migrations.md

import hashlib
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import tuple_row

from base.deploy.schema.forward_markers import ConcurrentIndex, ForwardMigration
from base.deploy.schema.migration_errors import MigrationFailed, MigrationHistoryGap


def require_dependencies(marker: ForwardMigration, applied: set[str]) -> None:
    if missing := marker.dependencies - applied:
        raise MigrationHistoryGap(f"Forward migration {marker.name} requires {sorted(missing)}")


def verify_forward_contract(conn: psycopg.Connection, marker: ForwardMigration) -> None:
    with conn.cursor(row_factory=tuple_row) as cur:
        row = cur.execute(marker.verify).fetchone()
        contract_valid = row is not None and len(row) == 1 and row[0] is True
        if not contract_valid or (marker.index and not _index_valid(cur, marker.index)):
            raise MigrationFailed(f"Schema contract failed for forward marker {marker.name}")


def _index_valid(
    cur: psycopg.Cursor[tuple[object, ...]], index: ConcurrentIndex, *, repair: bool = False
) -> bool:
    name = sql.Identifier(index.schema, index.name)
    row = cur.execute(
        "SELECT pg_get_indexdef(c.oid), i.indisvalid "
        "FROM pg_class c LEFT JOIN pg_index i ON c.oid = i.indexrelid "
        "WHERE c.oid = to_regclass(%s)",
        (name.as_string(cur),),
    ).fetchone()
    if row is None:
        return False
    definition, valid = row
    if definition != index.definition:
        raise MigrationFailed(f"Conflicting definition for index {index.schema}.{index.name}")
    if valid is False and repair:
        _ = cur.execute(sql.SQL("DROP INDEX CONCURRENTLY {}").format(name))
    return valid is True


def _apply_index(conn: psycopg.Connection, index: ConcurrentIndex, statement: bytes) -> None:
    with conn.cursor(row_factory=tuple_row) as cur:
        old_timeout = cur.execute("SHOW lock_timeout").fetchone()
        if old_timeout is None:
            raise MigrationFailed("Cannot read the current index lock timeout")
        _ = cur.execute(
            "SELECT set_config('lock_timeout', %s, false)", (f"{index.lock_timeout_ms}ms",)
        )
        try:
            if not _index_valid(cur, index, repair=True):
                _ = cur.execute(statement, prepare=False)
        finally:
            _ = cur.execute("SELECT set_config('lock_timeout', %s, false)", (old_timeout[0],))


def apply_forward_sql(conn: psycopg.Connection, marker: ForwardMigration, path: Path) -> None:
    body = path.read_bytes()
    if hashlib.sha256(body).hexdigest() != marker.sql_sha256:
        raise MigrationFailed(f"SQL digest differs from the manifest for {marker.name}")
    try:
        if marker.index is not None:
            _apply_index(conn, marker.index, body)
        with conn.transaction(), conn.cursor() as cur:
            if marker.index is None:
                _ = cur.execute(body, prepare=False)
            verify_forward_contract(conn, marker)
            _ = cur.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (marker.name,))
    except psycopg.Error as exc:
        raise MigrationFailed(f"Apply forward migration {marker.name} failed: {exc}") from exc
