from sqlite3 import Connection
from uuid import UUID

from base.db.sqlite.agent_migration import migrate_agent_db
from base.host.boundary.untyped import object_of

# meiva:link services/agent_runner/agent_host/lifecycle/docs/owner-local.md
_CREATE = """
CREATE TABLE IF NOT EXISTS host_provider_writer (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    writer TEXT NOT NULL CHECK (length(writer) = 36),
    generation INTEGER NOT NULL CHECK (generation >= 0)
) STRICT
"""


class ProviderWriterOccupiedError(RuntimeError): ...


def acquire_provider_writer(conn: Connection, *, writer: UUID, generation: int) -> None:
    if not conn.in_transaction:
        raise ValueError("provider writer reservation requires a transaction")
    _ = migrate_agent_db(conn)
    _ = conn.execute(_CREATE)
    attempt = conn.execute(
        "INSERT INTO host_provider_writer (singleton, writer, generation) "
        "VALUES (1, ?, ?) ON CONFLICT(singleton) DO NOTHING",
        (str(writer), generation),
    )
    if attempt.rowcount != 1:
        raise ProviderWriterOccupiedError("Agent has an unretired provider writer")


def holds_provider_writer(conn: Connection, *, writer: UUID, generation: int) -> bool:
    return provider_writer_pending(conn) and object_of(
        conn.execute("SELECT writer, generation FROM host_provider_writer").fetchone
    ) == (str(writer), generation)


def release_provider_writer(conn: Connection, *, writer: UUID, generation: int) -> None:
    if not conn.in_transaction or not holds_provider_writer(
        conn, writer=writer, generation=generation
    ):
        raise ProviderWriterOccupiedError("Provider writer reservation no longer matches")
    _ = conn.execute("DELETE FROM host_provider_writer WHERE singleton = 1")


def provider_writer_pending(conn: Connection) -> bool:
    table = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_provider_writer'"
    )
    if table.fetchone() is None:
        return False
    return (
        conn.execute("SELECT 1 FROM host_provider_writer WHERE singleton = 1").fetchone()
        is not None
    )
