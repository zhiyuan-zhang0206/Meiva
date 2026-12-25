"""Regression tests for agent-scoped delivery batch keys and session discovery."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.conversation.inbox_kind import InboxKind
from base.lm.harness.antigravity.transcript.input_store import (
    BoundInput,
    input_row_digest,
    inputs_path,
    record_bound_inputs,
    request_body,
    text_sha256,
)
from base.lm.harness.antigravity.transcript.snapshot import transcript_paths
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    discover_external_sessions,
    read_discovery_key_scope,
    startup_external_scan,
)
from meiva_meta_harness.agent_host.invocation.provider.records.record_analysis import (
    RecordAnalysisBatch,
    load_record_analysis,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    request_digest,
)
from meiva_meta_harness.domain.inbox.sqlite_store import insert_inbound
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_AGENT = UUID("0190a000-0000-7000-8000-000000000305")
_OTHER_AGENT = UUID("0190a000-0000-7000-8000-000000000999")
_USER = OriginPrincipal("user:cluster")
_NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)


def _database() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    _ = conn.executescript(AGENT_DB.ddl)
    _ = conn.execute("BEGIN")
    return conn


def _fact(conn: sqlite3.Connection, key: str, text: str) -> tuple[int, str]:
    request = InboundRequest(_AGENT, _USER, OperationKey(key), InboxKind.USER, text)
    receipt = insert_inbound(conn, request, digest=request_digest(request))
    return receipt.inbox_id, receipt.inbox_operation_id


def _batch(conn: sqlite3.Connection, inbox_id: int) -> tuple[str, str]:
    """Record a batch of this Agent; also return the key another Agent's equal batch has."""
    key = combined_input_key(_AGENT, [inbox_id])
    record_delivery_batch(conn, key, [inbox_id], agent=_AGENT, created_at=_NOW.isoformat())
    return key, combined_input_key(_OTHER_AGENT, [inbox_id])


def _write_agy_session(
    home: Path,
    session_id: str,
    key: str,
    prompt: str,
    *,
    agent_uuid: str | None = None,
) -> Path:
    path = transcript_paths(session_id, home=home)[0]
    path.parent.mkdir(parents=True, exist_ok=True)
    row: dict[str, object] = {
        "step_index": 0,
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>",
        "created_at": "2026-12-20T12:00:00Z",
    }
    final: dict[str, object] = {
        "step_index": 1,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "content": "MEIVA_DISPLAY_TO_USER\nreply",
        "created_at": "2026-12-20T12:00:01Z",
    }
    _ = path.write_text("".join(json.dumps(item) + "\n" for item in (row, final)), encoding="utf-8")
    ledger = inputs_path(path)
    body = request_body(str(row["content"]))
    assert body is not None
    sent_line: dict[str, object] = {
        "kind": "sent",
        "key": key,
        "min_offset": 0,
        "text_sha256": text_sha256(body),
        "image_count": 0,
    }
    if agent_uuid is not None:
        sent_line["agent_uuid"] = agent_uuid
    _ = ledger.write_text(json.dumps(sent_line) + "\n", encoding="utf-8")
    record_bound_inputs(ledger, {0: BoundInput(key, 0, input_row_digest(row))})
    return path


def test_combined_input_key_scopes_batches_by_agent() -> None:
    first = combined_input_key(_AGENT, [10])
    second = combined_input_key(_OTHER_AGENT, [10])
    assert first != second
    conn = _database()
    with pytest.raises(ValueError, match="does not match"):
        record_delivery_batch(conn, second, [10], agent=_AGENT, created_at=_NOW.isoformat())


def test_read_discovery_key_scope_holds_only_the_keys_of_this_agent() -> None:
    conn = _database()
    first, first_op = _fact(conn, "scope-first", "hello")
    second, second_op = _fact(conn, "scope-second", "world")
    key, _ = _batch(conn, first)
    foreign = combined_input_key(_OTHER_AGENT, [second])
    _ = conn.execute(
        "INSERT INTO host_delivery_batch (input_key, inbox_ids, created_at) VALUES (?, ?, ?)",
        (foreign, json.dumps([second], separators=(",", ":")), _NOW.isoformat()),
    )
    assert read_discovery_key_scope(conn, _AGENT) == {first_op, second_op, key}


def test_agy_discovery_finds_only_the_sessions_of_this_agent(
    tmp_path: Path,
) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    conn = _database()
    inbox_id, _ = _fact(conn, "agy-own", "agent alpha message")
    key, foreign_key = _batch(conn, inbox_id)
    own_session = "11111111-1111-4111-8111-111111111111"
    foreign_session = "22222222-2222-4222-8222-222222222222"
    wrong_agent_session = "33333333-3333-4333-8333-333333333333"
    corrupt_session = "44444444-4444-4444-8444-444444444444"
    _ = _write_agy_session(home, own_session, key, "agent alpha message")
    _ = _write_agy_session(home, foreign_session, foreign_key, "agent alpha message")
    _ = _write_agy_session(
        home,
        wrong_agent_session,
        key,
        "agent alpha message",
        agent_uuid=str(_OTHER_AGENT),
    )
    corrupt_ledger = inputs_path(transcript_paths(corrupt_session, home=home)[0])
    corrupt_ledger.parent.mkdir(parents=True, exist_ok=True)
    _ = corrupt_ledger.write_text('{"kind":"sent",bad-json}\n', encoding="utf-8")

    scoped = read_discovery_key_scope(conn, _AGENT)
    source = ExternalRecordSource("antigravity", home, workspace)
    discovered = discover_external_sessions(source, scoped_keys=scoped, agent=_AGENT)
    assert discovered == (own_session,)
    scan = startup_external_scan(
        source,
        (key,),
        (),
        now=_NOW,
        analyses=RecordAnalysisBatch(load_record_analysis),
        agent=_AGENT,
        scoped_keys=scoped,
    )
    assert not scan.gaps
    assert [turn.result.session_id for turn in scan.turns] == [own_session]


def test_agy_discovery_ignores_dropped_only_ledger_entry(tmp_path: Path) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    conn = _database()
    inbox_id, _ = _fact(conn, "agy-dropped", "hello")
    key, _ = _batch(conn, inbox_id)
    dropped_session = "55555555-5555-4555-8555-555555555555"
    ledger = inputs_path(transcript_paths(dropped_session, home=home)[0])
    ledger.parent.mkdir(parents=True, exist_ok=True)
    _ = ledger.write_text(json.dumps({"kind": "dropped", "key": key}) + "\n", encoding="utf-8")

    scoped = read_discovery_key_scope(conn, _AGENT)
    source = ExternalRecordSource("antigravity", home, workspace)
    assert discover_external_sessions(source, scoped_keys=scoped, agent=_AGENT) == ()


def test_claude_startup_links_only_the_sessions_of_this_agent(
    tmp_path: Path,
) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = _database()
    inbox_id, _ = _fact(conn, "claude-own", "alpha prompt")
    key, foreign_key = _batch(conn, inbox_id)
    own_session = "66666666-6666-4666-8666-666666666666"
    foreign_session = "77777777-7777-4777-8777-777777777777"
    for session_id, session_key in ((own_session, key), (foreign_session, foreign_key)):
        opening = key_uuid(session_key)
        rows: list[dict[str, object]] = [
            {
                "type": "user",
                "uuid": opening,
                "parentUuid": None,
                "sessionId": session_id,
                "isSidechain": False,
                "timestamp": "2026-12-20T00:00:00Z",
                "message": {"role": "user", "content": [{"type": "text", "text": "alpha prompt"}]},
            },
            {
                "type": "assistant",
                "uuid": f"close-{session_id}",
                "parentUuid": opening,
                "sessionId": session_id,
                "isSidechain": False,
                "timestamp": "2026-12-20T00:00:01Z",
                "message": {
                    "role": "assistant",
                    "id": f"msg-{session_id}",
                    "model": "claude-sonnet-5-5",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "MEIVA_DISPLAY_TO_USER\nok"}],
                },
            },
        ]
        path = project_record_path(home, workspace, session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    scoped = read_discovery_key_scope(conn, _AGENT)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = startup_external_scan(
        source,
        (key,),
        (),
        now=_NOW,
        analyses=RecordAnalysisBatch(load_record_analysis),
        agent=_AGENT,
        scoped_keys=scoped,
    )
    assert not scan.gaps
    assert [turn.result.session_id for turn in scan.turns] == [own_session]


def test_codex_startup_links_only_the_sessions_of_this_agent(
    tmp_path: Path,
) -> None:
    home, workspace = tmp_path / ".codex", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = _database()
    inbox_id, _ = _fact(conn, "codex-own", "alpha codex prompt")
    key, foreign_key = _batch(conn, inbox_id)
    own_session = "88888888-8888-4888-8888-888888888888"
    foreign_session = "99999999-9999-4999-8999-999999999999"
    for session_id, session_key in ((own_session, key), (foreign_session, foreign_key)):
        turn_id = str(UUID(int=int(session_id[:1])))
        rows: list[dict[str, object]] = [
            {
                "type": "session_meta",
                "timestamp": "2026-12-20T00:00:00Z",
                "payload": {"id": session_id, "cwd": str(workspace)},
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-20T00:00:00Z",
                "payload": {
                    "type": "task_started",
                    "root_turn_id": turn_id,
                    "turn_id": turn_id,
                    "turn_attribution": {
                        "turn_id": turn_id,
                        "root_turn_id": turn_id,
                        "parent_turn_id": None,
                        "turn_trigger": None,
                    },
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-20T00:00:00Z",
                "payload": {
                    "type": "item_completed",
                    "started_at_ms": 1,
                    "completed_at_ms": 2,
                    "turn_id": turn_id,
                    "thread_id": session_id,
                    "item": {
                        "type": "UserMessage",
                        "id": "input-1",
                        "client_id": session_key,
                        "content": [{"type": "text", "text": "alpha codex prompt"}],
                    },
                },
            },
            {
                "type": "event_msg",
                "timestamp": "2026-12-20T00:00:01Z",
                "payload": {
                    "type": "task_complete",
                    "turn_id": turn_id,
                    "root_turn_id": turn_id,
                    "last_agent_message": "MEIVA_DISPLAY_TO_USER\nok",
                },
            },
        ]
        path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{session_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    scoped = read_discovery_key_scope(conn, _AGENT)
    source = ExternalRecordSource("codex", home, workspace)
    scan = startup_external_scan(
        source,
        (key,),
        (),
        now=_NOW,
        analyses=RecordAnalysisBatch(load_record_analysis),
        agent=_AGENT,
        scoped_keys=scoped,
    )
    assert not scan.gaps
    assert [turn.result.session_id for turn in scan.turns] == [own_session]
