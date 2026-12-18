import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from typing import Final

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
_SAVEPOINT: Final = "provider_record_binding"


def ensure_binding_schema(conn: sqlite3.Connection) -> None:
    with binding_savepoint(conn):
        for statement in _SCHEMA:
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
