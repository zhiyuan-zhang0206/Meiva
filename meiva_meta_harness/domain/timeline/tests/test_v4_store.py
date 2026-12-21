from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import (
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
)
from base.db.sqlite.schema import SqliteSchema
from meiva_meta_harness.domain.timeline.v4_store import (
    InvalidStatusTransitionError,
    ItemConflictError,
    TimelineItemWrite,
    TimelineStoreV4,
)
from meiva_meta_harness.domain.timeline.visibility import evaluate_assistant_visibility
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.timeline_v4 import (
    HOST_PROJECTED_TURNS_V4_DDL,
    TIMELINE_V4_TABLES_DDL,
    TIMELINE_V4_VERSION,
    upgrade_timeline_v4_to_v5,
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
    assert latest_public.payload == "MEIVA_DISPLAY_TO_USER\ndone!"
    assert evaluate_assistant_visibility(latest_public).display_text == "done!"
    assert latest_any is not None and latest_any.item_id == "narration:1"
    assert latest_any.payload == "MEIVA_HIDE_FROM_USER\ninternal closing"
    conn.execute("BEGIN")
    store.update_seen_seq(conn, 5)
    store.update_seen_seq(conn, 3)
    conn.execute("COMMIT")
    assert conn.execute("SELECT seen_seq FROM publication_read_state").fetchone()[0] == 5
    with pytest.raises(ValueError, match=r"1\.\.head_seq"):
        conn.execute("BEGIN")
        store.update_seen_seq(conn, 99)
    conn.execute("ROLLBACK")


def test_v4_to_v5_upgrade_preserves_historical_visibility_and_drops_column(tmp_path: Path) -> None:
    db_path = tmp_path / "agent_v4.db"
    v4_ddl = AGENT_DB.ddl.replace(
        "show_timestamp INTEGER NOT NULL DEFAULT 1 CHECK (show_timestamp IN (0, 1)),",
        "user_facing INTEGER NOT NULL CHECK (user_facing IN (0, 1)),\n"
        "    show_timestamp INTEGER NOT NULL DEFAULT 1 CHECK (show_timestamp IN (0, 1)),",
    ).replace(
        "CREATE INDEX idx_timeline_items_active",
        "CREATE INDEX idx_timeline_items_user_facing_seq\n"
        "    ON timeline_items (seq) WHERE user_facing = 1;\n\n"
        "CREATE INDEX idx_timeline_items_active",
    )
    v4_schema = SqliteSchema(version=TIMELINE_V4_VERSION, ddl=v4_ddl)
    v4_schema.ensure(db_path, darwin=False, timeout_s=0)
    with v4_schema.write(db_path, darwin=False, timeout_s=0) as conn:
        conn.executemany(
            "INSERT INTO timeline_items "
            "(seq, rev, item_id, kind, status, source, user_facing, show_timestamp, payload, "
            "body_state, meta_json) VALUES (?, ?, ?, 'assistant_message', 'completed', ?, ?, 1, ?, 'available', ?)",
            [
                (
                    1,
                    1,
                    "pub:stripped",
                    None,
                    1,
                    "Historical stripped reply",
                    '{"reply_mode":"prefix"}',
                ),
                (2, 2, "turn:t1:hidden", None, 0, "Historical hidden note", "{}"),
                (3, 3, "br:b1:t1:i1", None, 1, "MEIVA_HIDE_FROM_USER\nBridge verbatim", "{}"),
                (4, 4, "h10.0", "native", 0, "MEIVA_DISPLAY_TO_USER\nNative private", "{}"),
                (
                    5,
                    5,
                    "prior:p1",
                    None,
                    1,
                    "Historical prior reply",
                    '{"legacy_ref":"host-prior:a:p1"}',
                ),
            ],
        )
        conn.execute("INSERT INTO timeline_meta (singleton, rev) VALUES (1, 5)")

    AGENT_DB.ensure(db_path, darwin=False, timeout_s=0)
    # Re-running the upgrade helper is idempotent.
    with AGENT_DB.write(db_path, darwin=False, timeout_s=0) as conn:
        upgrade_timeline_v4_to_v5(conn)

    with AGENT_DB.read(db_path, timeout_s=0) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (5,)
        cols = [row[1] for row in conn.execute("PRAGMA table_info(timeline_items)").fetchall()]
        assert "user_facing" not in cols
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'index'"
            ).fetchall()
        }
        assert "idx_timeline_items_user_facing_seq" not in indexes
        items = TimelineStoreV4().read_page(conn, limit=10).items

    assert [(item.item_id, item.meta.reply_mode) for item in items] == [
        ("pub:stripped", "naive"),
        ("turn:t1:hidden", "prefix"),
        ("br:b1:t1:i1", "bridge"),
        ("h10.0", None),
        ("prior:p1", "naive"),
    ]
    assert [
        (
            evaluate_assistant_visibility(item).user_facing,
            evaluate_assistant_visibility(item).display_text,
        )
        for item in items
    ] == [
        (True, "Historical stripped reply"),
        (False, "Historical hidden note"),
        (True, "MEIVA_HIDE_FROM_USER\nBridge verbatim"),
        (False, "MEIVA_DISPLAY_TO_USER\nNative private"),
        (True, "Historical prior reply"),
    ]
    conn.close()
