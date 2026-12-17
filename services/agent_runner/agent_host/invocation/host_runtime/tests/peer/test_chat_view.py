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
from base.api_contracts.live_chat import AdvanceChatSeen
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
    assert read_chat_view(conn).unread is False

    background = _publish(conn, "meiva.owner-agy.background.v1:session:0")
    assert read_chat_view(conn).unread is True

    with pytest.raises(ValueError, match="newest delivery"):
        _ = write_chat_view(
            conn,
            _OPERATOR,
            AdvanceChatSeen(
                action="advance_chat_seen", operation_key="ahead", up_to_id=str(background + 1)
            ),
        )
    seen = write_chat_view(
        conn,
        _OPERATOR,
        AdvanceChatSeen(action="advance_chat_seen", operation_key="read", up_to_id=str(background)),
    )
    assert seen.unread is False
    assert seen.seen_id == str(background)
