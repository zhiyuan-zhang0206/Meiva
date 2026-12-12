import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from typing import Final

from base.host.boundary.untyped import object_of

_SCHEMA: Final = (
    """
CREATE TABLE IF NOT EXISTS provider_record_bindings (
    binding_id TEXT PRIMARY KEY,
    agent_id INTEGER NOT NULL,
    epoch INTEGER NOT NULL,
    harness TEXT NOT NULL CHECK (harness IN ('claude_code', 'codex', 'antigravity')),
    session_id TEXT NOT NULL,
    binding_revision INTEGER NOT NULL,
    placement_revision INTEGER NOT NULL,
    record_revision TEXT NOT NULL,
    floor INTEGER NOT NULL,
    sealed_end INTEGER NOT NULL,
    seal_anchor TEXT NOT NULL,
    start_anchor TEXT NOT NULL
)
""",
    """
CREATE TABLE IF NOT EXISTS provider_record_parts (
    binding_id TEXT NOT NULL REFERENCES provider_record_bindings (binding_id),
    part_index INTEGER NOT NULL,
    floor INTEGER NOT NULL,
    sealed_end INTEGER NOT NULL,
    seal_anchor TEXT NOT NULL,
    start_anchor TEXT NOT NULL,
    PRIMARY KEY (binding_id, part_index)
)
""",
    """
CREATE TABLE IF NOT EXISTS provider_record_locators (
    binding_id TEXT NOT NULL,
    part_index INTEGER NOT NULL,
    seq TEXT NOT NULL,
    source_key TEXT NOT NULL,
    start INTEGER NOT NULL,
    "end" INTEGER NOT NULL,
    block INTEGER NOT NULL,
    anchor TEXT NOT NULL,
    PRIMARY KEY (binding_id, seq),
    UNIQUE (binding_id, source_key),
    FOREIGN KEY (binding_id, part_index) REFERENCES provider_record_parts (binding_id, part_index)
)
""",
    """
CREATE INDEX IF NOT EXISTS provider_record_locators_part
ON provider_record_locators (binding_id, part_index, start, seq)
""",
)
_RENAME_LEGACY: Final = (
    "ALTER TABLE provider_record_bindings RENAME TO provider_record_bindings_v1",
    "ALTER TABLE provider_record_locators RENAME TO provider_record_locators_v1",
)
_COPY_LEGACY: Final = (
    """INSERT INTO provider_record_bindings
        (binding_id, agent_id, epoch, harness, session_id, binding_revision, placement_revision,
         record_revision, floor, sealed_end, seal_anchor, start_anchor)
        SELECT binding_id, agent_id, epoch, harness, session_id, binding_revision, placement_revision,
               record_revision, floor, sealed_end, seal_anchor, start_anchor
        FROM provider_record_bindings_v1""",
    """INSERT INTO provider_record_parts
        (binding_id, part_index, floor, sealed_end, seal_anchor, start_anchor)
        SELECT binding_id, 0, floor, sealed_end, seal_anchor, start_anchor
        FROM provider_record_bindings_v1""",
    """INSERT INTO provider_record_locators
        (binding_id, part_index, seq, source_key, start, "end", block, anchor)
        SELECT binding_id, 0, seq, source_key, start, "end", block, anchor
        FROM provider_record_locators_v1""",
    "DROP TABLE provider_record_locators_v1",
    "DROP TABLE provider_record_bindings_v1",
)
_SAVEPOINT: Final = "provider_record_binding"


def has_binding_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        object_of(
            conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
            ).fetchone
        )
        is not None
    )


def ensure_binding_schema(conn: sqlite3.Connection) -> None:
    with binding_savepoint(conn):
        legacy = has_binding_table(conn, "provider_record_bindings") and not has_binding_table(
            conn, "provider_record_parts"
        )
        for statement in (*(_RENAME_LEGACY if legacy else ()), *_SCHEMA):
            _ = conn.execute(statement)
        if legacy:
            for statement in _COPY_LEGACY:
                _ = conn.execute(statement)


@contextmanager
def binding_savepoint(conn: sqlite3.Connection) -> Generator[None]:
    _ = conn.execute(f"SAVEPOINT {_SAVEPOINT}")
    try:
        yield
        _ = conn.execute(f"RELEASE {_SAVEPOINT}")
    except BaseException:
        if conn.in_transaction:
            try:
                _ = conn.execute(f"ROLLBACK TO {_SAVEPOINT}")
                _ = conn.execute(f"RELEASE {_SAVEPOINT}")
            except sqlite3.Error:
                conn.close()
                raise
        raise
