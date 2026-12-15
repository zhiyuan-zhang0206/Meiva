from __future__ import annotations

import sqlite3
from pathlib import Path
from uuid import UUID

import pytest

from base.agents.inbox.owner_write import OperationKeyConflictError
from base.api_contracts.live_chat import (
    AdvanceChatSeen,
    ChatViewState,
    ClearChatUnread,
    MarkChatUnread,
    SetChatVisibility,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.external_agents import (
    ExternalAgentStore,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.migrate import (
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.outbox import (
    apply_peer_sync_batch,
    read_outbox_since,
)


def _assert_synced_displays(
    conn_b: sqlite3.Connection, store: ExternalAgentStore, agent_uuid: str, seen_id: str
) -> None:
    assert store.read_chat_view(conn_b, agent_uuid) == ChatViewState(
        hidden=True,
        unread=False,
        seen_id=seen_id,
        manual_unread_revision=None,
    )
    synced_displays = store.list_displays(conn_b, agent_uuid)
    assert len(synced_displays) == 2
    assert synced_displays[0].content == "Follow-up note"
    assert synced_displays[1].suggestions == ("Approve", "Request changes")


def test_display_to_user_chat_view_and_peer_sync(tmp_path: Path) -> None:
    db_a = ensure_host_db(tmp_path / "mini" / "state")
    db_b = ensure_host_db(tmp_path / "air" / "state")
    store = ExternalAgentStore()
    agent_uuid = str(UUID("0190a000-0000-7000-8000-000000009021"))

    with host_db_connection(db_a) as conn:
        assert store.read_chat_view(conn, agent_uuid) == ChatViewState(
            hidden=False, unread=False, seen_id="0", manual_unread_revision=None
        )
        first = store.display_to_user(
            conn,
            agent_uuid=agent_uuid,
            content="Ready for review",
            suggestions=("Approve", "Request changes"),
            reply_key="disp-1",
            now="2026-12-15T12:02:00Z",
        )
        assert (
            store.display_to_user(
                conn,
                agent_uuid=agent_uuid,
                content="Ready for review",
                suggestions=("Approve", "Request changes"),
                reply_key="disp-1",
                now="2026-12-15T12:02:00Z",
            )
            == first
        )
        assert first.suggestions == ("Approve", "Request changes")
        assert first.read_at is None

        second = store.display_to_user(
            conn,
            agent_uuid=agent_uuid,
            content="Follow-up note",
            reply_key="disp-2",
            now="2026-12-15T12:03:00Z",
        )
        assert [item.id for item in store.list_displays(conn, agent_uuid, limit=10)] == [
            second.id,
            first.id,
        ]
        assert store.read_chat_view(conn, agent_uuid) == ChatViewState(
            hidden=False, unread=True, seen_id="0", manual_unread_revision=None
        )
        with pytest.raises(ValueError):
            _ = store.display_to_user(
                conn,
                agent_uuid=agent_uuid,
                content=None,
                suggestions=("Invalid",),
                reply_key="disp-bad",
                now="2026-12-15T12:03:30Z",
            )
        with pytest.raises(ValueError, match="newest delivery"):
            _ = store.write_chat_view(
                conn,
                agent_uuid,
                AdvanceChatSeen(
                    action="advance_chat_seen",
                    operation_key="seen-oob",
                    up_to_id=str(second.id + 1),
                ),
                now="2026-12-15T12:03:45Z",
            )

        partial = store.write_chat_view(
            conn,
            agent_uuid,
            AdvanceChatSeen(
                action="advance_chat_seen", operation_key="seen-1", up_to_id=str(first.id)
            ),
            now="2026-12-15T12:04:00Z",
        )
        assert partial == ChatViewState(
            hidden=False, unread=True, seen_id=str(first.id), manual_unread_revision=None
        )
        with pytest.raises(OperationKeyConflictError):
            _ = store.write_chat_view(
                conn,
                agent_uuid,
                AdvanceChatSeen(
                    action="advance_chat_seen", operation_key="seen-1", up_to_id=str(second.id)
                ),
                now="2026-12-15T12:04:01Z",
            )

        caught_up = store.write_chat_view(
            conn,
            agent_uuid,
            AdvanceChatSeen(
                action="advance_chat_seen", operation_key="seen-2", up_to_id=str(second.id)
            ),
            now="2026-12-15T12:05:00Z",
        )
        assert caught_up == ChatViewState(
            hidden=False, unread=False, seen_id=str(second.id), manual_unread_revision=None
        )
        assert (
            store.write_chat_view(
                conn,
                agent_uuid,
                AdvanceChatSeen(
                    action="advance_chat_seen", operation_key="seen-1", up_to_id=str(first.id)
                ),
                now="2026-12-15T12:05:01Z",
            )
            == caught_up
        )

        marked = store.write_chat_view(
            conn,
            agent_uuid,
            MarkChatUnread(action="mark_chat_unread", operation_key="mark-1"),
            now="2026-12-15T12:05:10Z",
        )
        assert marked == ChatViewState(
            hidden=False, unread=True, seen_id=str(second.id), manual_unread_revision="1"
        )
        marked2 = store.write_chat_view(
            conn,
            agent_uuid,
            MarkChatUnread(action="mark_chat_unread", operation_key="mark-2"),
            now="2026-12-15T12:05:15Z",
        )
        assert (
            store.write_chat_view(
                conn,
                agent_uuid,
                ClearChatUnread(
                    action="clear_chat_unread", operation_key="clear-stale", observed_revision="1"
                ),
                now="2026-12-15T12:05:20Z",
            )
            == marked2
        )
        cleared = store.write_chat_view(
            conn,
            agent_uuid,
            ClearChatUnread(
                action="clear_chat_unread", operation_key="clear-2", observed_revision="2"
            ),
            now="2026-12-15T12:05:25Z",
        )
        assert cleared.unread is False and cleared.manual_unread_revision is None
        hidden = store.write_chat_view(
            conn,
            agent_uuid,
            SetChatVisibility(action="set_chat_visibility", operation_key="hide-1", hidden=True),
            now="2026-12-15T12:05:30Z",
        )
        assert hidden.hidden is True
        events, _ = read_outbox_since(conn, since_seq=0)

    with host_db_connection(db_b) as conn_b:
        _ = apply_peer_sync_batch(
            conn_b,
            peer_host="mini",
            events=events,
            latest_seq=0,
            observed_at="2026-12-15T12:06:00Z",
        )
        _assert_synced_displays(conn_b, store, agent_uuid, str(second.id))
