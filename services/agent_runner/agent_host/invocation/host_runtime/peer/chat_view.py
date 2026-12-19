from sqlite3 import Connection
from uuid import UUID

from base.agents.inbox.host_write import OperationKey, OperationKeyConflictError, OriginPrincipal
from base.agents.to_user.delivery.read_state import (
    AdvanceSeen,
    ClearManualUnread,
    MarkManualUnread,
    ReadStateCommand,
    ReadStateOperationConflictError,
    apply_read_state,
    read_state,
)
from base.agents.to_user.delivery.timeline_row import latest_publication_seq
from base.api_contracts.live_chat import (
    AdvanceChatSeen,
    ChatViewState,
    ChatViewWrite,
    ClearChatUnread,
    MarkChatUnread,
    SetChatVisibility,
)
from base.host.boundary.untyped import object_of

from ..config import StrictJSON


class ChatViewSubmission(StrictJSON):
    agent: UUID
    command: ChatViewWrite


def read_chat_view(conn: Connection, *, born_displayed: bool) -> ChatViewState:
    """The operator's view of one Agent's chat. The operator's own hide or unhide decides
    visibility; until there is one, an Agent born hidden (a probe, a smoke test) starts hidden."""
    choice = None
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'operator_chat_visibility' AND type = 'table'"
        ).fetchone()
        is not None
    ):
        choice = object_of(
            conn.execute("SELECT hidden FROM operator_chat_visibility WHERE singleton = 1").fetchone
        )
    hidden = not born_displayed if choice is None else choice == (1,)
    attention = read_state(conn)
    revision = attention.manual_unread_revision
    return ChatViewState(
        hidden=hidden,
        unread=revision is not None or latest_publication_seq(conn) > attention.seen_seq,
        seen_seq=str(attention.seen_seq),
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
    conn: Connection, principal: OriginPrincipal, command: ChatViewWrite, *, born_displayed: bool
) -> ChatViewState:
    key = OperationKey(command.operation_key).value
    step: ReadStateCommand
    match command:
        case SetChatVisibility(hidden=hidden):
            _write_visibility(conn, key, hidden=hidden)
            return read_chat_view(conn, born_displayed=born_displayed)
        case AdvanceChatSeen(up_to_seq=position):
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
            latest_delivery_seq=latest_publication_seq,
        )
    except ReadStateOperationConflictError as error:
        raise OperationKeyConflictError(
            "Operation key identifies a different read change"
        ) from error
    return read_chat_view(conn, born_displayed=born_displayed)
