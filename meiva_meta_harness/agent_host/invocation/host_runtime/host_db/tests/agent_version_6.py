"""`agent.db` (version 6) and `host.db` (version 6) as the release before the one-row Inbox."""

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import TypeGuard

from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_8 import (
    downgrade_host_to_version_8,
    downgrade_to_version_8,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.version_4 import OUTBOX_DDL
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.version_7 import (
    restore_registry_columns,
)

# The changed tables, copied from that release's DDL.
_AGENT_TABLES = """
CREATE TABLE host_projection_gaps (
    gap_key TEXT PRIMARY KEY CHECK (length(gap_key) = 64),
    harness TEXT NOT NULL,
    session_id TEXT,
    source_ref TEXT NOT NULL CHECK (length(source_ref) > 0),
    detail TEXT NOT NULL CHECK (length(detail) > 0),
    observed_at TEXT NOT NULL
) STRICT;
CREATE TABLE host_inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inbox_operation_id TEXT NOT NULL UNIQUE,
    principal TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    payload_json TEXT,
    delivery TEXT NOT NULL CHECK (delivery IN ('steer', 'queue'))
) STRICT;
CREATE TABLE host_inbox_received (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox (id) ON DELETE CASCADE,
    received_at TEXT NOT NULL
) STRICT;
CREATE TABLE host_inbox_receipts (
    principal TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    digest TEXT NOT NULL,
    inbox_id INTEGER NOT NULL UNIQUE CHECK (inbox_id > 0),
    inbox_operation_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY (principal, operation_key)
) STRICT, WITHOUT ROWID;
CREATE INDEX idx_host_inbox_delivery_id
ON host_inbox (delivery, id);
CREATE TABLE host_client_inbox_ack (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox(id),
    binding_id TEXT CHECK (binding_id IS NULL OR length(binding_id) = 32),
    generation INTEGER CHECK (generation IS NULL OR (binding_id IS NOT NULL AND generation > 0)),
    operation_id TEXT CHECK (operation_id IS NULL OR operation_id <> '')
) STRICT;
CREATE TABLE host_client_admission (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_client_inbox_ack(inbox_id),
    provider TEXT NOT NULL CHECK (provider <> ''),
    native_key TEXT NOT NULL CHECK (length(native_key) BETWEEN 1 AND 256),
    UNIQUE (provider, native_key)
) STRICT;
"""

_OBSERVATIONS = """
CREATE TABLE mcp_inbox_observations (
    client_id TEXT NOT NULL REFERENCES mcp_oauth_clients(client_id) ON DELETE CASCADE,
    agent_uuid TEXT NOT NULL,
    inbox_id INTEGER NOT NULL CHECK (inbox_id > 0),
    webhook_delivered_at TEXT,
    pulled_at TEXT,
    PRIMARY KEY (client_id, agent_uuid, inbox_id)
) STRICT, WITHOUT ROWID;
"""


def _digest(target: str, content: str, payload: str | None) -> str:
    canonical = json.dumps(
        [target, "chat", content, payload], ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _is_object_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _rows(conn: sqlite3.Connection, query: str) -> list[tuple[object, ...]]:
    rows = object_of(conn.execute(query).fetchall)
    assert is_object_list(rows)
    result: list[tuple[object, ...]] = []
    for row in rows:
        assert _is_object_tuple(row)
        result.append(row)
    return result


def queue_unsent(database: Path, target: str, operation_key: str, content: str) -> None:
    """A message the previous release's outbox had not sent yet."""
    with closing(sqlite3.connect(database)) as conn, conn:
        _ = conn.execute(
            "INSERT INTO agent_message_outbox (operation_key, target, kind, content, digest) "
            "VALUES (?, ?, 'chat', ?, ?)",
            (operation_key, target, content, _digest(target, content, None)),
        )


def downgrade_to_version_6(database: Path) -> None:
    """Turn a current agent.db, with its rows, back into a version 6 one."""
    downgrade_to_version_8(database)
    with closing(sqlite3.connect(database)) as conn, conn:
        # Only rows carry a digest, and a database with rows names its Agent.
        named = _rows(conn, "SELECT agent FROM host_authority")
        agent = str(named[0][0]) if named else ""
        inbox = _rows(
            conn,
            "SELECT id, inbox_operation_id, principal, operation_key, content, payload_json, "
            "delivery, received_at FROM host_inbox",
        )
        acks = _rows(
            conn, "SELECT inbox_id, binding_id, generation, operation_id FROM host_client_inbox_ack"
        )
        _ = conn.execute("DROP TABLE host_client_inbox_ack")
        _ = conn.execute("DROP TABLE host_inbox")
        _ = conn.executescript(_AGENT_TABLES)
        for ident, operation, principal, key, content, payload, delivery, received in inbox:
            digest = _digest(agent, str(content), None if payload is None else str(payload))
            _ = conn.execute(
                "INSERT INTO host_inbox VALUES (?,?,?,'chat',?,?,?)",
                (ident, operation, principal, content, payload, delivery),
            )
            _ = conn.execute("INSERT INTO host_inbox_received VALUES (?,?)", (ident, received))
            _ = conn.execute(
                "INSERT INTO host_inbox_receipts VALUES (?,?,?,?,?)",
                (principal, key, digest, ident, operation),
            )
        _ = conn.executemany("INSERT INTO host_client_inbox_ack VALUES (?,?,?,?)", acks)
        _ = conn.executescript(OUTBOX_DDL)
        _ = conn.execute("PRAGMA user_version = 6")


def downgrade_host_to_version_6(database: Path) -> None:
    """Turn a current host.db, with its rows, back into a version 6 one."""
    downgrade_host_to_version_8(database)
    with closing(sqlite3.connect(database)) as conn, conn:
        restore_registry_columns(conn)
        _ = conn.executescript(OUTBOX_DDL)
        _ = conn.executescript(_OBSERVATIONS)
        _ = conn.execute("PRAGMA user_version = 6")
