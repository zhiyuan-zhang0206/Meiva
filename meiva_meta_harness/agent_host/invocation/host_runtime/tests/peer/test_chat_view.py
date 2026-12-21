import sqlite3
from datetime import UTC, datetime

import pytest

from base.api_contracts.conversation.live_chat import AdvanceChatSeen, SetChatVisibility
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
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
