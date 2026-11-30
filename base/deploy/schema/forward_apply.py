# meiva:link base/deploy/schema/docs/migrations.md

import hashlib
import re
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import tuple_row

from base.deploy.schema.forward_markers import ConcurrentIndex, ForwardMigration
from base.deploy.schema.migration_errors import MigrationFailed, MigrationHistoryGap

_TRANSACTION_LOCK_TIMEOUT_MS = 1000
_INLINE_LOCK_TIMEOUT = re.compile(
    r"^[ \t]*SET LOCAL lock_timeout\s*=\s*'([0-9]+)(ms|s)';[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
_LOCK_TIMEOUT_OVERRIDE = re.compile(r"\block_timeout\b|\bRESET\s+ALL\b|\bset_config\s*\(", re.I)


def _forward_batch(body: bytes, name: str) -> str:
    statement = body.decode("utf-8")
    for match in _INLINE_LOCK_TIMEOUT.finditer(statement):
        milliseconds = int(match[1]) * (1 if match[2].lower() == "ms" else 1000)
        if not 0 < milliseconds <= _TRANSACTION_LOCK_TIMEOUT_MS:
            raise MigrationFailed(f"Invalid inline lock timeout for forward migration {name}")
    if _LOCK_TIMEOUT_OVERRIDE.search(_INLINE_LOCK_TIMEOUT.sub("", statement)):
        raise MigrationFailed(f"Unrecognized lock timeout override for forward migration {name}")
    return statement


def require_dependencies(marker: ForwardMigration, applied: set[str]) -> None:
    if missing := marker.dependencies - applied:
        raise MigrationHistoryGap(f"Forward migration {marker.name} requires {sorted(missing)}")


def verify_forward_contract(conn: psycopg.Connection, marker: ForwardMigration) -> None:
    with conn.transaction(), conn.cursor("meiva_forward_verify", row_factory=tuple_row) as probe:
        _ = probe.execute(marker.verify)
        rows = probe.fetchmany(2)
        contract_valid = len(rows) == 1 and len(rows[0]) == 1 and rows[0][0] is True
        with conn.cursor(row_factory=tuple_row) as cur:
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


def _require_declared_index(
    cur: psycopg.Cursor[tuple[object, ...]], index: ConcurrentIndex, statement: bytes
) -> None:
    names = cur.execute(
        "SELECT quote_ident(%s), quote_ident(%s)", (index.name, index.schema)
    ).fetchone()
    if names is None:
        raise MigrationFailed("Cannot quote the declared concurrent index identifiers")
    name, schema = names
    kind = (
        "CREATE UNIQUE INDEX"
        if index.definition.startswith("CREATE UNIQUE INDEX ")
        else "CREATE INDEX"
    )
    target = index.definition.removeprefix(f"{kind} {name} ON ")
    expected = f"{kind} CONCURRENTLY {name} ON {target}"
    if (
        not target.removeprefix("ONLY ").startswith(f"{schema}.")
        or statement.strip().removesuffix(b";") != expected.encode()
    ):
        raise MigrationFailed("Forward index SQL must be one declared CREATE INDEX CONCURRENTLY")


def _apply_index(conn: psycopg.Connection, index: ConcurrentIndex, statement: bytes) -> None:
    with conn.cursor(row_factory=tuple_row) as cur:
        _require_declared_index(cur, index, statement)
        old_timeout = cur.execute("SHOW lock_timeout").fetchone()
        if old_timeout is None:
            raise MigrationFailed("Cannot read the current index lock timeout")
        _ = cur.execute(
            "SELECT set_config('lock_timeout', %s, false)", (f"{index.lock_timeout_ms}ms",)
        )
        try:
            if not _index_valid(cur, index, repair=True):
                _ = cur.execute(statement, prepare=False, binary=True)
        finally:
            _ = cur.execute("SELECT set_config('lock_timeout', %s, false)", (old_timeout[0],))


def apply_forward_sql(conn: psycopg.Connection, marker: ForwardMigration, path: Path) -> None:
    body = path.read_bytes()
    if hashlib.sha256(body).hexdigest() != marker.sql_sha256:
        raise MigrationFailed(f"SQL digest differs from the manifest for {marker.name}")
    try:
        batch = _forward_batch(body, marker.name) if marker.index is None else None
        if marker.index is not None:
            _apply_index(conn, marker.index, body)
        with conn.transaction(), conn.cursor() as cur:
            _ = cur.execute(
                sql.SQL("SET LOCAL lock_timeout = {}").format(
                    sql.Literal(f"{_TRANSACTION_LOCK_TIMEOUT_MS}ms")
                )
            )
            if batch is not None:
                block = sql.SQL("BEGIN EXECUTE {}; END").format(sql.Literal(batch))
                _ = cur.execute(
                    sql.SQL("DO {} LANGUAGE plpgsql").format(sql.Literal(block.as_string(cur)))
                )
            verify_forward_contract(conn, marker)
            _ = cur.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (marker.name,))
    except (psycopg.Error, UnicodeDecodeError) as exc:
        raise MigrationFailed(f"Apply forward migration {marker.name} failed: {exc}") from exc
