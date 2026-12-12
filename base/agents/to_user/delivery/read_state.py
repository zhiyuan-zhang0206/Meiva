# meiva:link docs/history/2026-12-12/manual-unread-read-state.md

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from pydantic import TypeAdapter

from base.agents.to_user.delivery.sqlite_store import (
    StoredPublication,
    has_present_publication_after,
    read_present_publications,
)
from base.api_contracts.user_delivery import (
    AdvancePublicationSeen,
    ClearPublicationUnread,
    MarkPublicationUnread,
    PublicationReadCommand,
)
from base.host.boundary.untyped import object_of


@dataclass(frozen=True, slots=True)
class PublicationReadState:
    seen_id: int
    manual_unread_revision: int | None


@dataclass(frozen=True, slots=True)
class PublicationAttention:
    has_unread_user_messages: bool
    manual_unread_revision: str | None


@dataclass(frozen=True, slots=True)
class PublicationFeedPage:
    seen_id: int
    items: tuple[StoredPublication, ...]


@dataclass(frozen=True, slots=True)
class AdvanceSeen:
    up_to_id: int


@dataclass(frozen=True, slots=True)
class MarkManualUnread:
    pass


@dataclass(frozen=True, slots=True)
class ClearManualUnread:
    observed_revision: int


type ReadStateCommand = AdvanceSeen | MarkManualUnread | ClearManualUnread
type LatestDeliveryId = Callable[[sqlite3.Connection], int]

_READ_COMMAND: TypeAdapter[PublicationReadCommand] = TypeAdapter(PublicationReadCommand)


def decode_read_state_command(verified_body: bytes) -> ReadStateCommand:
    match _READ_COMMAND.validate_json(verified_body):
        case AdvancePublicationSeen(up_to_id=cursor):
            return AdvanceSeen(cursor)
        case MarkPublicationUnread():
            return MarkManualUnread()
        case ClearPublicationUnread(observed_revision=revision):
            return ClearManualUnread(int(revision))


class ReadStateOperationConflictError(ValueError):
    pass


def initialize_read_state(conn: sqlite3.Connection) -> None:
    _ = conn.execute(
        """
        CREATE TABLE IF NOT EXISTS publication_read_state (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            seen_id INTEGER NOT NULL CHECK (seen_id >= 0),
            manual_generation INTEGER NOT NULL DEFAULT 0 CHECK (manual_generation >= 0),
            manual_unread INTEGER NOT NULL DEFAULT 0 CHECK (
                manual_unread = 0 OR (manual_unread = 1 AND manual_generation > 0)
            )
        ) STRICT
        """
    )
    _ = conn.execute(
        """
        CREATE TABLE IF NOT EXISTS publication_read_receipts (
            principal TEXT NOT NULL,
            operation_key TEXT NOT NULL,
            command TEXT NOT NULL,
            seen_id INTEGER NOT NULL,
            manual_unread_revision INTEGER,
            PRIMARY KEY (principal, operation_key)
        ) STRICT
        """
    )


def import_seen_position(
    conn: sqlite3.Connection, *, seen_id: int, latest_delivery_id: LatestDeliveryId
) -> None:
    if not conn.in_transaction:
        raise RuntimeError("read state import requires the staging transaction")
    if not 0 <= seen_id <= latest_delivery_id(conn):
        raise ValueError("imported seen position must be within the agent's newest delivery")

    initialize_read_state(conn)
    if conn.execute("SELECT 1 FROM publication_read_receipts LIMIT 1").fetchone() is not None:
        raise ReadStateOperationConflictError("read state already has owner operation receipts")
    cursor = conn.execute("SELECT seen_id, manual_generation FROM publication_read_state")
    match object_of(cursor.fetchone):
        case None:
            _ = conn.execute(
                "INSERT INTO publication_read_state (singleton, seen_id) VALUES (1, ?)",
                (seen_id,),
            )
        case (int() as stored, 0) if stored == seen_id:
            return
        case _:
            raise ReadStateOperationConflictError(
                "imported seen position conflicts with read state"
            )


def read_state(conn: sqlite3.Connection) -> PublicationReadState:
    row = conn.execute(
        "SELECT seen_id, CASE WHEN manual_unread = 1 THEN manual_generation END "
        "FROM publication_read_state WHERE singleton = 1"
    )
    match object_of(row.fetchone):
        case None:
            return PublicationReadState(0, None)
        case (int() as seen_id, (int() | None) as revision):
            return PublicationReadState(seen_id, revision)
        case _:
            raise TypeError("invalid publication read state row")


def read_publication_attention(conn: sqlite3.Connection) -> PublicationAttention:
    if not conn.in_transaction:
        raise RuntimeError("publication attention requires the owner read transaction")
    state = read_state(conn)
    revision = state.manual_unread_revision
    return PublicationAttention(
        has_unread_user_messages=has_present_publication_after(conn, state.seen_id),
        manual_unread_revision=None if revision is None else str(revision),
    )


def read_publication_feed_page(
    conn: sqlite3.Connection,
    *,
    pending: bool,
    after_id: int,
    limit: int,
    newest: bool,
) -> PublicationFeedPage:
    if not conn.in_transaction:
        raise RuntimeError("publication feed requires the owner read transaction")
    cursor = read_state(conn).seen_id
    floor = max(after_id, cursor) if pending else after_id
    rows = read_present_publications(conn, after_id=floor, limit=limit, newest=newest)
    return PublicationFeedPage(cursor, tuple(rows))


def apply_read_state(
    conn: sqlite3.Connection,
    command: ReadStateCommand,
    *,
    principal: str,
    operation_key: str,
    latest_delivery_id: LatestDeliveryId,
) -> PublicationReadState:
    if not conn.in_transaction:
        raise RuntimeError("read state requires an authorized owner transaction")
    identity = (principal, operation_key)
    fingerprint = _fingerprint(command)
    receipt = conn.execute(
        "SELECT command, seen_id, manual_unread_revision "
        "FROM publication_read_receipts WHERE principal = ? AND operation_key = ?",
        identity,
    )
    match object_of(receipt.fetchone):
        case None:
            pass
        case (str() as stored, int() as seen, (int() | None) as revision):
            if stored != fingerprint:
                raise ReadStateOperationConflictError(
                    "operation key already identifies a different read command"
                )
            return PublicationReadState(seen, revision)
        case _:
            raise TypeError("invalid publication read receipt")

    _ = conn.execute("SAVEPOINT publication_read_command")
    try:
        _mutate(conn, command, latest_delivery_id)
        result = read_state(conn)
        _ = conn.execute(
            "INSERT INTO publication_read_receipts "
            "(principal, operation_key, command, seen_id, manual_unread_revision) VALUES (?, ?, ?, ?, ?)",
            (*identity, fingerprint, result.seen_id, result.manual_unread_revision),
        )
        _ = conn.execute("RELEASE publication_read_command")
    except BaseException:
        if conn.in_transaction:
            try:
                _ = conn.execute("ROLLBACK TO publication_read_command")
                _ = conn.execute("RELEASE publication_read_command")
            except sqlite3.Error:
                conn.close()
                raise
        raise
    return result


def _fingerprint(command: ReadStateCommand) -> str:
    match command:
        case AdvanceSeen(up_to_id):
            return f"advance_seen:{up_to_id}"
        case MarkManualUnread():
            return "mark_manual_unread"
        case ClearManualUnread(observed_revision):
            return f"clear_manual_unread:{observed_revision}"


def _mutate(
    conn: sqlite3.Connection, command: ReadStateCommand, latest_delivery_id: LatestDeliveryId
) -> None:
    match command:
        case AdvanceSeen(up_to_id):
            if not 0 < up_to_id <= latest_delivery_id(conn):
                raise ValueError("seen position must be within the agent's newest delivery")
            _ = conn.execute(
                "INSERT INTO publication_read_state (singleton, seen_id) VALUES (1, ?) "
                "ON CONFLICT(singleton) DO UPDATE SET seen_id = excluded.seen_id "
                "WHERE publication_read_state.seen_id < excluded.seen_id",
                (up_to_id,),
            )
        case MarkManualUnread():
            _ = conn.execute(
                "INSERT INTO publication_read_state (singleton, seen_id, manual_generation, manual_unread) "
                "VALUES (1, 0, 1, 1) ON CONFLICT(singleton) DO UPDATE SET "
                "manual_generation = publication_read_state.manual_generation + 1, manual_unread = 1"
            )
        case ClearManualUnread(observed_revision):
            _ = conn.execute(
                "UPDATE publication_read_state SET manual_unread = 0 "
                "WHERE singleton = 1 AND manual_unread = 1 AND manual_generation = ?",
                (observed_revision,),
            )
