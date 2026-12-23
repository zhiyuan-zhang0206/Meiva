import sqlite3
from datetime import UTC, datetime

import pytest

from base.api_contracts.conversation.live_chat import (
    AdvanceChatSeen,
    ChatViewState,
    ClearChatUnread,
    MarkChatUnread,
    SetChatVisibility,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
    OpenQuestionError,
    read_chat_view,
    write_chat_view,
)
from meiva_meta_harness.domain.timeline.mapping import (
    projection_gap_item_write,
    publication_item_write,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import (
    append_inline_publication,
    latest_publication_seq,
    timeline_head_seq,
)
from meiva_meta_harness.storage.schemas.agent import AGENT_DB


def _publish(conn: sqlite3.Connection, key: str) -> int:
    return append_inline_publication(conn, key, f"Reply {key}", created_at=datetime.now(UTC)).id


def test_a_publication_without_a_host_turn_is_unread_and_bounds_seen() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    _ = conn.executescript(AGENT_DB.ddl)
    _ = conn.execute("BEGIN")
    assert read_chat_view(conn, born_displayed=True).unread is False

    _ = _publish(conn, "meiva.owner-agy.background.v1:session:0")
    background_seq = latest_publication_seq(conn)
    assert read_chat_view(conn, born_displayed=True).unread is True

    with pytest.raises(ValueError, match="agent's timeline"):
        _ = write_chat_view(
            conn,
            AdvanceChatSeen(
                action="advance_chat_seen",
                up_to_seq=str(background_seq + 1),
            ),
            born_displayed=True,
        )
    seen = write_chat_view(
        conn,
        AdvanceChatSeen(action="advance_chat_seen", up_to_seq=str(background_seq)),
        born_displayed=True,
    )
    assert seen.unread is False
    assert seen.seen_seq == str(background_seq)

    _ = _publish(conn, "later")
    later_seq = latest_publication_seq(conn)
    current = write_chat_view(
        conn,
        AdvanceChatSeen(action="advance_chat_seen", up_to_seq=str(later_seq)),
        born_displayed=True,
    )
    stale = write_chat_view(
        conn,
        AdvanceChatSeen(action="advance_chat_seen", up_to_seq=str(background_seq)),
        born_displayed=True,
    )
    assert stale == current
    assert stale.seen_seq == str(later_seq)


def _append_hidden_tail(conn: sqlite3.Connection, count: int) -> None:
    store = TimelineStoreV4()
    for index in range(count):
        if index % 2:
            item = publication_item_write(
                item_id=f"hidden:{index}",
                source_key=f"hidden:{index}",
                content=f"MEIVA_HIDE_FROM_USER\nwork {index}",
                created_at=datetime.now(UTC),
                reply_mode="prefix",
            )
        else:
            item = projection_gap_item_write(
                gap_key=f"{index:064x}",
                harness="antigravity",
                session_id="session",
                source_ref=f"record:{index}",
                detail="Closed record contradicts its canonical turn projection",
                observed_at=datetime.now(UTC).isoformat(),
            )
        _ = store.append_item(conn, item)


def test_reading_the_tail_clears_unread_behind_a_long_hidden_tail() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    _ = conn.executescript(AGENT_DB.ddl)
    _ = conn.execute("BEGIN")
    _ = _publish(conn, "visible")
    visible_seq = latest_publication_seq(conn)
    _append_hidden_tail(conn, 200)
    head = timeline_head_seq(conn)
    assert latest_publication_seq(conn) == visible_seq
    assert head == visible_seq + 200
    assert read_chat_view(conn, born_displayed=True).unread is True

    with pytest.raises(ValueError, match="agent's timeline"):
        _ = write_chat_view(
            conn,
            AdvanceChatSeen(action="advance_chat_seen", up_to_seq=str(head + 1)),
            born_displayed=True,
        )
    seen = write_chat_view(
        conn,
        AdvanceChatSeen(action="advance_chat_seen", up_to_seq=str(head)),
        born_displayed=True,
    )
    assert seen.unread is False
    assert seen.seen_seq == str(head)

    _ = _publish(conn, "after the tail")
    assert read_chat_view(conn, born_displayed=True).unread is True


def _hide(conn: sqlite3.Connection, *, hidden: bool, born_displayed: bool) -> bool:
    command = SetChatVisibility(action="set_chat_visibility", hidden=hidden)
    return write_chat_view(conn, command, born_displayed=born_displayed).hidden


def test_an_agent_born_hidden_starts_hidden_until_the_user_unhides_it() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    _ = conn.executescript(AGENT_DB.ddl)
    _ = conn.execute("BEGIN")
    assert read_chat_view(conn, born_displayed=False).hidden is True
    assert read_chat_view(conn, born_displayed=True).hidden is False

    assert _hide(conn, hidden=False, born_displayed=False) is False
    assert read_chat_view(conn, born_displayed=False).hidden is False
    assert _hide(conn, hidden=True, born_displayed=False) is True
    assert read_chat_view(conn, born_displayed=False).hidden is True


def test_an_user_hide_outlasts_a_displayed_birth() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    _ = conn.executescript(AGENT_DB.ddl)
    _ = conn.execute("BEGIN")
    assert _hide(conn, hidden=True, born_displayed=True) is True
    assert read_chat_view(conn, born_displayed=True).hidden is True


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    _ = conn.executescript(AGENT_DB.ddl)
    _ = conn.execute("BEGIN")
    return conn


def _reply(conn: sqlite3.Connection, key: str, content: str) -> None:
    item = publication_item_write(
        item_id=key,
        source_key=key,
        content=content,
        created_at=datetime.now(UTC),
        reply_mode="prefix",
    )
    _ = TimelineStoreV4().upsert_item(conn, item)


def _view(conn: sqlite3.Connection, *, born_displayed: bool = False) -> ChatViewState:
    return read_chat_view(conn, born_displayed=born_displayed)


@pytest.mark.parametrize("born_displayed", [False, True])
def test_a_new_message_shows_a_hidden_agent_and_reading_it_keeps_it_shown(
    born_displayed: bool,
) -> None:
    conn = _conn()
    _ = _hide(conn, hidden=True, born_displayed=born_displayed)

    _ = _publish(conn, "news")

    view = _view(conn, born_displayed=born_displayed)
    assert (view.hidden, view.unread) == (False, True)
    seen = write_chat_view(
        conn,
        AdvanceChatSeen(action="advance_chat_seen", up_to_seq=str(timeline_head_seq(conn))),
        born_displayed=born_displayed,
    )
    assert (seen.hidden, seen.unread) == (False, False)


def test_a_reply_kept_from_the_user_leaves_the_agent_hidden() -> None:
    conn = _conn()

    _reply(conn, "work", "MEIVA_HIDE_FROM_USER\nwork")

    view = _view(conn)
    assert (view.hidden, view.unread) == (True, False)
    _reply(conn, "answer", "MEIVA_DISPLAY_TO_USER\ndone")
    assert _view(conn).hidden is False


def test_rewriting_a_message_the_user_has_read_leaves_the_agent_hidden() -> None:
    conn = _conn()
    _reply(conn, "answer", "MEIVA_DISPLAY_TO_USER\nfirst")
    _ = _hide(conn, hidden=True, born_displayed=False)

    _reply(conn, "answer", "MEIVA_DISPLAY_TO_USER\nfirst, revised")

    view = _view(conn)
    assert (view.hidden, view.unread) == (True, False)


def test_hiding_marks_everything_read() -> None:
    conn = _conn()
    _ = _publish(conn, "news")
    _ = write_chat_view(conn, MarkChatUnread(action="mark_chat_unread"), born_displayed=True)

    _ = _hide(conn, hidden=True, born_displayed=True)

    view = _view(conn, born_displayed=True)
    assert (view.hidden, view.unread, view.manual_unread_revision) == (True, False, None)
    assert view.seen_seq == str(timeline_head_seq(conn))


def test_marking_a_hidden_agent_unread_shows_it_and_clearing_keeps_it_shown() -> None:
    conn = _conn()

    marked = write_chat_view(conn, MarkChatUnread(action="mark_chat_unread"), born_displayed=False)

    assert (marked.hidden, marked.unread) == (False, True)
    assert marked.manual_unread_revision is not None
    cleared = write_chat_view(
        conn,
        ClearChatUnread(
            action="clear_chat_unread", observed_revision=marked.manual_unread_revision
        ),
        born_displayed=False,
    )
    assert (cleared.hidden, cleared.unread) == (False, False)


def test_an_agent_with_an_open_question_cannot_be_hidden() -> None:
    conn = _conn()
    _ = _publish(conn, "news")
    _ = conn.execute("INSERT INTO host_questions(item) VALUES('{}')")

    with pytest.raises(OpenQuestionError):
        _ = _hide(conn, hidden=True, born_displayed=True)

    view = _view(conn, born_displayed=True)
    assert (view.hidden, view.unread) == (False, True)
