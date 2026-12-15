from sqlite3 import Connection
from uuid import UUID

from base.agents.inbox.owner_write import OperationKey, OperationKeyConflictError, OriginPrincipal
from base.agents.to_user.delivery.read_state import (
    AdvanceSeen,
    ClearManualUnread,
    MarkManualUnread,
    ReadStateCommand,
    ReadStateOperationConflictError,
    apply_read_state,
    read_state,
)
from base.api_contracts.live_chat import (
    AdvanceChatSeen,
    ChatViewState,
    ChatViewWrite,
    ClearChatUnread,
    MarkChatUnread,
    SetChatVisibility,
)
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.owner_turn_store import has_turn_schema

from ..config import StrictJSON


class ChatViewSubmission(StrictJSON):
    agent: UUID
    command: ChatViewWrite


def _latest_reply(conn: Connection, generation: int) -> int:
    if not has_turn_schema(conn):
        return 0
    match object_of(
        conn.execute(
            "SELECT max(publication_id) FROM owner_turns WHERE generation = ?",
            (generation,),
        ).fetchone
    ):
        case (int() as value,):
            return value
        case (None,):
            return 0
        case _:
            raise ValueError("Invalid Chat publication position")


def read_chat_view(conn: Connection, generation: int) -> ChatViewState:
    hidden = False
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'operator_chat_visibility' AND type = 'table'"
        ).fetchone()
        is not None
    ):
        hidden = object_of(
            conn.execute("SELECT hidden FROM operator_chat_visibility WHERE singleton = 1").fetchone
        ) == (1,)
    attention = read_state(conn)
    revision = attention.manual_unread_revision
    return ChatViewState(
        hidden=hidden,
        unread=revision is not None or _latest_reply(conn, generation) > attention.seen_id,
        seen_id=str(attention.seen_id),
        manual_unread_revision=None if revision is None else str(revision),
    )


def _write_visibility(conn: Connection, key: str, *, hidden: bool) -> None:
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS operator_chat_visibility (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            hidden INTEGER NOT NULL CHECK (hidden IN (0, 1))
        ) STRICT
        """)
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS operator_chat_visibility_receipts (
            operation_key TEXT PRIMARY KEY,
            hidden INTEGER NOT NULL CHECK (hidden IN (0, 1))
        ) STRICT
        """)
    result = conn.execute(
        "INSERT INTO operator_chat_visibility_receipts (operation_key, hidden) VALUES (?, ?) "
        "ON CONFLICT(operation_key) DO NOTHING",
        (key, int(hidden)),
    )
    if result.rowcount == 1:
        _ = conn.execute(
            "INSERT INTO operator_chat_visibility (singleton, hidden) VALUES (1, ?) "
            "ON CONFLICT(singleton) DO UPDATE SET hidden = excluded.hidden",
            (int(hidden),),
        )
    elif object_of(
        conn.execute(
            "SELECT hidden FROM operator_chat_visibility_receipts WHERE operation_key = ?", (key,)
        ).fetchone
    ) != (int(hidden),):
        raise OperationKeyConflictError("Operation key identifies a different visibility change")


def write_chat_view(
    conn: Connection, generation: int, principal: OriginPrincipal, command: ChatViewWrite
) -> ChatViewState:
    key = OperationKey(command.operation_key).value
    step: ReadStateCommand
    match command:
        case SetChatVisibility(hidden=hidden):
            _write_visibility(conn, key, hidden=hidden)
            return read_chat_view(conn, generation)
        case AdvanceChatSeen(up_to_id=position):
            step = AdvanceSeen(int(position))
        case MarkChatUnread():
            step = MarkManualUnread()
        case ClearChatUnread(observed_revision=revision):
            step = ClearManualUnread(int(revision))
    try:
        _ = apply_read_state(
            conn,
            step,
            principal=principal.value,
            operation_key=key,
            latest_delivery_id=lambda db: _latest_reply(db, generation),
        )
    except ReadStateOperationConflictError as error:
        raise OperationKeyConflictError(
            "Operation key identifies a different read change"
        ) from error
    return read_chat_view(conn, generation)
