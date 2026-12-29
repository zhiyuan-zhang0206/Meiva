"""The one-row Inbox tables, and the migration that folds older message rows into them."""

from __future__ import annotations

import hashlib
import json
import logging
from sqlite3 import Connection
from typing import Final

from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of, object_sequence

_log = logging.getLogger(__name__)

_KINDS: Final = ", ".join(f"'{kind.value}'" for kind in InboxKind)

_HOST_INBOX_TABLE_DDL: Final[str] = f"""
CREATE TABLE host_inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inbox_operation_id TEXT NOT NULL UNIQUE,
    principal TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    digest TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ({_KINDS})),
    content TEXT NOT NULL,
    payload_json TEXT,
    delivery TEXT NOT NULL CHECK (delivery IN ('steer', 'queue')),
    received_at TEXT,
    UNIQUE (principal, operation_key)
) STRICT;
"""
_HOST_INBOX_INDEX_DDL: Final[str] = """
CREATE INDEX idx_host_inbox_delivery_id
ON host_inbox (delivery, id);
"""
HOST_INBOX_DDL: Final[str] = _HOST_INBOX_TABLE_DDL + _HOST_INBOX_INDEX_DDL

# The receipt table as `migrate_agent_inbox` creates it; version 8 drops `generation`.
_VERSION_7_CLIENT_INBOX_ACK_DDL: Final[str] = """
CREATE TABLE host_client_inbox_ack (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox(id),
    binding_id TEXT CHECK (binding_id IS NULL OR length(binding_id) = 32),
    generation INTEGER CHECK (generation IS NULL OR (binding_id IS NOT NULL AND generation > 0)),
    operation_id TEXT CHECK (operation_id IS NULL OR operation_id <> ''),
    provider TEXT CHECK (provider <> ''),
    native_key TEXT CHECK (length(native_key) BETWEEN 1 AND 256),
    CHECK ((provider IS NULL) = (native_key IS NULL)),
    UNIQUE (provider, native_key)
) STRICT;
"""


def migrate_agent_inbox(conn: Connection) -> None:
    """Fold `agent.db`'s three Inbox tables and two receipt tables, and drop its outbox."""
    _fold_inbox(conn)
    _fold_client_ack(conn)
    drop_outbox(conn)


def drop_outbox(conn: Connection) -> None:
    """Drop the sender's queue: a send is now a direct call, so nothing would send what it held.

    What it still held is named in the log and does not stop the start.
    """
    unsent = conn.execute(
        "SELECT target, operation_key, (SELECT file FROM pragma_database_list WHERE name = 'main') "
        "FROM agent_message_outbox WHERE inbox_id IS NULL ORDER BY queue_id"
    )
    for row in object_sequence(unsent.fetchall()):
        match row:
            case (str() as target, str() as operation_key, str() as database):
                _log.warning(
                    "Dropping an unsent message to agent %s (operation_key %s) held in %s",
                    target,
                    operation_key,
                    database,
                )
            case _:
                raise ValueError("Malformed outbox row")
    _ = conn.execute("DROP TABLE agent_message_outbox")


def _fold_inbox(conn: Connection) -> None:
    orphans = object_of(
        conn.execute(
            "SELECT (SELECT count(*) FROM host_inbox WHERE id NOT IN "
            "(SELECT inbox_id FROM host_inbox_receipts)) + (SELECT count(*) "
            "FROM host_inbox_receipts WHERE inbox_id NOT IN (SELECT id FROM host_inbox))"
        ).fetchone
    )
    if orphans != (0,):
        raise ValueError("Inbox rows and receipts do not pair; repair agent.db by hand")
    rows = object_sequence(
        conn.execute(
            "SELECT i.id, i.inbox_operation_id, i.principal, r.principal, r.operation_key, "
            "i.kind, i.content, i.payload_json, i.delivery, t.received_at "
            "FROM host_inbox AS i JOIN host_inbox_receipts AS r ON r.inbox_id = i.id "
            "LEFT JOIN host_inbox_received AS t ON t.inbox_id = i.id"
        ).fetchall()
    )
    agent = _agent(conn) if rows else ""
    migrated: list[tuple[object, ...]] = []
    for row in rows:
        match row:
            case (
                int() as inbox_id,
                str() as operation_id,
                str() as principal,
                str() as receipt_principal,
                str() as key,
                str() as old_kind,
                str() as content,
                (str() | None) as payload,
                str() as delivery,
                (str() | None) as received_at,
            ) if principal == receipt_principal:
                kind = _inbox_kind(old_kind, principal, key, payload)
                if kind is InboxKind.QUESTION_ANSWER:
                    payload = None
                digest = _digest(agent, content, payload)
                migrated.append(
                    (
                        *(inbox_id, operation_id, principal, key, digest, kind.value),
                        *(content, payload, delivery, received_at),
                    )
                )
            case _:
                raise ValueError("Inbox row does not match its receipt; repair agent.db by hand")
    sequence = object_of(
        conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'host_inbox'").fetchone
    )
    for table in ("host_inbox_received", "host_inbox_receipts", "host_inbox"):
        _ = conn.execute(f"DROP TABLE {table}")
    _ = conn.execute(_HOST_INBOX_TABLE_DDL)
    _ = conn.executemany(
        "INSERT INTO host_inbox (id, inbox_operation_id, principal, operation_key, digest, "
        "kind, content, payload_json, delivery, received_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        migrated,
    )
    _ = conn.execute(_HOST_INBOX_INDEX_DDL)
    # AUTOINCREMENT must not reuse an id that a timeline or cursor has already seen.
    match sequence:
        case (int() as last,):
            _ = conn.execute("DELETE FROM sqlite_sequence WHERE name = 'host_inbox'")
            _ = conn.execute(
                "INSERT INTO sqlite_sequence (name, seq) VALUES ('host_inbox', ?)", (last,)
            )
        case _:
            pass


def _fold_client_ack(conn: Connection) -> None:
    rows = conn.execute(
        "SELECT a.inbox_id, a.binding_id, a.generation, a.operation_id, r.provider, "
        "r.native_key FROM host_client_inbox_ack AS a "
        "LEFT JOIN host_client_admission AS r USING (inbox_id)"
    ).fetchall()
    _ = conn.execute("DROP TABLE host_client_admission")
    _ = conn.execute("DROP TABLE host_client_inbox_ack")
    _ = conn.execute(_VERSION_7_CLIENT_INBOX_ACK_DDL)
    _ = conn.executemany("INSERT INTO host_client_inbox_ack VALUES (?,?,?,?,?,?)", rows)


def _agent(conn: Connection) -> str:
    match object_of(conn.execute("SELECT agent FROM host_authority WHERE singleton = 1").fetchone):
        case (str() as agent,):
            return agent
        case _:
            raise ValueError("agent.db holds messages but names no Agent")


def _digest(target: str, content: str, payload: object) -> str:
    """`request_digest` as of this schema version."""
    canonical = json.dumps([target, content, payload], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _inbox_kind(old: str, principal: str, key: str, payload: str | None) -> InboxKind:
    """Name the kind of a stored row from the facts older versions classified it by."""
    if old not in ("chat", "message"):
        # A current kind can arrive from an updated peer before this host is updated.
        return InboxKind(old) if old in set(InboxKind) else InboxKind.RETIRED
    if principal == "user" or principal.startswith("user:"):
        body: object = {} if payload is None else object_of(json.loads, payload)
        if is_object_dict(body) and "source" in body:
            return InboxKind.QUESTION_ANSWER
        return InboxKind.USER
    if principal.startswith("machine-schedule:"):
        return InboxKind.SCHEDULE
    if principal.startswith("agent:"):
        return InboxKind.SCHEDULE if key.startswith("schedule:") else InboxKind.PEER
    if principal.startswith("external:"):
        return InboxKind.PEER
    if key.startswith("reply-visibility:"):
        return InboxKind.REPLY_VISIBILITY
    if key.startswith("shell-bg-complete:"):
        return InboxKind.BACKGROUND_TASK
    return InboxKind.SYSTEM_NOTICE
