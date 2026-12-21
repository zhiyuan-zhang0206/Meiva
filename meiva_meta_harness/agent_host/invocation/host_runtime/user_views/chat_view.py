from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.conversation.live_chat import (
    AdvanceChatSeen,
    ChatViewState,
    ChatViewWrite,
    ClearChatUnread,
    MarkChatUnread,
    SetChatVisibility,
)
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.host_runtime.config import StrictJSON
from meiva_meta_harness.domain.to_user.delivery.read_state import (
    AdvanceSeen,
    ClearManualUnread,
    MarkManualUnread,
    ReadStateCommand,
    apply_read_state,
    read_state,
)
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import (
    latest_publication_seq,
    timeline_head_seq,
)


class ChatViewSubmission(StrictJSON):
    agent: UUID
    command: ChatViewWrite


def read_chat_view(conn: Connection, *, born_displayed: bool) -> ChatViewState:
    """The user's view of one Agent's chat. The user's own hide or unhide decides
    visibility; until there is one, an Agent born hidden (a probe, a smoke test) starts hidden."""
    choice = object_of(
        conn.execute("SELECT hidden FROM user_chat_visibility WHERE singleton = 1").fetchone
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


def _write_visibility(conn: Connection, *, hidden: bool) -> None:
    _ = conn.execute(
        "INSERT INTO user_chat_visibility (singleton, hidden) VALUES (1, ?) "
        "ON CONFLICT(singleton) DO UPDATE SET hidden = excluded.hidden",
        (int(hidden),),
    )


def write_chat_view(
    conn: Connection, command: ChatViewWrite, *, born_displayed: bool
) -> ChatViewState:
    step: ReadStateCommand
    match command:
        case SetChatVisibility(hidden=hidden):
            _write_visibility(conn, hidden=hidden)
            return read_chat_view(conn, born_displayed=born_displayed)
        case AdvanceChatSeen(up_to_seq=position):
            step = AdvanceSeen(int(position))
        case MarkChatUnread():
            step = MarkManualUnread()
        case ClearChatUnread(observed_revision=revision):
            step = ClearManualUnread(int(revision))
    apply_read_state(conn, step, timeline_head_seq=timeline_head_seq)
    return read_chat_view(conn, born_displayed=born_displayed)
