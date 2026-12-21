"""Regression tests for Timeline v4 migration deduplication and read-state remapping."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Literal

from base.api_contracts.conversation.timeline_v4 import (
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemStatus,
)
from meiva_meta_harness.domain.timeline.v4_migration import migrate_agent_db
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.domain.timeline.visibility import evaluate_assistant_visibility

_AGENT = "0190a000-0000-799d-8aa8-15807171a074"

_MINIMAL_V3_DDL = """
CREATE TABLE host_authority (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    cluster_id TEXT NOT NULL,
    agent TEXT NOT NULL
) STRICT;
CREATE TABLE host_prior_chat_messages (
    agent TEXT NOT NULL,
    position INTEGER NOT NULL,
    id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (agent, position)
) STRICT;
CREATE TABLE host_inbox (
    id INTEGER PRIMARY KEY,
    inbox_operation_id TEXT NOT NULL UNIQUE,
    principal TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    payload_json TEXT,
    delivery TEXT NOT NULL
) STRICT;
CREATE TABLE host_inbox_received (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox(id) ON DELETE CASCADE,
    received_at TEXT NOT NULL
) STRICT;
CREATE TABLE host_client_inbox_ack (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox(id) ON DELETE CASCADE
) STRICT;
CREATE TABLE agent_publications (
    id INTEGER PRIMARY KEY,
    source_key TEXT NOT NULL UNIQUE,
    runtime_source_key BLOB,
    mode TEXT NOT NULL,
    content TEXT,
    suggestions TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
) STRICT;
CREATE TABLE agent_timeline_row (
    seq INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    inbox_id INTEGER,
    publication_id INTEGER
) STRICT;
CREATE TABLE publication_read_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    seen_seq INTEGER NOT NULL CHECK (seen_seq >= 0),
    manual_generation INTEGER NOT NULL DEFAULT 0 CHECK (manual_generation >= 0),
    manual_unread INTEGER NOT NULL DEFAULT 0 CHECK (
        manual_unread = 0 OR (manual_unread = 1 AND manual_generation > 0)
    )
) STRICT;
CREATE TABLE host_projected_turns (
    turn_key TEXT PRIMARY KEY,
    origin TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT NOT NULL,
    publication_id INTEGER,
    failure_reason TEXT,
    failure_detail TEXT,
    started_at TEXT,
    ended_at TEXT,
    projection_version INTEGER NOT NULL
) STRICT;
CREATE TABLE host_projected_turn_inputs (
    inbox_id INTEGER NOT NULL,
    turn_key TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    PRIMARY KEY (inbox_id, turn_key)
) STRICT;
CREATE TABLE host_projected_work_steps (
    turn_key TEXT NOT NULL,
    item_id TEXT NOT NULL,
    item_json TEXT NOT NULL,
    ordinal INTEGER
) STRICT;
CREATE TABLE host_projection_gaps (
    gap_key TEXT PRIMARY KEY,
    harness TEXT NOT NULL,
    session_id TEXT,
    source_ref TEXT NOT NULL,
    detail TEXT NOT NULL,
    observed_at TEXT NOT NULL
) STRICT;
CREATE TABLE host_bridge_projection (
    binding_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    provider_turn_id TEXT NOT NULL,
    provider_item_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (binding_id, generation, provider_turn_id, provider_item_id)
) STRICT;
CREATE TABLE host_bridge_projection_epoch (
    binding_id TEXT PRIMARY KEY,
    generation INTEGER NOT NULL
) STRICT;
"""


def _open_sqlite(
    target: str,
    *,
    uri: bool = False,
    isolation_level: Literal["DEFERRED", "IMMEDIATE", "EXCLUSIVE"] | None = "DEFERRED",
) -> sqlite3.Connection:
    return sqlite3.connect(target, uri=uri, isolation_level=isolation_level)


def _create_base_v3(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.executescript(_MINIMAL_V3_DDL)
    conn.execute("PRAGMA user_version = 3")
    conn.execute(
        "INSERT INTO host_authority (singleton, cluster_id, agent) VALUES (1, 'c1', ?)",
        (_AGENT,),
    )
    return conn


def _read_seen_seq(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT seen_seq FROM publication_read_state WHERE singleton = 1").fetchone()
    return int(row[0]) if row is not None else 0


def _seed_dedup_pub_db(db_path: Path, turn_key: str, source_key: str) -> None:
    conn = _create_base_v3(db_path)
    conn.execute("INSERT INTO host_inbox VALUES (1, 'op1', 'user', 'chat', 'hi', NULL, 'steer')")
    conn.execute("INSERT INTO host_inbox_received VALUES (1, '2026-12-20T10:00:00+00:00')")
    conn.execute("INSERT INTO agent_timeline_row VALUES (1, 'inbox', 1, NULL)")
    conn.execute(
        "INSERT INTO agent_publications VALUES (1, ?, NULL, 'prefix', NULL, '[]', '2026-12-20T10:00:05+00:00')",
        (source_key,),
    )
    conn.execute("INSERT INTO agent_timeline_row VALUES (2, 'reply', NULL, 1)")
    conn.execute(
        "INSERT INTO host_projected_turns VALUES (?, 'input', 'completed', ?, 1, NULL, NULL, '2026-12-20T10:00:01+00:00', '2026-12-20T10:00:05+00:00', 2)",
        (
            turn_key,
            json.dumps({"harness": "codex", "session_id": "sess-1", "provider_turn_id": "turn-1"}),
        ),
    )
    conn.execute("INSERT INTO host_projected_turn_inputs VALUES (1, ?, 0)", (turn_key,))
    conn.execute(
        "INSERT INTO host_projected_work_steps VALUES (?, 'agent_chat:preamble', ?, 0)",
        (
            turn_key,
            json.dumps(
                {"item_id": "agent_chat:preamble", "kind": "agent_chat", "payload": "Checking..."}
            ),
        ),
    )
    conn.execute(
        "INSERT INTO host_projected_work_steps VALUES (?, 'agent_chat:final', ?, 1)",
        (
            turn_key,
            json.dumps(
                {
                    "item_id": "agent_chat:final",
                    "kind": "agent_chat",
                    "payload": "Final Codex reply",
                }
            ),
        ),
    )
    conn.commit()
    conn.close()


def test_projected_turn_reply_deduplicates_null_pub_with_final_agent_chat(tmp_path: Path) -> None:
    db_path = tmp_path / "dedup.db"
    turn_key = "codex:sess-1:turn-1"
    source_key = f"meiva.projected-turn-reply.v1:{turn_key}"
    _seed_dedup_pub_db(db_path, turn_key, source_key)

    res = migrate_agent_db(db_path, open_db=_open_sqlite, apply=True, keep_backup=False)
    assert res.status == "applied"
    assert res.counts.deduped_reply_steps == 1
    assert res.counts.unavailable_publications == 0

    conn = sqlite3.connect(str(db_path))
    items = TimelineStoreV4().read_page(conn, limit=50).items
    pub_id = f"pub:{source_key}"
    pub_item = next(item for item in items if item.item_id == pub_id)
    assert pub_item.body_state is TimelineBodyState.AVAILABLE
    assert pub_item.status is TimelineItemStatus.COMPLETED
    assert pub_item.payload == "Final Codex reply"
    assert evaluate_assistant_visibility(pub_item).user_facing is True
    assert (pub_item.meta.session_id, pub_item.meta.provider_turn_id) == ("sess-1", "turn-1")
    assert [it.payload for it in items if it.payload == "Final Codex reply"] == [
        "Final Codex reply"
    ]
    assert any(it.payload == "Checking..." for it in items)
    reply_ptr = conn.execute(
        "SELECT reply_item_id FROM host_projected_turns WHERE turn_key = ?", (turn_key,)
    ).fetchone()
    assert reply_ptr == (pub_id,)
    conn.close()


def test_unresolvable_null_pub_remains_unavailable(tmp_path: Path) -> None:
    db_path = tmp_path / "missing_pub.db"
    conn = _create_base_v3(db_path)
    source_key = "meiva.legacy-missing.reply.v1:missing"
    conn.execute(
        "INSERT INTO agent_publications VALUES (1, ?, NULL, 'naive', NULL, '[]', '2026-12-20T10:01:00+00:00')",
        (source_key,),
    )
    conn.execute("INSERT INTO agent_timeline_row VALUES (1, 'reply', NULL, 1)")
    conn.commit()
    conn.close()

    res = migrate_agent_db(db_path, open_db=_open_sqlite, apply=True, keep_backup=False)
    assert res.counts.unavailable_publications == 1
    conn = sqlite3.connect(str(db_path))
    missing = TimelineStoreV4().read_page(conn, limit=50).items[0]
    conn.close()
    assert missing.item_id == f"pub:{source_key}"
    assert missing.body_state is TimelineBodyState.UNAVAILABLE
    assert missing.status is TimelineItemStatus.FAILED


def test_orphan_projected_pub_deduplicates_when_steps_emit_first(tmp_path: Path) -> None:
    db_path = tmp_path / "orphan_pub.db"
    conn = _create_base_v3(db_path)
    turn_key = "claude_code:sess-o:turn-o"
    source_key = f"meiva.projected-turn-reply.v1:{turn_key}"
    conn.execute("INSERT INTO host_inbox VALUES (1, 'op1', 'user', 'chat', 'go', NULL, 'steer')")
    conn.execute("INSERT INTO host_inbox_received VALUES (1, '2026-12-20T10:00:00+00:00')")
    conn.execute("INSERT INTO agent_timeline_row VALUES (1, 'inbox', 1, NULL)")
    # Publication is omitted from agent_timeline_row so _emit_orphans_and_gaps visits it after turn steps.
    conn.execute(
        "INSERT INTO agent_publications VALUES (1, ?, NULL, 'prefix', NULL, '[]', '2026-12-20T10:00:05+00:00')",
        (source_key,),
    )
    conn.execute(
        "INSERT INTO host_projected_turns VALUES (?, 'input', 'completed', ?, 1, NULL, NULL, '2026-12-20T10:00:01+00:00', '2026-12-20T10:00:05+00:00', 2)",
        (
            turn_key,
            json.dumps(
                {"harness": "claude_code", "session_id": "sess-o", "provider_turn_id": "turn-o"}
            ),
        ),
    )
    conn.execute("INSERT INTO host_projected_turn_inputs VALUES (1, ?, 0)", (turn_key,))
    conn.execute(
        "INSERT INTO host_projected_work_steps VALUES (?, 'agent_chat:1', ?, 0)",
        (
            turn_key,
            json.dumps(
                {"item_id": "agent_chat:1", "kind": "agent_chat", "payload": "Orphan reply"}
            ),
        ),
    )
    conn.commit()
    conn.close()

    res = migrate_agent_db(db_path, open_db=_open_sqlite, apply=True, keep_backup=False)
    assert res.counts.unavailable_publications == 0
    assert res.counts.deduped_reply_steps == 1
    conn = sqlite3.connect(str(db_path))
    items = TimelineStoreV4().read_page(conn, limit=50).items
    conn.close()
    assert [it.payload for it in items if it.kind is TimelineItemKind.ASSISTANT_MESSAGE] == [
        "Orphan reply"
    ]
    assert all(it.body_state is TimelineBodyState.AVAILABLE for it in items)


def test_fully_read_v3_advances_seen_seq_past_unexpanded_historical_steps(tmp_path: Path) -> None:
    db_path = tmp_path / "read_ok.db"
    conn = _create_base_v3(db_path)
    conn.execute(
        "INSERT INTO agent_publications VALUES (1, 'pub-1', NULL, 'prefix', 'latest', '[]', '2026-12-20T10:00:00+00:00')"
    )
    conn.execute("INSERT INTO agent_timeline_row VALUES (1, 'reply', NULL, 1)")
    conn.execute("INSERT INTO publication_read_state (singleton, seen_seq) VALUES (1, 1)")
    # Older unexpanded turn appended by _emit_orphans_and_gaps after seq 1.
    conn.execute(
        "INSERT INTO host_projected_turns VALUES ('claude_code:s:old', 'harness', 'completed', ?, NULL, NULL, NULL, '2026-11-20T03:00:00+00:00', '2026-11-20T03:01:00+00:00', 2)",
        (json.dumps({"harness": "claude_code", "session_id": "s", "provider_turn_id": "old"}),),
    )
    conn.execute(
        "INSERT INTO host_projected_work_steps VALUES ('claude_code:s:old', 'agent_chat:old', ?, 0)",
        (
            json.dumps(
                {"item_id": "agent_chat:old", "kind": "agent_chat", "payload": "old history"}
            ),
        ),
    )
    conn.commit()
    conn.close()

    res = migrate_agent_db(db_path, open_db=_open_sqlite, apply=True, keep_backup=False)
    assert res.status == "applied"
    conn = sqlite3.connect(str(db_path))
    items = TimelineStoreV4().read_page(conn, limit=50).items
    seen = _read_seen_seq(conn)
    latest_uf = TimelineStoreV4().latest_assistant_message_seq(conn, user_facing_only=True)
    conn.close()
    # Unexpanded Nov 20 turn is interleaved chronologically before the Dec 20 reply.
    assert [it.payload for it in items] == ["old history", "latest"]
    assert latest_uf == 2
    assert seen == latest_uf


def test_ancient_gap_is_interleaved_before_newer_reply(tmp_path: Path) -> None:
    db_path = tmp_path / "gap_order.db"
    conn = _create_base_v3(db_path)
    conn.execute(
        "INSERT INTO agent_publications VALUES (1, 'pub-new', NULL, 'prefix', 'new reply', '[]', '2026-12-21T07:00:00+00:00')"
    )
    conn.execute("INSERT INTO agent_timeline_row VALUES (1, 'reply', NULL, 1)")
    conn.execute(
        "INSERT INTO host_projection_gaps VALUES ('g1', 'antigravity', 's1', 'r1', 'old gap', '2026-12-04T10:23:43+00:00')"
    )
    conn.commit()
    conn.close()

    res = migrate_agent_db(db_path, open_db=_open_sqlite, apply=True, keep_backup=False)
    assert res.status == "applied"
    conn = sqlite3.connect(str(db_path))
    items = TimelineStoreV4().read_page(conn, limit=50).items
    conn.close()
    assert [it.payload for it in items] == ["old gap", "new reply"]


def test_empty_v3_publications_advances_seen_seq_past_migrated_priors(tmp_path: Path) -> None:
    db_path = tmp_path / "priors_only.db"
    conn = _create_base_v3(db_path)
    conn.execute(
        "INSERT INTO host_prior_chat_messages VALUES (?, 1, 'p1', 'assistant', 'historical reply', '2026-09-01T10:00:00+00:00')",
        (_AGENT,),
    )
    conn.commit()
    conn.close()

    res = migrate_agent_db(db_path, open_db=_open_sqlite, apply=True, keep_backup=False)
    assert res.status == "applied"
    conn = sqlite3.connect(str(db_path))
    seen = _read_seen_seq(conn)
    latest_uf = TimelineStoreV4().latest_assistant_message_seq(conn, user_facing_only=True)
    conn.close()
    assert latest_uf == 1
    assert seen == 1


def test_unread_and_manual_unread_v3_states_are_preserved(tmp_path: Path) -> None:
    unread_db = tmp_path / "unread.db"
    conn = _create_base_v3(unread_db)
    conn.execute(
        "INSERT INTO agent_publications VALUES (1, 'pub-1', NULL, 'prefix', 'read', '[]', '2026-12-20T10:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO agent_publications VALUES (2, 'pub-2', NULL, 'prefix', 'unread', '[]', '2026-12-20T10:01:00+00:00')"
    )
    conn.execute("INSERT INTO agent_timeline_row VALUES (1, 'reply', NULL, 1)")
    conn.execute("INSERT INTO agent_timeline_row VALUES (2, 'reply', NULL, 2)")
    conn.execute("INSERT INTO publication_read_state (singleton, seen_seq) VALUES (1, 1)")
    conn.commit()
    conn.close()
    _ = migrate_agent_db(unread_db, open_db=_open_sqlite, apply=True, keep_backup=False)
    conn = sqlite3.connect(str(unread_db))
    assert _read_seen_seq(conn) == 1
    assert TimelineStoreV4().latest_assistant_message_seq(conn, user_facing_only=True) == 2
    conn.close()

    manual_db = tmp_path / "manual.db"
    conn = _create_base_v3(manual_db)
    conn.execute(
        "INSERT INTO agent_publications VALUES (1, 'pub-1', NULL, 'prefix', 'read', '[]', '2026-12-20T10:00:00+00:00')"
    )
    conn.execute("INSERT INTO agent_timeline_row VALUES (1, 'reply', NULL, 1)")
    conn.execute(
        "INSERT INTO publication_read_state (singleton, seen_seq, manual_generation, manual_unread) "
        "VALUES (1, 1, 1, 1)"
    )
    conn.commit()
    conn.close()
    _ = migrate_agent_db(manual_db, open_db=_open_sqlite, apply=True, keep_backup=False)
    conn = sqlite3.connect(str(manual_db))
    row = conn.execute(
        "SELECT seen_seq, manual_unread FROM publication_read_state WHERE singleton = 1"
    ).fetchone()
    conn.close()
    assert row == (1, 1)
