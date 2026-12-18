from __future__ import annotations

import sqlite3
from pathlib import Path
from uuid import UUID

import pytest

from base.agents.inbox.host_write import OperationKeyConflictError
from base.api_contracts.live_chat import (
    AdvanceChatSeen,
    ChatViewState,
    ClearChatUnread,
    MarkChatUnread,
    SetChatVisibility,
)
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_runtime.host_db.external_agents import (
    ExternalAgentStore,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.migrate import (
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.outbox import (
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


def test_hidden_displays_after_visible_do_not_cause_stuck_unread(tmp_path: Path) -> None:
    db_path = ensure_host_db(tmp_path / "mini" / "state")
    store = ExternalAgentStore()
    agent_uuid = str(UUID("0190a000-0000-7000-8000-000000009022"))

    with host_db_connection(db_path) as conn:
        first = store.display_to_user(
            conn,
            agent_uuid=agent_uuid,
            content="Visible update 1",
            reply_key="vis-1",
            now="2026-12-16T10:00:00Z",
        )
        _ = store.display_to_user(
            conn,
            agent_uuid=agent_uuid,
            content=None,
            reply_key="empty-1",
            now="2026-12-16T10:01:00Z",
        )
        _ = store.display_to_user(
            conn,
            agent_uuid=agent_uuid,
            content="MEIVA_HIDE_FROM_USER\nInternal heartbeat",
            reply_key="hide-1",
            now="2026-12-16T10:02:00Z",
        )
        assert store.visible_publication_ids(conn, agent_uuid) == {first.id: 1}
        assert store.read_chat_view(conn, agent_uuid).unread is True

        seen = store.write_chat_view(
            conn,
            agent_uuid,
            AdvanceChatSeen(action="advance_chat_seen", operation_key="seen-vis-1", up_to_id="1"),
            now="2026-12-16T10:03:00Z",
        )
        assert seen == ChatViewState(
            hidden=False, unread=False, seen_id="1", manual_unread_revision=None
        )

        second = store.display_to_user(
            conn,
            agent_uuid=agent_uuid,
            content="MEIVA_DISPLAY_TO_USER\nVisible update 2",
            reply_key="vis-2",
            now="2026-12-16T10:04:00Z",
        )
        assert store.visible_publication_ids(conn, agent_uuid) == {first.id: 1, second.id: 2}
        assert store.read_chat_view(conn, agent_uuid).unread is True
        seen2 = store.write_chat_view(
            conn,
            agent_uuid,
            AdvanceChatSeen(action="advance_chat_seen", operation_key="seen-vis-2", up_to_id="2"),
            now="2026-12-16T10:05:00Z",
        )
        assert seen2.unread is False
        assert seen2.seen_id == "2"


def test_cross_host_synced_displays_with_divergent_autoincrement_ids_clear_unread(
    tmp_path: Path,
) -> None:
    db_a = ensure_host_db(tmp_path / "air" / "state")
    db_b = ensure_host_db(tmp_path / "mini" / "state")
    store = ExternalAgentStore()
    other_uuid = str(UUID("0190a000-0000-7000-8000-000000009001"))
    agent_17 = str(UUID("0190a000-0000-7000-8000-000000009017"))

    # Pre-populate Host B with replies from another external agent so AUTOINCREMENT diverges.
    with host_db_connection(db_b) as conn_b:
        for idx in range(5):
            _ = store.display_to_user(
                conn_b,
                agent_uuid=other_uuid,
                content=f"Other reply {idx}",
                reply_key=f"other-{idx}",
                now=f"2026-12-16T09:0{idx}:00Z",
            )
        conn_b.commit()

    # Agent #17 posts on Host A (connected_host) and user reads it there.
    with host_db_connection(db_a) as conn_a:
        rep_a = store.display_to_user(
            conn_a,
            agent_uuid=agent_17,
            content="Hello from #17",
            reply_key="a17-r1",
            now="2026-12-16T10:00:00Z",
        )
        assert rep_a.id == 1
        assert store.visible_publication_ids(conn_a, agent_17) == {1: 1}
        seen_a = store.write_chat_view(
            conn_a,
            agent_17,
            AdvanceChatSeen(action="advance_chat_seen", operation_key="a17-seen-1", up_to_id="1"),
            now="2026-12-16T10:01:00Z",
        )
        assert seen_a.unread is False
        events_a, latest_a = read_outbox_since(conn_a, since_seq=0)
        conn_a.commit()

    # Sync Host A -> Host B: local SQLite id on Host B is 6, but publication_id is still 1.
    with host_db_connection(db_b) as conn_b:
        _ = apply_peer_sync_batch(
            conn_b,
            peer_host="air",
            events=events_a,
            latest_seq=latest_a,
            observed_at="2026-12-16T10:01:30Z",
        )
        synced = store.list_displays(conn_b, agent_17)
        assert len(synced) == 1
        assert synced[0].id == 6
        assert store.visible_publication_ids(conn_b, agent_17) == {6: 1}
        assert store.read_chat_view(conn_b, agent_17) == ChatViewState(
            hidden=False, unread=False, seen_id="1", manual_unread_revision=None
        )

        # Simulate legacy pre-fix raw AUTOINCREMENT seen_id=50, then verify next visible reply clamps it.
        _ = conn_b.execute(
            "UPDATE external_chat_view SET seen_id = 50 WHERE agent_uuid = ?",
            (agent_17,),
        )
        _ = store.display_to_user(
            conn_b,
            agent_uuid=agent_17,
            content="Follow-up from #17",
            reply_key="a17-r2",
            now="2026-12-16T10:02:00Z",
        )
        after_legacy = store.read_chat_view(conn_b, agent_17)
        assert after_legacy.unread is True
        assert after_legacy.seen_id == "1"
        cleared = store.write_chat_view(
            conn_b,
            agent_17,
            AdvanceChatSeen(action="advance_chat_seen", operation_key="a17-seen-2", up_to_id="2"),
            now="2026-12-16T10:03:00Z",
        )
        assert cleared.unread is False
        assert cleared.seen_id == "2"


def test_pre_upgrade_legacy_seen_id_above_latest_is_clamped_on_read_and_advance(
    tmp_path: Path,
) -> None:
    db_path = ensure_host_db(tmp_path / "mini" / "state")
    store = ExternalAgentStore()
    agent_uuid = str(UUID("0190a000-0000-7000-8000-000000009048"))

    with host_db_connection(db_path) as conn:
        for idx in range(1, 3):
            _ = store.display_to_user(
                conn,
                agent_uuid=agent_uuid,
                content=f"Reply {idx}",
                reply_key=f"pre-r{idx}",
                now=f"2026-12-16T11:0{idx}:00Z",
            )
        _ = conn.execute(
            """
            INSERT INTO external_chat_view (
                agent_uuid, hidden, seen_id, manual_unread_revision, next_revision, updated_at
            ) VALUES (?, 0, 48, NULL, 1, '2026-12-16T11:05:00Z')
            """,
            (agent_uuid,),
        )
        # Before any new display is inserted, read clamps effective_seen to latest_reply (2).
        assert store.read_chat_view(conn, agent_uuid) == ChatViewState(
            hidden=False, unread=False, seen_id="2", manual_unread_revision=None
        )
        # AdvanceChatSeen also clamps the stored legacy seen_id from 48 down to pos (2).
        advanced = store.write_chat_view(
            conn,
            agent_uuid,
            AdvanceChatSeen(action="advance_chat_seen", operation_key="clamp-adv", up_to_id="2"),
            now="2026-12-16T11:06:00Z",
        )
        assert advanced == ChatViewState(
            hidden=False, unread=False, seen_id="2", manual_unread_revision=None
        )
        stored_row = object_of(
            conn.execute(
                "SELECT seen_id FROM external_chat_view WHERE agent_uuid = ?",
                (agent_uuid,),
            ).fetchone
        )
        assert stored_row == (2,)


# meiva:note
# A display is stored, synced to peers and served to every Chat reader: a key the agent pasted from a
# tool's output keeps only its provider prefix. The body is a repeated fixture word, built here so no
# credential-shaped literal is in the source.
def test_a_display_is_stored_and_synced_without_a_pasted_credential(tmp_path: Path) -> None:
    db_path = ensure_host_db(tmp_path / "state")
    store = ExternalAgentStore()
    agent_uuid = str(UUID("0190a000-0000-7000-8000-000000009022"))
    body = "fixtureFAKE0" * 8

    with host_db_connection(db_path) as conn:
        reply = store.display_to_user(
            conn,
            agent_uuid=agent_uuid,
            content=f"The host runs with sk-ant-oat01-{body} from its plist.",
            reply_key="disp-secret",
            now="2026-12-18T10:00:00Z",
        )
        listed = store.list_displays(conn, agent_uuid)
        events, _ = read_outbox_since(conn, since_seq=0)

    masked = "The host runs with sk-ant-oat01-*** from its plist."
    assert reply.content == masked
    assert [display.content for display in listed] == [masked]
    assert events
    assert all(body not in event.payload_json for event in events)
