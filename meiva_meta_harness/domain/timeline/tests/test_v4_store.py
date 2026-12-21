from __future__ import annotations

import sqlite3

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import (
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
)
from meiva_meta_harness.domain.timeline.v4_store import (
    InvalidStatusTransitionError,
    ItemConflictError,
    TimelineItemWrite,
    TimelineStoreV4,
)
from meiva_meta_harness.storage.schemas.timeline_v4 import (
    HOST_PROJECTED_TURNS_V4_DDL,
    TIMELINE_V4_TABLES_DDL,
)


def _open_v4_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(
        """
        CREATE TABLE host_inbox (id INTEGER PRIMARY KEY AUTOINCREMENT) STRICT;
        CREATE TABLE publication_read_state (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            seen_seq INTEGER NOT NULL CHECK (seen_seq >= 0),
            manual_generation INTEGER NOT NULL DEFAULT 0 CHECK (manual_generation >= 0),
            manual_unread INTEGER NOT NULL DEFAULT 0 CHECK (
                manual_unread = 0 OR (manual_unread = 1 AND manual_generation > 0)
            )
        ) STRICT;
        """
        + TIMELINE_V4_TABLES_DDL
        + HOST_PROJECTED_TURNS_V4_DDL
    )
    return conn


def _seed_parallel_turn(conn: sqlite3.Connection, store: TimelineStoreV4) -> None:
    conn.execute("BEGIN")
    # Real occurrence order: A_call, B_call, B_out, A_out (no pre-reserved empty outputs).
    for item in (
        TimelineItemWrite(
            item_id="call:A",
            turn_id="t1",
            kind=TimelineItemKind.TOOL_CALL,
            status=TimelineItemStatus.COMPLETED,
            user_facing=False,
            payload="cmd A",
            meta=TimelineItemMeta(tool_name="Bash", tool_use_id="uA"),
        ),
        TimelineItemWrite(
            item_id="call:B",
            turn_id="t1",
            kind=TimelineItemKind.TOOL_CALL,
            status=TimelineItemStatus.COMPLETED,
            user_facing=False,
            payload="cmd B",
            meta=TimelineItemMeta(tool_name="Bash", tool_use_id="uB"),
        ),
        TimelineItemWrite(
            item_id="out:B",
            turn_id="t1",
            parent_item_id="call:B",
            kind=TimelineItemKind.TOOL_CALL_OUTPUT,
            status=TimelineItemStatus.COMPLETED,
            user_facing=False,
            payload="res B",
            meta=TimelineItemMeta(tool_use_id="uB"),
        ),
        TimelineItemWrite(
            item_id="out:A",
            turn_id="t1",
            parent_item_id="call:A",
            kind=TimelineItemKind.TOOL_CALL_OUTPUT,
            status=TimelineItemStatus.COMPLETED,
            user_facing=False,
            payload="res A",
            meta=TimelineItemMeta(tool_use_id="uA"),
        ),
        TimelineItemWrite(
            item_id="reply:1",
            turn_id="t1",
            kind=TimelineItemKind.ASSISTANT_MESSAGE,
            status=TimelineItemStatus.COMPLETED,
            user_facing=True,
            payload="done!",
            meta=TimelineItemMeta(harness=Harness.CODEX),
        ),
        TimelineItemWrite(
            item_id="narration:1",
            turn_id="t1",
            kind=TimelineItemKind.ASSISTANT_MESSAGE,
            status=TimelineItemStatus.COMPLETED,
            user_facing=False,
            payload="internal closing",
            body_state=TimelineBodyState.AVAILABLE,
        ),
    ):
        store.append_item(conn, item)
    conn.execute("COMMIT")


def test_ddl_matches_wire_enums_and_enforces_checks() -> None:
    for enum_cls in (TimelineItemKind, TimelineItemStatus, TimelineBodyState, Harness):
        for member in enum_cls:
            assert f"'{member.value}'" in TIMELINE_V4_TABLES_DDL
    conn = _open_v4_db()
    for bad_sql in (
        "INSERT INTO timeline_items (rev, item_id, kind, status, user_facing, payload) "
        "VALUES (1, 'bad1', 'system_prompt', 'completed', 0, 'x')",
        "INSERT INTO timeline_items (rev, item_id, kind, status, user_facing, payload) "
        "VALUES (1, 'bad2', 'compact_request', 'completed', 0, 'x')",
        "INSERT INTO timeline_items (rev, item_id, kind, status, note_type, user_facing, payload) "
        "VALUES (1, 'bad3', 'tool_call', 'completed', 'attach', 0, 'x')",
        "INSERT INTO timeline_items (rev, item_id, kind, status, note_harness, user_facing, payload) "
        "VALUES (1, 'bad4', 'system_note', 'completed', 'codex', 0, 'x')",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(bad_sql)
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


def test_append_upsert_rev_monotonicity_and_status_guards() -> None:
    conn = _open_v4_db()
    store = TimelineStoreV4()
    with pytest.raises(RuntimeError, match="active transaction"):
        store.append_item(
            conn,
            TimelineItemWrite(
                item_id="m1",
                kind=TimelineItemKind.USER_MESSAGE,
                status=TimelineItemStatus.COMPLETED,
                user_facing=True,
                payload="hi",
            ),
        )
    conn.execute("BEGIN")
    conn.execute("INSERT INTO host_inbox (id) VALUES (42)")
    created = store.append_item(
        conn,
        TimelineItemWrite(
            item_id="inbox:42",
            kind=TimelineItemKind.USER_MESSAGE,
            status=TimelineItemStatus.PENDING,
            user_facing=True,
            payload="hello",
            inbox_id=42,
        ),
    )
    assert (created.seq, created.rev) == ("1", "1")
    replayed = store.upsert_item(
        conn,
        TimelineItemWrite(
            item_id="inbox:42",
            kind=TimelineItemKind.USER_MESSAGE,
            status=TimelineItemStatus.PENDING,
            user_facing=True,
            payload="hello",
            inbox_id=42,
        ),
    )
    assert (replayed.seq, replayed.rev) == ("1", "1")
    done = store.upsert_item(
        conn,
        TimelineItemWrite(
            item_id="inbox:42",
            kind=TimelineItemKind.USER_MESSAGE,
            status=TimelineItemStatus.COMPLETED,
            user_facing=True,
            payload="hello",
            inbox_id=42,
        ),
    )
    assert (done.seq, done.rev, done.status) == ("1", "2", TimelineItemStatus.COMPLETED)
    with pytest.raises(InvalidStatusTransitionError):
        store.upsert_item(
            conn,
            TimelineItemWrite(
                item_id="inbox:42",
                kind=TimelineItemKind.USER_MESSAGE,
                status=TimelineItemStatus.FAILED,
                user_facing=True,
                payload="hello",
                inbox_id=42,
            ),
        )
    with pytest.raises(ItemConflictError):
        store.upsert_item(
            conn,
            TimelineItemWrite(
                item_id="inbox:42",
                kind=TimelineItemKind.SYSTEM_NOTE,
                status=TimelineItemStatus.COMPLETED,
                user_facing=False,
                payload="hello",
                inbox_id=42,
            ),
        )
    interrupted = store.upsert_item(
        conn,
        TimelineItemWrite(
            item_id="msg:1",
            kind=TimelineItemKind.ASSISTANT_MESSAGE,
            status=TimelineItemStatus.INTERRUPTED,
            user_facing=True,
            payload="partial",
            source_key="pub-key-1",
        ),
    )
    amended = store.upsert_item(
        conn,
        TimelineItemWrite(
            item_id="msg:1",
            kind=TimelineItemKind.ASSISTANT_MESSAGE,
            status=TimelineItemStatus.COMPLETED,
            user_facing=True,
            payload="full final answer",
            source_key="pub-key-1",
        ),
    )
    assert amended.seq == interrupted.seq
    assert int(amended.rev) == int(interrupted.rev) + 1
    assert amended.payload == "full final answer"
    conn.execute("COMMIT")
    conn.close()


def test_parallel_tool_calls_and_pagination() -> None:
    conn = _open_v4_db()
    store = TimelineStoreV4()
    _seed_parallel_turn(conn, store)
    page = store.read_page(conn, limit=3)
    assert [i.item_id for i in page.items] == ["out:A", "reply:1", "narration:1"]
    assert page.next_before_seq == 4
    older = store.read_page(conn, before_seq=page.next_before_seq, limit=3)
    assert [i.item_id for i in older.items] == ["call:A", "call:B", "out:B"]
    assert older.next_before_seq is None
    fwd = store.read_page(conn, after_seq=2, limit=2)
    assert [i.item_id for i in fwd.items] == ["out:B", "out:A"]
    assert fwd.next_after_seq == 4
    tiny = store.read_page(conn, limit=6, max_bytes=1)
    assert [i.item_id for i in tiny.items] == ["narration:1"]
    assert tiny.next_before_seq == 6
    with pytest.raises(ValueError, match="mutually exclusive"):
        store.read_page(conn, before_seq=2, after_seq=1)
    conn.close()


def test_changes_latest_assistant_and_seen_seq() -> None:
    conn = _open_v4_db()
    store = TimelineStoreV4()
    _seed_parallel_turn(conn, store)
    changes = store.read_changes_since(conn, 4)
    assert [i.item_id for i in changes.items] == ["reply:1", "narration:1"]
    assert changes.resync_reason is None
    assert store.read_changes_since(conn, 99).resync_reason == "cursor_ahead"
    assert store.read_changes_since(conn, 0, max_rows=3).resync_reason == "cursor_behind"
    latest_public = store.latest_assistant_message(conn, user_facing_only=True)
    latest_any = store.latest_assistant_message(conn, user_facing_only=False)
    assert latest_public is not None and latest_public.item_id == "reply:1"
    assert latest_any is not None and latest_any.item_id == "narration:1"
    conn.execute("BEGIN")
    store.update_seen_seq(conn, 5)
    store.update_seen_seq(conn, 3)
    conn.execute("COMMIT")
    assert conn.execute("SELECT seen_seq FROM publication_read_state").fetchone()[0] == 5
    with pytest.raises(ValueError, match=r"1\.\.head_seq"):
        conn.execute("BEGIN")
        store.update_seen_seq(conn, 99)
    conn.execute("ROLLBACK")
    conn.close()
