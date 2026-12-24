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
from meiva_meta_harness.domain.timeline.visibility import evaluate_assistant_visibility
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
        CREATE TABLE user_chat_visibility (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            hidden INTEGER NOT NULL CHECK (hidden IN (0, 1))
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
            payload="cmd A",
            meta=TimelineItemMeta(tool_name="Bash", tool_use_id="uA"),
        ),
        TimelineItemWrite(
            item_id="call:B",
            turn_id="t1",
            kind=TimelineItemKind.TOOL_CALL,
            status=TimelineItemStatus.COMPLETED,
            payload="cmd B",
            meta=TimelineItemMeta(tool_name="Bash", tool_use_id="uB"),
        ),
        TimelineItemWrite(
            item_id="out:B",
            turn_id="t1",
            parent_item_id="call:B",
            kind=TimelineItemKind.TOOL_CALL_OUTPUT,
            status=TimelineItemStatus.COMPLETED,
            payload="res B",
            meta=TimelineItemMeta(tool_use_id="uB"),
        ),
        TimelineItemWrite(
            item_id="out:A",
            turn_id="t1",
            parent_item_id="call:A",
            kind=TimelineItemKind.TOOL_CALL_OUTPUT,
            status=TimelineItemStatus.COMPLETED,
            payload="res A",
            meta=TimelineItemMeta(tool_use_id="uA"),
        ),
        TimelineItemWrite(
            item_id="reply:1",
            turn_id="t1",
            kind=TimelineItemKind.ASSISTANT_MESSAGE,
            status=TimelineItemStatus.COMPLETED,
            payload="MEIVA_DISPLAY_TO_USER\ndone!",
            meta=TimelineItemMeta(harness=Harness.CODEX, reply_mode="prefix"),
        ),
        TimelineItemWrite(
            item_id="narration:1",
            turn_id="t1",
            kind=TimelineItemKind.ASSISTANT_MESSAGE,
            status=TimelineItemStatus.COMPLETED,
            payload="MEIVA_HIDE_FROM_USER\ninternal closing",
            body_state=TimelineBodyState.AVAILABLE,
            meta=TimelineItemMeta(reply_mode="prefix"),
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
        "INSERT INTO timeline_items (rev, item_id, kind, status, payload) "
        "VALUES (1, 'bad1', 'system_prompt', 'completed', 'x')",
        "INSERT INTO timeline_items (rev, item_id, kind, status, payload) "
        "VALUES (1, 'bad2', 'compact_request', 'completed', 'x')",
        "INSERT INTO timeline_items (rev, item_id, kind, status, note_type, payload) "
        "VALUES (1, 'bad3', 'tool_call', 'completed', 'attach', 'x')",
        "INSERT INTO timeline_items (rev, item_id, kind, status, note_harness, payload) "
        "VALUES (1, 'bad4', 'system_note', 'completed', 'codex', 'x')",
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


def test_changes_and_latest_assistant() -> None:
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
    assert latest_public.payload == "MEIVA_DISPLAY_TO_USER\ndone!"
    assert evaluate_assistant_visibility(latest_public).display_text == "done!"
    assert latest_any is not None and latest_any.item_id == "narration:1"
    assert latest_any.payload == "MEIVA_HIDE_FROM_USER\ninternal closing"


def test_promote_to_tail_updates_seq_rev_and_changes_since() -> None:
    conn = _open_v4_db()
    store = TimelineStoreV4()
    _ = conn.execute("BEGIN")
    _ = conn.execute("INSERT INTO host_inbox (id) VALUES (10), (11)")
    user_meta = TimelineItemMeta(provider_turn_id="p1")
    pending = store.append_item(
        conn,
        TimelineItemWrite(
            item_id="inbox:10",
            kind=TimelineItemKind.USER_MESSAGE,
            status=TimelineItemStatus.PENDING,
            source="user",
            payload="follow up",
            created_at="2026-12-21T00:00:01Z",
            inbox_id=10,
            meta=user_meta,
        ),
    )
    work1 = store.append_item(
        conn,
        TimelineItemWrite(
            item_id="work:1",
            kind=TimelineItemKind.REASONING,
            status=TimelineItemStatus.COMPLETED,
            payload="thinking",
        ),
    )
    reply1 = store.append_item(
        conn,
        TimelineItemWrite(
            item_id="reply:1",
            kind=TimelineItemKind.ASSISTANT_MESSAGE,
            status=TimelineItemStatus.COMPLETED,
            payload="turn 1 done",
        ),
    )
    assert [int(pending.seq), int(work1.seq), int(reply1.seq)] == [1, 2, 3]
    rev_before = int(reply1.rev)

    promoted = store.upsert_item(
        conn,
        TimelineItemWrite(
            item_id="inbox:10",
            kind=TimelineItemKind.USER_MESSAGE,
            status=TimelineItemStatus.COMPLETED,
            source="user",
            payload="follow up",
            created_at="2026-12-21T00:00:01Z",
            inbox_id=10,
            source_key="br:turn2:item0",
            meta=user_meta,
        ),
        promote_to_tail=True,
    )
    assert promoted.seq == "4"
    assert int(promoted.rev) == rev_before + 1
    assert (
        promoted.item_id,
        promoted.payload,
        promoted.inbox_id,
        promoted.created_at,
        promoted.meta,
    ) == ("inbox:10", "follow up", 10, "2026-12-21T00:00:01Z", user_meta)

    # Already at tail: promote_to_tail must not needlessly allocate a new seq or rev.
    idempotent = store.upsert_item(
        conn,
        TimelineItemWrite(
            item_id="inbox:10",
            kind=TimelineItemKind.USER_MESSAGE,
            status=TimelineItemStatus.COMPLETED,
            source="user",
            payload="follow up",
            created_at="2026-12-21T00:00:01Z",
            inbox_id=10,
            source_key="br:turn2:item0",
            meta=user_meta,
        ),
        promote_to_tail=True,
    )
    assert (idempotent.seq, idempotent.rev) == (promoted.seq, promoted.rev)

    # Next append must strictly follow the promoted seq (sqlite_sequence advanced).
    work2 = store.append_item(
        conn,
        TimelineItemWrite(
            item_id="work:2",
            kind=TimelineItemKind.REASONING,
            status=TimelineItemStatus.COMPLETED,
            payload="turn 2 thinking",
        ),
    )
    assert work2.seq == "5"

    # Identical payload still moves to tail when seq < head_seq.
    re_promoted = store.upsert_item(
        conn,
        TimelineItemWrite(
            item_id="inbox:10",
            kind=TimelineItemKind.USER_MESSAGE,
            status=TimelineItemStatus.COMPLETED,
            source="user",
            payload="follow up",
            created_at="2026-12-21T00:00:01Z",
            inbox_id=10,
            source_key="br:turn2:item0",
            meta=user_meta,
        ),
        promote_to_tail=True,
    )
    assert re_promoted.seq == "6"
    assert int(re_promoted.rev) > int(work2.rev)
    assert [i.item_id for i in store.read_page(conn, limit=20).items] == [
        "work:1",
        "reply:1",
        "work:2",
        "inbox:10",
    ]
    changes = store.read_changes_since(conn, rev_before)
    assert [(i.item_id, i.seq) for i in changes.items] == [
        ("work:2", "5"),
        ("inbox:10", "6"),
    ]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    _ = conn.execute("COMMIT")
    conn.close()


def test_mark_inbox_completed_promote_to_tail_once() -> None:
    conn = _open_v4_db()
    store = TimelineStoreV4()
    _ = conn.execute("BEGIN")
    _ = conn.execute("INSERT INTO host_inbox (id) VALUES (11)")
    pending = store.append_item(
        conn,
        TimelineItemWrite(
            item_id="inbox:11",
            kind=TimelineItemKind.USER_MESSAGE,
            status=TimelineItemStatus.PENDING,
            source="user",
            payload="second",
            inbox_id=11,
        ),
    )
    work = store.append_item(
        conn,
        TimelineItemWrite(
            item_id="work:1",
            kind=TimelineItemKind.REASONING,
            status=TimelineItemStatus.COMPLETED,
            payload="turn 1",
        ),
    )
    assert (pending.seq, work.seq) == ("1", "2")
    rev_before = int(work.rev)
    completed = store.mark_inbox_completed(
        conn, 11, ended_at="2026-12-21T00:00:05Z", promote_to_tail=True
    )
    assert completed is not None
    assert (completed.seq, completed.status) == ("3", TimelineItemStatus.COMPLETED)
    assert store.mark_inbox_completed(conn, 11, promote_to_tail=True) is None
    assert [i.item_id for i in store.read_page(conn, limit=20).items] == ["work:1", "inbox:11"]
    changes = store.read_changes_since(conn, rev_before)
    assert [(i.item_id, i.seq) for i in changes.items] == [("inbox:11", "3")]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    _ = conn.execute("COMMIT")
    conn.close()


def test_promote_to_tail_ignores_later_pending_items() -> None:
    conn = _open_v4_db()
    store = TimelineStoreV4()
    _ = conn.execute("BEGIN")
    _ = conn.execute("INSERT INTO host_inbox (id) VALUES (1), (2)")
    first = store.append_item(
        conn,
        TimelineItemWrite(
            item_id="inbox:1",
            kind=TimelineItemKind.USER_MESSAGE,
            status=TimelineItemStatus.PENDING,
            source="user",
            payload="first",
            inbox_id=1,
        ),
    )
    second = store.append_item(
        conn,
        TimelineItemWrite(
            item_id="inbox:2",
            kind=TimelineItemKind.USER_MESSAGE,
            status=TimelineItemStatus.PENDING,
            source="user",
            payload="second",
            inbox_id=2,
        ),
    )
    completed = store.mark_inbox_completed(conn, 1, promote_to_tail=True)
    assert completed is not None
    assert (completed.seq, second.seq) == (first.seq, "2")
    assert [(i.inbox_id, i.status.value) for i in store.read_page(conn, limit=10).items] == [
        (1, "completed"),
        (2, "pending"),
    ]
    _ = conn.execute("COMMIT")
    conn.close()


def test_recent_conversation_is_the_delivered_dialogue_newest_first() -> None:
    conn = _open_v4_db()
    store = TimelineStoreV4()
    _ = conn.execute("INSERT INTO host_inbox (id) VALUES (1), (2), (3), (4)")
    completed, note = TimelineItemStatus.COMPLETED, TimelineItemKind.SYSTEM_NOTE
    _ = conn.execute("BEGIN")
    for item in (
        TimelineItemWrite("ask", TimelineItemKind.USER_MESSAGE, completed, "ask", inbox_id=1),
        TimelineItemWrite("peer", note, completed, "peer", note_type="peer_message"),
        TimelineItemWrite("fire", note, completed, "fire", note_type="scheduled_wake", inbox_id=2),
        TimelineItemWrite("notice", note, completed, "notice", note_type="harness_notice"),
        TimelineItemWrite("call", TimelineItemKind.TOOL_CALL, completed, "call"),
        TimelineItemWrite("reply", TimelineItemKind.ASSISTANT_MESSAGE, completed, "reply"),
        TimelineItemWrite("this", TimelineItemKind.USER_MESSAGE, completed, "this", inbox_id=3),
        TimelineItemWrite(
            "queued",
            TimelineItemKind.USER_MESSAGE,
            TimelineItemStatus.PENDING,
            "queued",
            inbox_id=4,
        ),
    ):
        _ = store.append_item(conn, item)
    recent = store.recent_conversation(conn, limit=10, exclude_inbox=[3])
    assert [item.payload for item in recent] == ["reply", "fire", "peer", "ask"]
    assert [item.payload for item in store.recent_conversation(conn, limit=2)] == ["this", "reply"]
    _ = conn.execute("COMMIT")
    conn.close()


def test_a_row_that_cannot_be_read_is_left_out_of_the_conversation() -> None:
    conn, store = _open_v4_db(), TimelineStoreV4()
    _ = conn.execute("BEGIN")
    for name in ("first", "second"):
        reply = TimelineItemWrite(
            name, TimelineItemKind.ASSISTANT_MESSAGE, TimelineItemStatus.COMPLETED, name
        )
        _ = store.append_item(conn, reply)
    _ = conn.execute(
        """UPDATE timeline_items SET meta_json = '{"reply_mode": "unknown"}' """
        "WHERE item_id = 'second'"
    )
    assert [item.payload for item in store.recent_conversation(conn, limit=5)] == ["first"]
    latest = store.latest_assistant_message(conn, user_facing_only=False)
    assert latest is not None and latest.payload == "first"
    _ = conn.execute("COMMIT")
    conn.close()


def test_move_before_shifts_the_rows_in_between_and_what_was_seen() -> None:
    conn, store = _open_v4_db(), TimelineStoreV4()
    conn.execute("BEGIN")
    for name in ("before", "call", "reply", "next prompt", "said", "after"):
        _ = store.append_item(
            conn,
            TimelineItemWrite(
                item_id=name,
                kind=TimelineItemKind.TOOL_CALL,
                status=TimelineItemStatus.COMPLETED,
                payload=name,
            ),
        )
    conn.execute("INSERT INTO publication_read_state (singleton, seen_seq) VALUES (1, 3)")
    rows = {item.item_id: item for item in store.read_page(conn, limit=10).items}

    store.move_before(conn, "said", "call")

    moved = store.read_page(conn, limit=10).items
    order = ["before", "said", "call", "reply", "next prompt", "after"]
    assert [(item.item_id, item.seq) for item in moved] == [
        (name, str(seq)) for seq, name in enumerate(order, 1)
    ]
    # An open page learns of every row that has a new place.
    assert {item.item_id for item in moved if item.rev != rows[item.item_id].rev} == set(order[1:5])
    assert conn.execute("SELECT seen_seq FROM publication_read_state").fetchone() == (4,)

    store.move_before(conn, "said", "reply")
    assert store.read_page(conn, limit=10).items == moved


@pytest.mark.parametrize(("seen", "seen_after"), [(1, 1), (2, 5), (3, 6)])
def test_rows_written_into_room_before_a_row_are_as_seen_as_that_row(
    seen: int, seen_after: int
) -> None:
    conn, store = _open_v4_db(), TimelineStoreV4()

    def said(name: str) -> TimelineItemWrite:
        kind = TimelineItemKind.ASSISTANT_MESSAGE
        return TimelineItemWrite(name, kind, TimelineItemStatus.COMPLETED, name)

    conn.execute("BEGIN")
    for name in ("before", "later", "last"):
        _ = store.append_item(conn, said(name))
    conn.execute("INSERT INTO publication_read_state (singleton, seen_seq) VALUES (1, ?)", (seen,))
    _, head_rev = store.head_cursor(conn)

    place = store.make_room(conn, 2, 3)
    for name in ("one", "two"):
        _ = store.upsert_item(conn, said(name), before_seq=place)

    rows = store.read_page(conn, limit=10).items
    assert [(item.item_id, item.seq) for item in rows] == [
        ("before", "1"),
        ("one", "2"),
        ("two", "3"),
        ("later", "5"),
        ("last", "6"),
    ]
    assert conn.execute("SELECT seen_seq FROM publication_read_state").fetchone() == (seen_after,)
    # An open page learns of every row that has a new place, and no two changes share a revision.
    changed = store.read_changes_since(conn, head_rev)
    assert [item.item_id for item in changed.items] == ["later", "last", "one", "two"]
    assert len({item.rev for item in rows}) == len(rows)
    _ = store.append_item(conn, said("three"), before_seq=place)
    with pytest.raises(ValueError, match="No free place"):
        _ = store.append_item(conn, said("four"), before_seq=place)
    conn.close()
