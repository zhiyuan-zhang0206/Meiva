import sqlite3
from datetime import UTC, datetime
from hashlib import sha256

import pytest

from base.agents.inbox.host_write import OriginPrincipal
from base.agents.to_user.delivery.read_state import initialize_read_state
from base.agents.to_user.delivery.sqlite_store import (
    append_publication_reference,
    ensure_publication_schema,
)
from base.agents.to_user.delivery.timeline_row import latest_publication_seq
from base.api_contracts.live_chat import AdvanceChatSeen, SetChatVisibility
from services.agent_runner.agent_host.invocation.host_runtime.peer.chat_view import (
    read_chat_view,
    write_chat_view,
)

_OPERATOR = OriginPrincipal("operator")


def _publish(conn: sqlite3.Connection, key: str) -> int:
    return append_publication_reference(
        conn, key, sha256(key.encode()).digest(), mode="naive", created_at=datetime.now(UTC)
    ).id


def test_a_publication_without_a_host_turn_is_unread_and_bounds_seen() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    _ = conn.execute("BEGIN")
    ensure_publication_schema(conn)
    initialize_read_state(conn)
    assert read_chat_view(conn, born_displayed=True).unread is False

    _ = _publish(conn, "meiva.owner-agy.background.v1:session:0")
    background_seq = latest_publication_seq(conn)
    assert read_chat_view(conn, born_displayed=True).unread is True

    with pytest.raises(ValueError, match="newest delivery"):
        _ = write_chat_view(
            conn,
            _OPERATOR,
            AdvanceChatSeen(
                action="advance_chat_seen",
                operation_key="ahead",
                up_to_seq=str(background_seq + 1),
            ),
            born_displayed=True,
        )
    seen = write_chat_view(
        conn,
        _OPERATOR,
        AdvanceChatSeen(
            action="advance_chat_seen", operation_key="read", up_to_seq=str(background_seq)
        ),
        born_displayed=True,
    )
    assert seen.unread is False
    assert seen.seen_seq == str(background_seq)


def _hide(conn: sqlite3.Connection, key: str, *, hidden: bool, born_displayed: bool) -> bool:
    command = SetChatVisibility(action="set_chat_visibility", operation_key=key, hidden=hidden)
    return write_chat_view(conn, _OPERATOR, command, born_displayed=born_displayed).hidden


def test_an_agent_born_hidden_starts_hidden_until_the_operator_unhides_it() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    _ = conn.execute("BEGIN")
    ensure_publication_schema(conn)
    initialize_read_state(conn)
    assert read_chat_view(conn, born_displayed=False).hidden is True
    assert read_chat_view(conn, born_displayed=True).hidden is False

    assert _hide(conn, "unhide", hidden=False, born_displayed=False) is False
    assert read_chat_view(conn, born_displayed=False).hidden is False
    assert _hide(conn, "hide", hidden=True, born_displayed=False) is True
    assert read_chat_view(conn, born_displayed=False).hidden is True


def test_an_operator_hide_outlasts_a_displayed_birth() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    _ = conn.execute("BEGIN")
    ensure_publication_schema(conn)
    initialize_read_state(conn)
    assert _hide(conn, "hide", hidden=True, born_displayed=True) is True
    assert read_chat_view(conn, born_displayed=True).hidden is True
