from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Literal, cast

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import (
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemStatus,
)
from base.host.boundary.untyped import object_of, object_sequence
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.storage.schemas.timeline_v4 import DROPPED_V3_TIMELINE_TABLES
from scripts.migrate_timeline_v4 import MigrationError, main, migrate_agent_db
from scripts.tests.v3_agent_schema_fixture import AGENT_DB as V3_AGENT_DB

_AGENT = "0190a000-0000-7676-8f6c-bfe8916e8eae"
_PRIOR_ID = "a" * 64


def _build_rich_v3_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(V3_AGENT_DB.ddl)
    conn.execute(f"PRAGMA user_version = {V3_AGENT_DB.version}")
    conn.execute(
        "INSERT INTO host_authority (singleton, cluster_id, agent) VALUES (1, 'c1', ?)",
        (_AGENT,),
    )
    # 1. Prior chat message
    conn.execute(
        "INSERT INTO host_prior_chat_messages (agent, position, id, role, content, created_at) "
        "VALUES (?, 1, ?, 'user', 'earlier question', '2026-12-01T10:00:00+00:00')",
        (_AGENT, _PRIOR_ID),
    )
    # 2. Inbox rows: user (quoting prior), question reply, peer, quota_warning, harness_handoff,
    #    attach, missing received_at, record-free acked user msg.
    quote_payload = json.dumps(
        {
            "quote": {
                "source_item_id": f"host-prior:{_AGENT}:{_PRIOR_ID}",
                "role": "user",
                "text": "earlier",
            }
        }
    )
    inboxes = [
        (
            1,
            "op1",
            "user",
            "chat",
            "hello with quote",
            quote_payload,
            "steer",
            "2026-12-10T10:00:00+00:00",
        ),
        (2, "op2", "user", "chat", "steer follow-up", None, "steer", "2026-12-10T10:00:05+00:00"),
        (
            3,
            "op3",
            "user",
            "chat",
            "Yes",
            json.dumps({"source": "reply"}),
            "steer",
            "2026-12-10T10:01:00+00:00",
        ),
        (
            4,
            "op4",
            f"agent:{_AGENT}",
            "chat",
            "peer ping",
            None,
            "queue",
            "2026-12-10T10:02:00+00:00",
        ),
        (
            5,
            "op5",
            "system",
            "quota_warning",
            "quota low",
            None,
            "steer",
            "2026-12-10T10:03:00+00:00",
        ),
        (
            6,
            "op6",
            "system",
            "harness_handoff",
            "switched",
            None,
            "steer",
            "2026-12-10T10:04:00+00:00",
        ),
        (7, "op7", "system", "attach", "attached file", None, "steer", None),  # missing received_at
        (8, "op8", "user", "chat", "acked mcp msg", None, "queue", "2026-12-10T10:05:00+00:00"),
    ]
    for iid, op, principal, kind, content, pjson, delivery, rec_at in inboxes:
        conn.execute(
            "INSERT INTO host_inbox (id, inbox_operation_id, principal, kind, content, payload_json, delivery) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (iid, op, principal, kind, content, pjson, delivery),
        )
        if rec_at is not None:
            conn.execute(
                "INSERT INTO host_inbox_received (inbox_id, received_at) VALUES (?, ?)",
                (iid, rec_at),
            )
        conn.execute(
            "INSERT INTO agent_timeline_row (seq, kind, inbox_id, publication_id) VALUES (?, 'inbox', ?, NULL)",
            (iid, iid),
        )
    conn.execute("INSERT INTO host_client_inbox_ack (inbox_id) VALUES (8)")

    # 3. Publications: inline (9), NULL-body resolved (10), NULL-body unavailable (11).
    conn.execute(
        "INSERT INTO agent_publications (id, source_key, runtime_source_key, mode, content, suggestions, created_at) "
        "VALUES (1, 'pub-inline', NULL, 'prefix', 'inline answer', '[\"Ok\"]', '2026-12-10T10:06:00+00:00')"
    )
    conn.execute(
        "INSERT INTO agent_publications (id, source_key, runtime_source_key, mode, content, suggestions, created_at) "
        "VALUES (2, 'pub-resolved', ?, 'naive', NULL, '[]', '2026-12-10T10:07:00+00:00')",
        (b"\x01" * 32,),
    )
    conn.execute(
        "INSERT INTO agent_publications (id, source_key, runtime_source_key, mode, content, suggestions, created_at) "
        "VALUES (3, 'pub-missing', ?, 'prefix', NULL, '[]', '2026-12-10T10:08:00+00:00')",
        (b"\x02" * 32,),
    )
    for seq, rkind, pid in ((9, "publication", 1), (10, "reply", 2), (11, "reply", 3)):
        conn.execute(
            "INSERT INTO agent_timeline_row (seq, kind, inbox_id, publication_id) VALUES (?, ?, NULL, ?)",
            (seq, rkind, pid),
        )

    # 4. Projected turn (steer batch: inbox 1 and 2 share turn_key -> expand only once).
    turn_key = "codex:sess1:turn1"
    conn.execute(
        "INSERT INTO host_projected_turns "
        "(turn_key, origin, status, result_json, publication_id, started_at, ended_at, projection_version) "
        "VALUES (?, 'input', 'completed', ?, 2, '2026-12-10T10:00:01+00:00', '2026-12-10T10:00:10+00:00', 2)",
        (
            turn_key,
            json.dumps({"harness": "codex", "session_id": "sess1", "provider_turn_id": "turn1"}),
        ),
    )
    conn.execute(
        "INSERT INTO host_projected_turn_inputs (inbox_id, turn_key, ordinal) VALUES (1, ?, 0), (2, ?, 1)",
        (turn_key, turn_key),
    )
    steps = [
        (
            turn_key,
            "sys:0",
            json.dumps({"item_id": "sys:0", "kind": "system_prompt", "payload": "secret"}),
            0,
        ),
        (
            turn_key,
            "agent_reasoning:1",
            json.dumps(
                {"item_id": "agent_reasoning:1", "kind": "agent_reasoning", "payload": "thinking"}
            ),
            1,
        ),
        (
            turn_key,
            "agent_code:h1",
            json.dumps(
                {
                    "item_id": "agent_code:h1",
                    "kind": "agent_code",
                    "source": "Bash",
                    "payload": "ls",
                }
            ),
            2,
        ),
        (
            turn_key,
            "agent_code:h2",
            json.dumps(
                {
                    "item_id": "agent_code:h2",
                    "kind": "agent_code",
                    "source": "Bash",
                    "payload": "pwd",
                }
            ),
            3,
        ),
        (
            turn_key,
            "code_output:h2",
            json.dumps(
                {"item_id": "code_output:h2", "kind": "code_output", "payload": "/workspace"}
            ),
            4,
        ),
        (
            turn_key,
            "code_output:h1",
            json.dumps({"item_id": "code_output:h1", "kind": "code_output", "payload": "a.py"}),
            None,
        ),
        (
            turn_key,
            "system_marker:1",
            json.dumps({"item_id": "system_marker:1", "kind": "system_marker", "payload": "note"}),
            6,
        ),
    ]
    conn.executemany(
        "INSERT INTO host_projected_work_steps (turn_key, item_id, item_json, ordinal) VALUES (?, ?, ?, ?)",
        steps,
    )

    # 5. Orphan tool_call_output on a separate unexpanded turn.
    conn.execute(
        "INSERT INTO host_projected_turns "
        "(turn_key, origin, status, result_json, publication_id, failure_reason, started_at, ended_at, projection_version) "
        "VALUES ('claude_code:s2:t2', 'harness', 'interrupted', '{\"harness\":\"claude_code\"}', NULL, 'interrupted', '2026-12-10T10:09:00+00:00', NULL, 2)"
    )
    conn.execute(
        "INSERT INTO host_projected_work_steps (turn_key, item_id, item_json, ordinal) VALUES (?, ?, ?, 0)",
        (
            "claude_code:s2:t2",
            "code_output:orphan",
            json.dumps(
                {"item_id": "code_output:orphan", "kind": "code_output", "payload": "stray"}
            ),
        ),
    )

    # 6. Bridge projection row + system_prompt drop.
    bridge_item = {
        "kind": "projection",
        "provider_turn_id": "bt1",
        "provider_item_id": "bi1",
        "position": 1,
        "item": {
            "item_id": "bi1",
            "kind": "agent_chat",
            "payload": "bridge reply",
            "created_at": "2026-12-10T10:06:30+00:00",
        },
    }
    bridge_sys = {
        "kind": "projection",
        "provider_turn_id": "bt1",
        "provider_item_id": "bi0",
        "position": 2,
        "item": {"item_id": "bi0", "kind": "system_prompt", "payload": "drop me"},
    }
    conn.execute(
        "INSERT INTO host_bridge_projection (binding_id, generation, provider_turn_id, provider_item_id, position, payload) "
        "VALUES (?, 1, 'bt1', 'bi1', 1, ?)",
        ("a" * 32, json.dumps(bridge_item)),
    )
    conn.execute(
        "INSERT INTO host_bridge_projection (binding_id, generation, provider_turn_id, provider_item_id, position, payload) "
        "VALUES (?, 1, 'bt1', 'bi0', 2, ?)",
        ("a" * 32, json.dumps(bridge_sys)),
    )

    # 7. Projection gap + read state.
    conn.execute(
        "INSERT INTO host_projection_gaps (gap_key, harness, session_id, source_ref, detail, observed_at) "
        "VALUES (?, 'antigravity', 'ag1', 'ref:1', 'record mismatch', '2026-12-10T10:10:00+00:00')",
        ("g" * 64,),
    )
    conn.execute("INSERT INTO publication_read_state (singleton, seen_seq) VALUES (1, 9)")
    conn.commit()
    conn.close()


def _open_sqlite(
    target: str,
    *,
    uri: bool = False,
    isolation_level: Literal["DEFERRED", "IMMEDIATE", "EXCLUSIVE"] | None = "DEFERRED",
) -> sqlite3.Connection:
    return sqlite3.connect(target, uri=uri, isolation_level=isolation_level)


def _resolve_test_reply(
    *,
    source_key: str,
    runtime_source_key: bytes | None,
    turn_key: str | None,
) -> str | None:
    _ = runtime_source_key, turn_key
    return "resolved reply text" if source_key == "pub-resolved" else None


def test_migrate_dry_run_leaves_source_untouched(tmp_path: Path) -> None:
    db_path = tmp_path / "agent.db"
    _build_rich_v3_db(db_path)
    original_bytes = db_path.read_bytes()

    dry = migrate_agent_db(
        db_path, open_db=_open_sqlite, apply=False, record_resolver=_resolve_test_reply
    )
    assert dry.status == "dry_run_ok"
    assert db_path.read_bytes() == original_bytes
    assert dry.counts.dropped_system_prompt == 2
    assert dry.counts.unavailable_publications == 1
    assert dry.counts.null_ordinal_steps == 1
    assert dry.counts.missing_received_at == 1
    assert dry.counts.orphan_tool_outputs == 1
    assert dry.counts.quotes_remapped == 1


def _apply_rich_fixture(tmp_path: Path) -> tuple[Path, Path]:
    db_path = tmp_path / "agent.db"
    _build_rich_v3_db(db_path)
    audit_file = tmp_path / "audit.jsonl"
    records_file = tmp_path / "records.json"
    records_file.write_text(json.dumps({"pub-resolved": "resolved reply text"}), encoding="utf-8")
    exit_code = main(
        [
            "--db",
            str(db_path),
            "--apply",
            "--records-json",
            str(records_file),
            "--audit-jsonl",
            str(audit_file),
        ]
    )
    assert exit_code == 0
    return db_path, audit_file


def test_migrate_apply_schema_and_audit(tmp_path: Path) -> None:
    db_path, audit_file = _apply_rich_fixture(tmp_path)
    assert (tmp_path / "agent.db.v3.bak").is_file()
    audit_events = [
        str(cast(dict[str, object], object_of(json.loads, line))["event"])
        for line in audit_file.read_text(encoding="utf-8").splitlines()
    ]
    assert {
        "unavailable_publication",
        "dropped_system_prompt",
        "null_ordinal_work_step",
        "missing_received_at",
        "orphan_tool_call_output",
        "quote_remapped",
    }.issubset(audit_events)
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
    tables = {
        str(cast(tuple[object, ...], r)[0])
        for r in object_sequence(
            conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        )
    }
    assert not set(DROPPED_V3_TIMELINE_TABLES).intersection(tables)
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    conn.close()


def test_migrate_apply_maps_inbox_kinds_and_quotes(tmp_path: Path) -> None:
    db_path, _ = _apply_rich_fixture(tmp_path)
    conn = sqlite3.connect(str(db_path))
    by_id = {item.item_id: item for item in TimelineStoreV4().read_page(conn, limit=100).items}
    conn.close()
    assert by_id["inbox:1"].meta.quote is not None
    assert by_id["inbox:1"].meta.quote.source_item_id == f"prior:{_PRIOR_ID}"
    assert (by_id["inbox:3"].kind, by_id["inbox:3"].note_type) == (
        TimelineItemKind.SYSTEM_NOTE,
        "question_answer",
    )
    assert (by_id["inbox:4"].kind, by_id["inbox:4"].note_type) == (
        TimelineItemKind.SYSTEM_NOTE,
        "peer_message",
    )
    assert (by_id["inbox:5"].kind, by_id["inbox:5"].note_type) == (
        TimelineItemKind.SYSTEM_NOTE,
        "platform_notice",
    )
    assert (
        by_id["inbox:6"].source,
        by_id["inbox:7"].note_harness,
        by_id["inbox:7"].created_at,
    ) == (
        "system:harness_switch",
        Harness.MEIVA,
        None,
    )
    assert not by_id["inbox:7"].show_timestamp
    assert by_id["inbox:8"].status is TimelineItemStatus.COMPLETED


def test_migrate_apply_maps_publications_work_and_gaps(tmp_path: Path) -> None:
    db_path, _ = _apply_rich_fixture(tmp_path)
    conn = sqlite3.connect(str(db_path))
    page = TimelineStoreV4().read_page(conn, limit=100)
    conn.close()
    by_id = {item.item_id: item for item in page.items}
    assert by_id["pub:pub-inline"].meta.suggestions == ("Ok",)
    assert by_id["pub:pub-resolved"].payload == "resolved reply text"
    assert (by_id["pub:pub-missing"].body_state, by_id["pub:pub-missing"].status) == (
        TimelineBodyState.UNAVAILABLE,
        TimelineItemStatus.FAILED,
    )
    assert (
        by_id["work:codex:sess1:turn1:code_output:h1"].parent_item_id
        == "work:codex:sess1:turn1:agent_code:h1"
    )
    assert (
        by_id["work:codex:sess1:turn1:code_output:h2"].parent_item_id
        == "work:codex:sess1:turn1:agent_code:h2"
    )
    assert (
        sum(1 for i in page.items if i.item_id == "work:codex:sess1:turn1:agent_reasoning:1") == 1
    )
    assert by_id["gap:" + "g" * 64].source == "projection_gap"


def test_migrate_apply_idempotency_and_turns(tmp_path: Path) -> None:
    db_path, _ = _apply_rich_fixture(tmp_path)
    conn = sqlite3.connect(str(db_path))
    by_id = {item.item_id: item for item in TimelineStoreV4().read_page(conn, limit=100).items}
    seen_row = object_of(conn.execute("SELECT seen_seq FROM publication_read_state").fetchone)
    assert isinstance(seen_row, tuple)
    assert str(cast(tuple[object, ...], seen_row)[0]) == by_id["pub:pub-inline"].seq
    reply_row = object_of(
        conn.execute(
            "SELECT reply_item_id FROM host_projected_turns WHERE turn_key = 'codex:sess1:turn1'"
        ).fetchone
    )
    assert isinstance(reply_row, tuple)
    assert cast(tuple[object, ...], reply_row)[0] == "pub:pub-resolved"
    conn.close()
    assert (
        migrate_agent_db(db_path, open_db=_open_sqlite, apply=True, skip_already_v4=True).status
        == "already_v4"
    )
    with pytest.raises(MigrationError, match="user_version=3"):
        migrate_agent_db(db_path, open_db=_open_sqlite, apply=True)


def test_migrate_marks_delivery_batch_inboxes_completed_without_projection(tmp_path: Path) -> None:
    db_path = tmp_path / "batch_gap.db"
    _build_rich_v3_db(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO host_inbox (id, inbox_operation_id, principal, kind, content, payload_json, delivery) "
        "VALUES (9, 'op9', 'user', 'chat', 'delivered before gap', NULL, 'steer')"
    )
    conn.execute(
        "INSERT INTO host_inbox_received (inbox_id, received_at) VALUES (9, '2026-12-10T10:09:00+00:00')"
    )
    conn.execute(
        "INSERT INTO host_inbox (id, inbox_operation_id, principal, kind, content, payload_json, delivery) "
        "VALUES (10, 'op10', ?, 'chat', 'peer delivered before gap', NULL, 'steer')",
        (f"agent:{_AGENT}",),
    )
    conn.execute(
        "INSERT INTO host_inbox_received (inbox_id, received_at) VALUES (10, '2026-12-10T10:09:05+00:00')"
    )
    conn.execute(
        "INSERT INTO host_inbox (id, inbox_operation_id, principal, kind, content, payload_json, delivery) "
        "VALUES (11, 'op11', 'user', 'chat', 'never delivered', NULL, 'steer')"
    )
    conn.execute(
        "INSERT INTO host_inbox_received (inbox_id, received_at) VALUES (11, '2026-12-10T10:09:10+00:00')"
    )
    conn.execute(
        "INSERT INTO host_delivery_batch (input_key, inbox_ids, created_at) "
        "VALUES (?, '[9,10]', '2026-12-10T10:09:06+00:00')",
        ("d" * 64,),
    )
    conn.commit()
    conn.close()
    res = migrate_agent_db(db_path, open_db=_open_sqlite, apply=True, keep_backup=False)
    assert res.status == "applied"
    conn = sqlite3.connect(str(db_path))
    by_id = {item.item_id: item for item in TimelineStoreV4().read_page(conn, limit=100).items}
    conn.close()
    assert by_id["inbox:9"].status is TimelineItemStatus.COMPLETED
    assert by_id["inbox:10"].status is TimelineItemStatus.COMPLETED
    assert by_id["inbox:11"].status is TimelineItemStatus.PENDING


def test_fail_closed_on_wrong_version_and_unknown_kind(tmp_path: Path) -> None:
    wrong_ver = tmp_path / "wrong.db"
    conn = sqlite3.connect(str(wrong_ver))
    conn.execute("PRAGMA user_version = 2")
    conn.close()
    with pytest.raises(MigrationError, match="user_version=3"):
        migrate_agent_db(wrong_ver, open_db=_open_sqlite, apply=False)

    bad_kind = tmp_path / "bad_kind.db"
    _build_rich_v3_db(bad_kind)
    conn = sqlite3.connect(str(bad_kind))
    conn.execute(
        "INSERT INTO host_projected_work_steps (turn_key, item_id, item_json, ordinal) "
        'VALUES (\'codex:sess1:turn1\', \'x:1\', \'{"item_id":"x:1","kind":"bogus_kind","payload":"x"}\', 99)'
    )
    conn.commit()
    conn.close()
    with pytest.raises(MigrationError, match="Unknown legacy timeline item kind"):
        migrate_agent_db(bad_kind, open_db=_open_sqlite, apply=False)

    # Backup overwrite refusal.
    backup_exists = tmp_path / "bak.db"
    _build_rich_v3_db(backup_exists)
    backup_exists.with_name("bak.db.v3.bak").write_bytes(b"keep me")
    with pytest.raises(MigrationError, match="Backup already exists"):
        migrate_agent_db(backup_exists, open_db=_open_sqlite, apply=True, keep_backup=True)
    assert backup_exists.with_name("bak.db.v3.bak").read_bytes() == b"keep me"
