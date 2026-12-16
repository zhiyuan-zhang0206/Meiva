from __future__ import annotations

from pathlib import Path
from sqlite3 import Connection
from typing import Final

from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.untyped import object_of, object_sequence

AGENT_HOST_SCHEMA_VERSION: Final[int] = 1

# domain-owner-ok: sqlite migration from legacy owner schema
_HOST_SCHEDULE_TABLE_RENAMES: Final[tuple[tuple[str, str], ...]] = (
    ("owner_schedule_definitions", "host_schedule_definitions"),
    ("owner_schedule_read_scope", "host_schedule_read_scope"),
    ("owner_schedule_read_entries", "host_schedule_read_entries"),
    ("owner_schedule_read_runtime", "host_schedule_read_runtime"),
)

# domain-owner-ok: sqlite migration from legacy owner schema
_AGENT_TABLE_RENAMES: Final[tuple[tuple[str, str], ...]] = (
    ("owner_inbox", "host_inbox"),
    ("owner_inbox_received", "host_inbox_received"),
    ("owner_inbox_receipts", "host_inbox_receipts"),
    ("owner_prior_chat_messages", "host_prior_chat_messages"),
    ("owner_provider_writer", "host_provider_writer"),
    ("owner_resume_provider", "host_resume_provider"),
    ("owner_agent_steps", "host_agent_steps"),
    ("owner_chat_attachments", "host_chat_attachments"),
    ("owner_authority", "host_authority"),
    *_HOST_SCHEDULE_TABLE_RENAMES,
    ("owner_agy_background", "host_agy_background"),
    ("owner_agy_background_uncertain", "host_agy_background_uncertain"),
    ("owner_native_admissions", "host_native_admissions"),
    ("owner_native_stops", "host_native_stops"),
    ("owner_interrupt_results", "host_interrupt_results"),
    ("owner_turns", "host_turns"),
    ("owner_turn_work_items", "host_turn_work_items"),
    ("owner_turn_timing", "host_turn_timing"),
    ("owner_directory_activity", "host_directory_activity"),
    ("owner_turn_cancel_requests", "host_turn_cancel_requests"),
    ("owner_turn_steering", "host_turn_steering"),
    ("owner_questions", "host_questions"),
    ("owner_question_operations", "host_question_operations"),
    ("owner_llm_usage_ledger", "host_llm_usage_ledger"),
    ("owner_llm_usage_indexed_turns", "host_llm_usage_indexed_turns"),
    ("owner_interrupt_intents", "host_interrupt_intents"),
)

# domain-owner-ok: sqlite migration from legacy owner schema
_SCHEDULE_GENERATION_COLUMN_RENAMES: Final[tuple[tuple[str, str, str], ...]] = (
    ("schedule_occurrences", "owner_generation", "host_generation"),
    ("schedule_wake_intents", "owner_generation", "host_generation"),
)

# domain-owner-ok: sqlite migration from legacy owner schema
_HOST_SCHEDULE_COLUMN_RENAMES: Final[tuple[tuple[str, str, str], ...]] = (
    *_SCHEDULE_GENERATION_COLUMN_RENAMES,
    ("host_schedule_read_scope", "owner_agent_id", "host_agent_id"),
)

# domain-owner-ok: sqlite migration from legacy owner schema
_AGENT_COLUMN_RENAMES: Final[tuple[tuple[str, str, str], ...]] = (
    ("placement_link", "owner_node", "host_node"),
    *_HOST_SCHEDULE_COLUMN_RENAMES,
    ("host_native_admissions", "runtime_owner", "runtime_host"),
)

# domain-owner-ok: sqlite migration from legacy owner schema
_HOST_NUMBER_TABLE_RENAMES: Final[tuple[tuple[str, str], ...]] = (
    ("owner_agent_number_head", "host_agent_number_head"),
    ("owner_agent_numbers", "host_agent_numbers"),
    ("owner_remote_agent_numbers", "host_remote_agent_numbers"),
)

_HOST_DB_TABLE_RENAMES: Final[tuple[tuple[str, str], ...]] = (
    *_HOST_NUMBER_TABLE_RENAMES,
    *_HOST_SCHEDULE_TABLE_RENAMES,
)

# domain-owner-ok: sqlite migration from legacy owner schema
_LEGACY_USAGE_INDEX: Final[str] = "idx_owner_llm_usage_ledger_occurred_at"
_HOST_USAGE_INDEX: Final[str] = "idx_host_llm_usage_ledger_occurred_at"

_EVENTS: Final[tuple[str, ...]] = ("INSERT", "UPDATE", "DELETE")
# domain-owner-ok: sqlite migration from legacy owner schema
_LEGACY_READ_TRIGGER_PREFIXES: Final[tuple[str, ...]] = (
    "owner_schedule_definitions",
    "owner_schedule_read_entries",
    "owner_schedule_read_runtime",
)
# domain-owner-ok: sqlite migration from legacy owner schema
_LEGACY_TRIGGER_NAMES: Final[frozenset[str]] = frozenset(
    f"{table}_revision_{event.lower()}"
    for table in _LEGACY_READ_TRIGGER_PREFIXES
    for event in _EVENTS
)
_OCCURRENCE_TRIGGER_NAMES: Final[frozenset[str]] = frozenset(
    f"schedule_occurrences_revision_{event.lower()}" for event in _EVENTS
)
_SCHEDULE_TRACKED_TABLES: Final[tuple[str, ...]] = (
    "host_schedule_definitions",
    "schedule_occurrences",
    "host_schedule_read_entries",
    "host_schedule_read_runtime",
)
_POST_TO_PRE_TABLE: Final[dict[str, str]] = {new: old for old, new in _AGENT_TABLE_RENAMES}


def _read_schema_objects(conn: Connection) -> tuple[set[str], set[str], dict[str, str]]:
    tables: set[str] = set()
    indexes: set[str] = set()
    triggers: dict[str, str] = {}
    rows = object_sequence(
        conn.execute(
            "SELECT type, name, sql FROM sqlite_schema WHERE type IN ('table', 'index', 'trigger')"
        ).fetchall()
    )
    for row in rows:
        match row:
            case ("table", str() as name, object()):
                tables.add(name)
            case ("index", str() as name, object()):
                indexes.add(name)
            case ("trigger", str() as name, (str() | None) as sql):
                triggers[name] = "" if sql is None else sql
            case _:
                raise RuntimeError("malformed sqlite_schema row during migration")
    return tables, indexes, triggers


def _table_columns(conn: Connection, table: str) -> set[str]:
    rows = object_sequence(
        conn.execute("SELECT name FROM pragma_table_info(?)", (table,)).fetchall()
    )
    cols: set[str] = set()
    for row in rows:
        match row:
            case (str() as name,):
                cols.add(name)
            case _:
                raise RuntimeError(f"malformed pragma_table_info row for {table}")
    return cols


def _has_legacy_schedule_triggers(triggers: dict[str, str]) -> bool:
    if any(name in _LEGACY_TRIGGER_NAMES for name in triggers):
        return True
    # domain-owner-ok: sqlite migration from legacy owner schema
    return any(
        name in _OCCURRENCE_TRIGGER_NAMES and "owner_schedule_read_scope" in sql
        for name, sql in triggers.items()
    )


def _has_migration_marker_fast(conn: Connection) -> bool:
    has_table = object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'agent_schema_migrations'"
        ).fetchone
    )
    if has_table != (1,):
        return False
    row = object_of(
        conn.execute(
            "SELECT 1 FROM agent_schema_migrations WHERE version = ?",
            (AGENT_HOST_SCHEMA_VERSION,),
        ).fetchone
    )
    return row == (1,)


def _record_migration_marker(conn: Connection) -> None:
    _ = conn.execute(
        "CREATE TABLE IF NOT EXISTS agent_schema_migrations (version INTEGER PRIMARY KEY) STRICT"
    )
    _ = conn.execute(
        "INSERT OR IGNORE INTO agent_schema_migrations (version) VALUES (?)",
        (AGENT_HOST_SCHEMA_VERSION,),
    )


def _needs_agent_migration(
    conn: Connection, tables: set[str], indexes: set[str], triggers: dict[str, str]
) -> bool:
    if any(old_table in tables for old_table, _ in _AGENT_TABLE_RENAMES):
        return True
    if _LEGACY_USAGE_INDEX in indexes or _has_legacy_schedule_triggers(triggers):
        return True
    for post_table, old_col, _ in _AGENT_COLUMN_RENAMES:
        for candidate in (post_table, _POST_TO_PRE_TABLE.get(post_table, "")):
            if candidate and candidate in tables and old_col in _table_columns(conn, candidate):
                return True
    return False


def agent_db_needs_host_migration(conn: Connection) -> bool:
    """Return whether ``conn`` has un-migrated legacy ``owner_*`` schema artifacts."""
    if _has_migration_marker_fast(conn):
        return False
    tables, indexes, triggers = _read_schema_objects(conn)
    return _needs_agent_migration(conn, tables, indexes, triggers)


def _rename_tables(
    conn: Connection, tables: set[str], renames: tuple[tuple[str, str], ...]
) -> bool:
    changed = False
    for old_table, new_table in renames:
        if old_table not in tables:
            continue
        if new_table in tables:
            raise RuntimeError(f"cannot rename {old_table}: {new_table} already exists")
        _ = conn.execute(f"ALTER TABLE {old_table} RENAME TO {new_table}")
        tables.remove(old_table)
        tables.add(new_table)
        changed = True
    return changed


def _rename_columns(
    conn: Connection, tables: set[str], renames: tuple[tuple[str, str, str], ...]
) -> bool:
    changed = False
    for table, old_col, new_col in renames:
        if table not in tables:
            continue
        cols = _table_columns(conn, table)
        if old_col not in cols:
            continue
        if new_col in cols:
            raise RuntimeError(f"cannot rename {table}.{old_col}: {new_col} already exists")
        _ = conn.execute(f"ALTER TABLE {table} RENAME COLUMN {old_col} TO {new_col}")
        changed = True
    return changed


def _verify_sqlite_integrity(conn: Connection) -> None:
    fk_violations = object_sequence(conn.execute("PRAGMA foreign_key_check").fetchall())
    if fk_violations:
        raise RuntimeError(
            f"SQLite foreign_key_check failed after host schema migration: {fk_violations!r}"
        )
    integrity = object_sequence(conn.execute("PRAGMA integrity_check").fetchall())
    if integrity != [("ok",)]:
        raise RuntimeError(
            f"SQLite integrity_check failed after host schema migration: {integrity!r}"
        )


def _drop_legacy_schedule_triggers(conn: Connection, triggers: dict[str, str]) -> bool:
    had_legacy_triggers = _has_legacy_schedule_triggers(triggers)
    if not had_legacy_triggers:
        return False
    for trigger_name in (*_LEGACY_TRIGGER_NAMES, *_OCCURRENCE_TRIGGER_NAMES):
        if trigger_name in triggers:
            _ = conn.execute(f"DROP TRIGGER IF EXISTS {trigger_name}")
    return True


def _recreate_schedule_read_triggers(conn: Connection, tables: set[str]) -> None:
    missing = [
        name
        for name in ("host_schedule_read_scope", *_SCHEDULE_TRACKED_TABLES)
        if name not in tables
    ]
    if missing:
        raise RuntimeError(f"cannot recreate schedule read triggers; missing tables: {missing!r}")
    for table in _SCHEDULE_TRACKED_TABLES:
        for event in _EVENTS:
            trigger_name = f"{table}_revision_{event.lower()}"
            _ = conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {trigger_name}
                AFTER {event} ON {table}
                BEGIN
                  UPDATE host_schedule_read_scope SET revision=revision+1 WHERE singleton=1;
                END
            """)  # noqa: S608


def _apply_agent_migration(
    conn: Connection, tables: set[str], indexes: set[str], triggers: dict[str, str]
) -> None:
    had_legacy_triggers = _drop_legacy_schedule_triggers(conn, triggers)
    if _LEGACY_USAGE_INDEX in indexes:
        _ = conn.execute(f"DROP INDEX IF EXISTS {_LEGACY_USAGE_INDEX}")

    _ = _rename_tables(conn, tables, _AGENT_TABLE_RENAMES)
    _ = _rename_columns(conn, tables, _AGENT_COLUMN_RENAMES)

    if "host_llm_usage_ledger" in tables:
        _ = conn.execute(
            f"CREATE INDEX IF NOT EXISTS {_HOST_USAGE_INDEX} ON host_llm_usage_ledger (occurred_at)"
        )
    if had_legacy_triggers:
        _recreate_schedule_read_triggers(conn, tables)

    _verify_sqlite_integrity(conn)
    _record_migration_marker(conn)


def migrate_agent_db(conn: Connection) -> bool:
    """Idempotently migrate an ``agent.db`` connection from ``owner_*`` to ``host_*``.

    Returns ``True`` when migration steps ran and ``False`` when already current.
    """
    if _has_migration_marker_fast(conn):
        return False
    tables, indexes, triggers = _read_schema_objects(conn)
    if not _needs_agent_migration(conn, tables, indexes, triggers):
        return False
    if conn.in_transaction:
        if object_of(conn.execute("PRAGMA foreign_keys").fetchone) != (0,):
            raise RuntimeError(
                "agent.db migration requires PRAGMA foreign_keys = OFF before opening a transaction"
            )
        _ = conn.execute("SAVEPOINT agent_host_migration")
        try:
            _apply_agent_migration(conn, tables, indexes, triggers)
        except Exception:
            _ = conn.execute("ROLLBACK TO agent_host_migration")
            _ = conn.execute("RELEASE agent_host_migration")
            raise
        _ = conn.execute("RELEASE agent_host_migration")
        return True

    _ = conn.execute("PRAGMA foreign_keys = OFF")
    if object_of(conn.execute("PRAGMA foreign_keys").fetchone) != (0,):
        raise RuntimeError("failed to disable PRAGMA foreign_keys for agent.db migration")
    _ = conn.execute("BEGIN IMMEDIATE")
    try:
        _apply_agent_migration(conn, tables, indexes, triggers)
    except Exception:
        _ = conn.execute("ROLLBACK")
        raise
    _ = conn.execute("COMMIT")
    return True


def ensure_agent_db_migrated(database: Path, *, darwin: bool, timeout_s: float) -> bool:
    """Migrate ``database`` in place only if a read-only probe detects legacy schema objects."""
    if not database.is_file():
        return False
    with read_transaction(database, timeout_s=timeout_s) as conn:
        if not agent_db_needs_host_migration(conn):
            return False
    with write_transaction(database, darwin=darwin, timeout_s=timeout_s) as conn:
        return migrate_agent_db(conn)


def migrate_schedule_generation_columns(conn: Connection) -> bool:
    # domain-owner-ok: sqlite migration from legacy owner schema
    """Idempotently rename ``owner_generation`` columns on schedule tables to ``host_generation``."""
    tables, _, _ = _read_schema_objects(conn)
    return _rename_columns(conn, tables, _SCHEDULE_GENERATION_COLUMN_RENAMES)


def migrate_host_number_tables(conn: Connection) -> bool:
    """Idempotently rename ``owner_*`` agent-number tables in ``host.db`` to ``host_*``."""
    tables, _, _ = _read_schema_objects(conn)
    return _rename_tables(conn, tables, _HOST_NUMBER_TABLE_RENAMES)


def _apply_host_db_legacy_migration(conn: Connection) -> bool:
    tables, _, triggers = _read_schema_objects(conn)
    had_legacy_triggers = _drop_legacy_schedule_triggers(conn, triggers)
    changed_tables = _rename_tables(conn, tables, _HOST_DB_TABLE_RENAMES)
    changed_cols = _rename_columns(conn, tables, _HOST_SCHEDULE_COLUMN_RENAMES)
    if had_legacy_triggers:
        _recreate_schedule_read_triggers(conn, tables)
    changed = had_legacy_triggers or changed_tables or changed_cols
    if changed:
        _verify_sqlite_integrity(conn)
    return changed


def migrate_host_db_legacy_owner_schema(conn: Connection) -> bool:
    """Idempotently migrate legacy ``owner_*`` tables, columns, and triggers in ``host.db``."""
    if conn.in_transaction:
        _ = conn.execute("SAVEPOINT host_owner_schema_migration")
        try:
            changed = _apply_host_db_legacy_migration(conn)
        except Exception:
            _ = conn.execute("ROLLBACK TO host_owner_schema_migration")
            _ = conn.execute("RELEASE host_owner_schema_migration")
            raise
        _ = conn.execute("RELEASE host_owner_schema_migration")
        return changed
    _ = conn.execute("BEGIN IMMEDIATE")
    try:
        changed = _apply_host_db_legacy_migration(conn)
    except Exception:
        _ = conn.execute("ROLLBACK")
        raise
    _ = conn.execute("COMMIT")
    return changed
