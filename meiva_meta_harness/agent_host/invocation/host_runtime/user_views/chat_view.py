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
from meiva_meta_harness.domain.timeline.user_view import write_user_choice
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
from meiva_meta_harness.domain.to_user.questions import has_open_question


class ChatViewSubmission(StrictJSON):
    agent: UUID
    command: ChatViewWrite


class OpenQuestionError(ValueError):
    """The user tried to hide an Agent that waits for their answer."""


# meiva:note
# Whether the user sees an Agent is defined here and nowhere else. The stored choice decides;
# until there is one, an Agent born hidden (a probe, a smoke test) is hidden. The user's hide or
# unhide writes the choice, and so does anything that gives them something to read or answer
# (`domain/timeline/user_view.py`).
def read_user_choice(conn: Connection) -> bool | None:
    """True when the user showed the Agent, False when they hid it, None when they did neither."""
    row = object_of(
        conn.execute("SELECT hidden FROM user_chat_visibility WHERE singleton = 1").fetchone
    )
    return None if row is None else row != (1,)


def shown_to_user(*, born_displayed: bool, choice: bool | None) -> bool:
    """Whether the Agent is shown now."""
    return born_displayed if choice is None else choice


def on_user_roster(*, born_displayed: bool, choice: bool | None) -> bool:
    """Whether the Agent has its own roster entry rather than counting as its parent's hidden
    worker. Only an Agent born hidden counts as a hidden worker, so one born shown keeps its
    entry, marked hidden, when the user hides it: without the entry it and its own hidden
    workers would drop out of its ancestors' activity."""
    return born_displayed or shown_to_user(born_displayed=born_displayed, choice=choice)


def read_chat_view(conn: Connection, *, born_displayed: bool) -> ChatViewState:
    """The user's view of one Agent's chat."""
    hidden = not shown_to_user(born_displayed=born_displayed, choice=read_user_choice(conn))
    attention = read_state(conn)
    revision = attention.manual_unread_revision
    return ChatViewState(
        hidden=hidden,
        unread=revision is not None or latest_publication_seq(conn) > attention.seen_seq,
        seen_seq=str(attention.seen_seq),
        manual_unread_revision=None if revision is None else str(revision),
        has_open_question=has_open_question(conn),
    )


def _mark_all_read(conn: Connection) -> None:
    """Leave nothing unread, so that hiding the Agent keeps it hidden."""
    if has_open_question(conn):
        raise OpenQuestionError("Answer or skip the open question before hiding the Agent")
    if head := timeline_head_seq(conn):
        apply_read_state(conn, AdvanceSeen(head), timeline_head_seq=timeline_head_seq)
    if (revision := read_state(conn).manual_unread_revision) is not None:
        apply_read_state(conn, ClearManualUnread(revision), timeline_head_seq=timeline_head_seq)


def write_chat_view(
    conn: Connection, command: ChatViewWrite, *, born_displayed: bool
) -> ChatViewState:
    step: ReadStateCommand
    match command:
        case SetChatVisibility(hidden=hidden):
            if hidden:
                _mark_all_read(conn)
            write_user_choice(conn, shown=not hidden)
            return read_chat_view(conn, born_displayed=born_displayed)
        case AdvanceChatSeen(up_to_seq=position):
            step = AdvanceSeen(int(position))
        case MarkChatUnread():
            step = MarkManualUnread()
            write_user_choice(conn, shown=True)
        case ClearChatUnread(observed_revision=revision):
            step = ClearManualUnread(int(revision))
    apply_read_state(conn, step, timeline_head_seq=timeline_head_seq)
    return read_chat_view(conn, born_displayed=born_displayed)
