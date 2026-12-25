from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.harness.arp.jsonl import CommittedTurn, TurnRef
from base.lm.harness.antigravity.transcript.input_store import (
    BoundInput,
    input_row_digest,
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    request_body,
    text_sha256,
)
from base.lm.harness.antigravity.transcript.snapshot import transcript_paths
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
    startup_external_scan,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
    observe_meiva_turn,
    result_turn_key,
)
from meiva_meta_harness.agent_host.invocation.provider.records.claude_record import cli_turn_id
from meiva_meta_harness.agent_host.invocation.provider.records.record_analysis import (
    RecordAnalysisBatch,
    load_record_analysis,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import observed_turn
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn,
    read_projected_turn_for_inbox,
    read_projected_turn_inputs,
    write_projected_turn,
)
from meiva_meta_harness.agent_host.invocation.tests.record_projection import (
    store_scan,
    stored_gap_refs,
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
_USER = OriginPrincipal("user:cluster")
_NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
_CLAUDE_SESSION = "00000000-0000-4000-9000-00000000f01d"
_AGY_SESSION = "00000000-0000-4000-8000-00000000f010"
_CODEX_SESSION = str(UUID(int=1))
_CODEX_TURN = str(UUID(int=2))


def _database() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    _ = conn.executescript(AGENT_DB.ddl)
    _ = conn.execute("BEGIN")
    return conn


def _fact(
    conn: sqlite3.Connection, key: str, text: str, *, agent: UUID = _AGENT
) -> tuple[int, str]:
    request = InboundRequest(agent, _USER, OperationKey(key), InboxKind.USER, text)
    receipt = insert_inbound(conn, request, digest=request_digest(request))
    return receipt.inbox_id, receipt.inbox_operation_id


def _claude_record(home: Path, workspace: Path, rows: list[dict[str, object]]) -> Path:
    path = project_record_path(home, workspace, _CLAUDE_SESSION)
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _claude_row(
    kind: str,
    uuid: str,
    parent: str | None,
    content: list[dict[str, object]],
    *,
    message_id: str,
    stop_reason: str | None = None,
    timestamp: str = "2026-12-17T00:00:00Z",
    **extra: object,
) -> dict[str, object]:
    message: dict[str, object] = {
        "role": "assistant" if kind == "assistant" else "user",
        "content": content,
    }
    if kind == "assistant":
        message |= {
            "id": message_id,
            "model": "claude-sonnet-5-5",
            "stop_reason": stop_reason,
        }
    row: dict[str, object] = {
        "type": kind,
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": _CLAUDE_SESSION,
        "isSidechain": False,
        "timestamp": timestamp,
        "message": message,
    }
    row.update(extra)
    return row


def test_claude_record_follow(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = _database()
    inbox_id, operation_id = _fact(conn, "claude-input", "run tool")
    opening = key_uuid(operation_id)
    rows = [
        _claude_row(
            "user",
            opening,
            None,
            [{"type": "text", "text": "run tool"}],
            message_id="",
        ),
        _claude_row(
            "assistant",
            "tool-row",
            opening,
            [
                {
                    "type": "tool_use",
                    "id": "tool-1",
                    "name": "Bash",
                    "input": {"command": "echo hi"},
                }
            ],
            message_id="msg-tool",
            stop_reason="tool_use",
            timestamp="2026-12-17T00:00:01Z",
        ),
        _claude_row(
            "user",
            "result-row",
            "tool-row",
            [{"type": "tool_result", "tool_use_id": "tool-1", "content": "hi"}],
            message_id="",
            timestamp="2026-12-17T00:00:02Z",
        ),
        _claude_row(
            "assistant",
            "final-row",
            "result-row",
            [{"type": "text", "text": "MEIVA_DISPLAY_TO_USER\nhi there"}],
            message_id="msg-final",
            stop_reason="end_turn",
            timestamp="2026-12-17T00:00:03Z",
        ),
    ]
    _ = _claude_record(home, workspace, rows)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = scan_external_record(source, _CLAUDE_SESSION, (operation_id,), now=_NOW)
    assert len(scan.turns) == 1
    observed = scan.turns[0]
    assert (observed.status, observed.input_keys) == (
        ProjectedTurnStatus.COMPLETED,
        (operation_id,),
    )
    assert (observed.started_at, observed.ended_at) == (
        "2026-12-17T00:00:00+00:00",
        "2026-12-17T00:00:03+00:00",
    )
    follow = store_scan(conn, source, _CLAUDE_SESSION, now=_NOW)
    assert follow.written == (observed.turn_key,)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.turn_key == observed.turn_key


def test_a_combined_delivery_batch_is_one_turn(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = _database()
    first, _first_key = _fact(conn, "batch-first", "first")
    second, _ = _fact(conn, "batch-second", "second")
    key = combined_input_key(_AGENT, [first, second])
    record_delivery_batch(
        conn, key, [first, second], agent=_AGENT, created_at="2026-12-19T11:00:00+00:00"
    )
    _ = _claude_record(
        home,
        workspace,
        [
            _claude_row(
                "user",
                key_uuid(key),
                None,
                [{"type": "text", "text": "first\n\nsecond"}],
                message_id="",
            ),
            _claude_row(
                "assistant",
                "batch-final",
                key_uuid(key),
                [{"type": "text", "text": "MEIVA_DISPLAY_TO_USER\nbatched answer"}],
                message_id="msg-batch-final",
                stop_reason="end_turn",
            ),
        ],
    )
    source = ExternalRecordSource("claude_code", home, workspace)
    follow = store_scan(conn, source, _CLAUDE_SESSION, now=_NOW)
    assert len(follow.written) == 1
    turn_key = follow.written[0]
    first_turn = read_projected_turn_for_inbox(conn, first)
    second_turn = read_projected_turn_for_inbox(conn, second)
    assert first_turn is not None and second_turn is not None
    assert first_turn.turn_key == second_turn.turn_key == turn_key
    assert read_projected_turn_inputs(conn, turn_key) == (first, second)
    assert follow.gaps == ()


def test_claude_merged_inputs_share_the_answering_turn(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = _database()
    first, first_key = _fact(conn, "merged-first", "first")
    second, second_key = _fact(conn, "merged-second", "second")
    rows: list[dict[str, object]] = [
        _claude_row(
            "user",
            key_uuid(first_key),
            None,
            [{"type": "text", "text": "first"}],
            message_id="",
        ),
        _claude_row(
            "assistant",
            "tool-row",
            key_uuid(first_key),
            [
                {
                    "type": "tool_use",
                    "id": "tool-1",
                    "name": "Bash",
                    "input": {"command": "echo hi"},
                }
            ],
            message_id="msg-tool",
            stop_reason="tool_use",
            timestamp="2026-12-17T00:00:01Z",
        ),
        _claude_row(
            "user",
            "result-row",
            "tool-row",
            [{"type": "tool_result", "tool_use_id": "tool-1", "content": "hi"}],
            message_id="",
            timestamp="2026-12-17T00:00:02Z",
        ),
        {
            "type": "attachment",
            "uuid": "queued-row",
            "parentUuid": "result-row",
            "sessionId": _CLAUDE_SESSION,
            "isSidechain": False,
            "timestamp": "2026-12-17T00:00:03Z",
            "attachment": {
                "type": "queued_command",
                "prompt": "second",
                "source_uuid": key_uuid(second_key),
                "commandMode": "prompt",
            },
        },
        _claude_row(
            "assistant",
            "final-row",
            "queued-row",
            [{"type": "text", "text": "MEIVA_DISPLAY_TO_USER\nmerged answer"}],
            message_id="msg-final",
            stop_reason="end_turn",
            timestamp="2026-12-17T00:00:04Z",
        ),
    ]
    _ = _claude_record(home, workspace, rows)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = scan_external_record(source, _CLAUDE_SESSION, (second_key, first_key), now=_NOW)
    assert len(scan.turns) == 1
    assert scan.turns[0].input_keys == (first_key, second_key)
    follow = store_scan(conn, source, _CLAUDE_SESSION, now=_NOW)
    assert follow.written == (scan.turns[0].turn_key,)
    first_turn = read_projected_turn_for_inbox(conn, first)
    second_turn = read_projected_turn_for_inbox(conn, second)
    assert first_turn is not None and second_turn is not None
    assert first_turn.turn_key == second_turn.turn_key


def test_claude_harness_origin_turn_is_projected_without_inputs(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    rows = [
        {
            **_claude_row(
                "user",
                "own-open",
                None,
                [{"type": "text", "text": "<task-notification>done</task-notification>"}],
                message_id="",
            ),
            "promptId": "own-prompt",
            "origin": {"kind": "task-notification"},
        },
        _claude_row(
            "assistant",
            "own-close",
            "own-open",
            [{"type": "text", "text": "background done"}],
            message_id="msg-own",
            stop_reason="end_turn",
            timestamp="2026-12-17T00:00:01Z",
        ),
    ]
    _ = _claude_record(home, workspace, rows)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = scan_external_record(source, _CLAUDE_SESSION, (), now=_NOW)
    assert len(scan.turns) == 1
    cli = scan.turns[0]
    assert (cli.origin, cli.status, cli.input_keys) == (
        "harness",
        ProjectedTurnStatus.COMPLETED,
        (),
    )
    assert cli.result.provider_turn_id == cli_turn_id(_CLAUDE_SESSION, "own-prompt")
    conn = _database()
    follow = store_scan(conn, source, _CLAUDE_SESSION, now=_NOW)
    assert follow.written == (cli.turn_key,)
    stored = read_projected_turn(conn, cli.turn_key)
    assert stored is not None and stored.origin == "harness"
    assert read_projected_turn_inputs(conn, cli.turn_key) == ()
    assert store_scan(conn, source, _CLAUDE_SESSION, now=_NOW).written == ()


def test_startup_projects_autonomous_turns_from_the_session_linked_by_an_input(
    tmp_path: Path,
) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = _database()
    _, key = _fact(conn, "first-link", "hello")
    own_opening = {
        **_claude_row(
            "user",
            "own",
            None,
            [{"type": "text", "text": "<task-notification>done</task-notification>"}],
            message_id="",
        ),
        "promptId": "own",
        "origin": {"kind": "task-notification"},
    }
    own_reply = _claude_row(
        "assistant",
        "own-close",
        "own",
        [{"type": "text", "text": "done"}],
        message_id="own-message",
        stop_reason="end_turn",
    )
    first = _claude_row(
        "user",
        key_uuid(key),
        None,
        [{"type": "text", "text": "hello"}],
        message_id="",
    )
    _ = _claude_record(home, workspace, [own_opening, own_reply, first])
    foreign_session = str(UUID(int=9))
    foreign = project_record_path(home, workspace, foreign_session)
    _ = foreign.write_text(
        "".join(
            json.dumps({**row, "sessionId": foreign_session}) + "\n"
            for row in (own_opening, own_reply)
        ),
        encoding="utf-8",
    )

    source = ExternalRecordSource("claude_code", home, workspace)
    scan = startup_external_scan(
        source, (key,), (), now=_NOW, analyses=RecordAnalysisBatch(load_record_analysis)
    )
    assert not scan.gaps
    autonomous, opening = scan.turns
    assert autonomous.origin == "harness" and autonomous.input_keys == ()
    assert opening.origin == "input" and opening.input_keys == (key,)
    assert opening.status is ProjectedTurnStatus.INTERRUPTED
    assert all(turn.result.session_id == _CLAUDE_SESSION for turn in scan.turns)


def _codex_row(kind: str, **payload: object) -> dict[str, object]:
    return {"type": kind, "timestamp": "2026-12-12T00:00:00Z", "payload": payload}


def _codex_event(kind: str, **payload: object) -> dict[str, object]:
    return _codex_row("event_msg", type=kind, **payload)


def _write_codex(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _codex_turn(
    key: str, *, last_message: str = "MEIVA_DISPLAY_TO_USER\nanswer", error: object = None
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = [
        _codex_row("session_meta", id=_CODEX_SESSION),
        _codex_event(
            "task_started",
            root_turn_id=_CODEX_TURN,
            turn_id=_CODEX_TURN,
            turn_attribution={
                "turn_id": _CODEX_TURN,
                "root_turn_id": _CODEX_TURN,
                "parent_turn_id": None,
                "turn_trigger": None,
            },
        ),
        _codex_event(
            "item_completed",
            started_at_ms=1,
            completed_at_ms=2,
            turn_id=_CODEX_TURN,
            thread_id=_CODEX_SESSION,
            item={
                "type": "UserMessage",
                "id": "input-1",
                "client_id": key,
                "content": [{"type": "text", "text": "question"}],
            },
        ),
    ]
    if error is None:
        rows.extend(
            [
                _codex_event(
                    "item_completed",
                    started_at_ms=1,
                    completed_at_ms=2,
                    turn_id=_CODEX_TURN,
                    thread_id=_CODEX_SESSION,
                    item={
                        "type": "AgentMessage",
                        "id": "reply-1",
                        "phase": "final_answer",
                        "content": [{"type": "Text", "text": "answer"}],
                    },
                ),
                _codex_event(
                    "task_complete",
                    turn_id=_CODEX_TURN,
                    root_turn_id=_CODEX_TURN,
                    last_agent_message=last_message,
                ),
            ]
        )
    else:
        rows.append(
            _codex_event(
                "task_complete",
                turn_id=_CODEX_TURN,
                root_turn_id=_CODEX_TURN,
                error=error,
            )
        )
    return rows


def test_codex_record_follow_and_failure(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".codex", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_CODEX_SESSION}.jsonl"
    conn = _database()
    inbox_id, operation_id = _fact(conn, "codex-input", "question")
    _write_codex(path, _codex_turn(operation_id))
    source = ExternalRecordSource("codex", home, workspace)
    follow = store_scan(conn, source, _CODEX_SESSION, now=_NOW)
    assert follow.written == (f"codex:{_CODEX_SESSION}:{_CODEX_TURN}",)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED

    failed_conn = _database()
    failed_id, failed_key = _fact(failed_conn, "codex-failed", "question")
    _write_codex(path, _codex_turn(failed_key, error={"message": "boom"}))
    failed = store_scan(failed_conn, source, _CODEX_SESSION, now=_NOW)
    assert failed.written == (f"codex:{_CODEX_SESSION}:{_CODEX_TURN}",)
    failed_turn = read_projected_turn_for_inbox(failed_conn, failed_id)
    assert failed_turn is not None
    assert (failed_turn.status, failed_turn.failure_reason, failed_turn.failure_detail) == (
        ProjectedTurnStatus.FAILED,
        ProjectedTurnFailure.PROVIDER_FAILED,
        "boom",
    )


def test_codex_unreadable_compressed_record_is_recorded_as_a_gap(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".codex", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    archive = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_CODEX_SESSION}.jsonl.zst"
    archive.parent.mkdir(parents=True)
    _ = archive.write_bytes(b"not a zstandard frame")
    conn = _database()
    source = ExternalRecordSource("codex", home, workspace)
    follow = store_scan(conn, source, _CODEX_SESSION, now=_NOW)
    assert follow.written == ()
    assert len(follow.gaps) == 1
    assert stored_gap_refs(conn) == ["codex:record:" + _CODEX_SESSION]


def _agy_input_row(key: str, prompt: str, *, step: int = 0) -> dict[str, object]:
    return {
        "step_index": step,
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>",
        "created_at": "2026-12-12T12:00:00Z",
    }


def _agy_planner_row(content: str, *, step: int = 1) -> dict[str, object]:
    return {
        "step_index": step,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "content": content,
        "created_at": "2026-12-12T12:00:01Z",
    }


def _bind_agy_input(home: Path, path: Path, key: str, row: dict[str, object]) -> None:
    ledger = inputs_path(path)
    body = request_body(str(row["content"]))
    assert body is not None
    record_sent_input(
        ledger,
        key=key,
        min_offset=0,
        text_sha256=text_sha256(body),
        image_count=0,
    )
    record_bound_inputs(ledger, {0: BoundInput(key, 0, input_row_digest(row))})
    _ = home


def test_agy_record_follow_and_cli_origin_turn(tmp_path: Path) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(_AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = _database()
    inbox_id, operation_id = _fact(conn, "agy-input", "hello")
    prompt = _agy_input_row(operation_id, "hello")
    final = _agy_planner_row("MEIVA_DISPLAY_TO_USER\nreply")
    _ = path.write_text(
        "".join(json.dumps(row) + "\n" for row in (prompt, final)), encoding="utf-8"
    )
    _bind_agy_input(home, path, operation_id, prompt)
    source = ExternalRecordSource("antigravity", home, workspace)
    follow = store_scan(conn, source, _AGY_SESSION, now=_NOW)
    assert follow.written == (f"antigravity:{_AGY_SESSION}:agy:0",)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED

    background = [
        {
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "source": "SYSTEM",
            "content": (
                "[Message] timestamp=2026-12-12T12:00:00Z sender=conv/task-1 "
                "priority=normal content=background+done"
            ),
        },
        _agy_planner_row("MEIVA_DISPLAY_TO_USER\ndetached", step=2),
    ]
    with path.open("a", encoding="utf-8") as stream:
        for row in background:
            _ = stream.write(json.dumps(row) + "\n")
    again = store_scan(conn, source, _AGY_SESSION, now=_NOW)
    assert len(again.written) == 1 and "agy-background:" in again.written[0]
    scan = scan_external_record(source, _AGY_SESSION, (operation_id,), now=_NOW)
    cli_turns = [turn for turn in scan.turns if turn.origin == "harness"]
    assert len(cli_turns) == 1 and cli_turns[0].input_keys == ()
    assert cli_turns[0].result.provider_turn_id.startswith("agy-background:")


def test_claude_late_close_replaces_the_interrupted_projection(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = _database()
    inbox_id, operation_id = _fact(conn, "claude-late", "hello")
    opening = key_uuid(operation_id)
    _ = _claude_record(
        home,
        workspace,
        [_claude_row("user", opening, None, [{"type": "text", "text": "hello"}], message_id="")],
    )
    source = ExternalRecordSource("claude_code", home, workspace)
    alive = scan_external_record(
        source, _CLAUDE_SESSION, (operation_id,), now=_NOW, writer_alive=True
    )
    assert alive.turns == () and not alive.gaps
    _ = store_scan(conn, source, _CLAUDE_SESSION, now=_NOW, writer_alive=False)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.INTERRUPTED
    assert stored.failure_reason is ProjectedTurnFailure.INTERRUPTED
    path = project_record_path(home, workspace, _CLAUDE_SESSION)
    closing = _claude_row(
        "assistant",
        "final-row",
        opening,
        [{"type": "text", "text": "MEIVA_DISPLAY_TO_USER\nlate answer"}],
        message_id="msg-final",
        stop_reason="end_turn",
        timestamp="2026-12-17T00:00:05Z",
    )
    with path.open("a", encoding="utf-8") as stream:
        _ = stream.write(json.dumps(closing) + "\n")
    follow = store_scan(conn, source, _CLAUDE_SESSION, now=_NOW, writer_alive=False)
    assert follow.written == (stored.turn_key,)
    assert follow.gaps == ()
    closed = read_projected_turn(conn, stored.turn_key)
    assert closed is not None and closed.status is ProjectedTurnStatus.COMPLETED
    assert closed.result.provider_turn_id == opening
    assert closed.ended_at == "2026-12-17T00:00:05+00:00"
    assert closed.failure_reason is None and closed.failure_detail is None


def test_codex_late_close_replaces_the_interrupted_projection(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".codex", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_CODEX_SESSION}.jsonl"
    conn = _database()
    inbox_id, operation_id = _fact(conn, "codex-late", "question")
    full = _codex_turn(operation_id)
    _write_codex(path, full[:3])
    source = ExternalRecordSource("codex", home, workspace)
    alive = scan_external_record(
        source, _CODEX_SESSION, (operation_id,), now=_NOW, writer_alive=True
    )
    assert alive.turns == () and not alive.gaps
    _ = store_scan(conn, source, _CODEX_SESSION, now=_NOW, writer_alive=False)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.INTERRUPTED
    _write_codex(path, full)
    follow = store_scan(conn, source, _CODEX_SESSION, now=_NOW, writer_alive=False)
    assert follow.written == (stored.turn_key,)
    assert follow.gaps == ()
    closed = read_projected_turn(conn, stored.turn_key)
    assert closed is not None and closed.status is ProjectedTurnStatus.COMPLETED
    assert closed.result.provider_turn_id == _CODEX_TURN
    assert closed.failure_reason is None


def test_agy_late_close_replaces_the_interrupted_projection_with_a_stable_identity(
    tmp_path: Path,
) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(_AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = _database()
    inbox_id, operation_id = _fact(conn, "agy-late", "hello")
    prompt = _agy_input_row(operation_id, "hello")
    planner = _agy_planner_row("", step=1)
    planner["tool_calls"] = [{"name": "run_command", "args": {}}]
    _ = path.write_text(
        "".join(json.dumps(row) + "\n" for row in (prompt, planner)), encoding="utf-8"
    )
    _bind_agy_input(home, path, operation_id, prompt)
    source = ExternalRecordSource("antigravity", home, workspace)
    alive = scan_external_record(source, _AGY_SESSION, (operation_id,), now=_NOW, writer_alive=True)
    assert alive.turns == () and not alive.gaps
    _ = store_scan(conn, source, _AGY_SESSION, now=_NOW, writer_alive=False)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.INTERRUPTED
    assert stored.result.provider_turn_id == "agy:0"
    final = _agy_planner_row("MEIVA_DISPLAY_TO_USER\nlate agy answer", step=2)
    with path.open("a", encoding="utf-8") as stream:
        _ = stream.write(json.dumps(final) + "\n")
    follow = store_scan(conn, source, _AGY_SESSION, now=_NOW, writer_alive=False)
    assert follow.written == (stored.turn_key,)
    assert follow.gaps == ()
    closed = read_projected_turn(conn, stored.turn_key)
    assert closed is not None and closed.status is ProjectedTurnStatus.COMPLETED
    assert closed.result.provider_turn_id == "agy:0"
    assert closed.failure_reason is None


@pytest.mark.parametrize(
    ("stop_reason", "status"),
    [
        ("refusal", "refused"),
        ("permission_denied", "permission_denied"),
        ("max_tokens", "limit_reached"),
    ],
)
def test_agy_record_provider_status_maps_to_the_closed_projection_field(
    tmp_path: Path, stop_reason: str, status: str
) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(_AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = _database()
    inbox_id, operation_id = _fact(conn, f"agy-status-{stop_reason}", "hello")
    prompt = _agy_input_row(operation_id, "hello")
    planner = _agy_planner_row("MEIVA_DISPLAY_TO_USER\nstatus reply")
    planner["stop_reason"] = stop_reason
    _ = path.write_text(
        "".join(json.dumps(row) + "\n" for row in (prompt, planner)), encoding="utf-8"
    )
    _bind_agy_input(home, path, operation_id, prompt)
    source = ExternalRecordSource("antigravity", home, workspace)
    follow = store_scan(conn, source, _AGY_SESSION, now=_NOW)
    assert follow.written == (f"antigravity:{_AGY_SESSION}:agy:0",)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED
    assert stored.result.provider_status == status
    assert stored.provider_status == status


@pytest.mark.parametrize(
    ("planner_extra", "expected"),
    [
        ({"status": "ERROR", "error": "upstream quota"}, "upstream quota"),
        ({"status": "FAILED"}, "Antigravity PLANNER_RESPONSE ended with status FAILED"),
    ],
)
def test_agy_failed_planner_response_records_nonempty_failure_detail(
    tmp_path: Path, planner_extra: dict[str, object], expected: str
) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(_AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = _database()
    inbox_id, operation_id = _fact(conn, "agy-planner-fail", "hello")
    prompt = _agy_input_row(operation_id, "hello")
    planner = {**_agy_planner_row("", step=1), **planner_extra}
    _ = path.write_text(
        "".join(json.dumps(row) + "\n" for row in (prompt, planner)), encoding="utf-8"
    )
    _bind_agy_input(home, path, operation_id, prompt)
    source = ExternalRecordSource("antigravity", home, workspace)
    _ = store_scan(conn, source, _AGY_SESSION, now=_NOW)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None
    assert stored.status is ProjectedTurnStatus.FAILED
    assert stored.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
    assert stored.failure_detail == expected


def test_agy_error_message_without_text_records_nonempty_failure_detail(tmp_path: Path) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(_AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = _database()
    inbox_id, operation_id = _fact(conn, "agy-empty-err", "hello")
    prompt = _agy_input_row(operation_id, "hello")
    err_row: dict[str, object] = {
        "step_index": 1,
        "type": "ERROR_MESSAGE",
        "source": "SYSTEM",
        "status": "DONE",
        "error": "   ",
        "created_at": _NOW.isoformat(),
    }
    _ = path.write_text(
        "".join(json.dumps(row) + "\n" for row in (prompt, err_row)), encoding="utf-8"
    )
    _bind_agy_input(home, path, operation_id, prompt)
    source = ExternalRecordSource("antigravity", home, workspace)
    _ = store_scan(conn, source, _AGY_SESSION, now=_NOW)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None
    assert stored.status is ProjectedTurnStatus.FAILED
    assert stored.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
    assert stored.failure_detail == "Antigravity ERROR_MESSAGE without error text (status=DONE)"


def test_claude_api_error_preserves_detail_for_empty_content_and_offset_lookup(
    tmp_path: Path,
) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    workspace.mkdir()
    conn = _database()
    inbox_id, operation_id = _fact(conn, "claude-api-err", "hi")
    prompt_row: dict[str, object] = {
        "type": "user",
        "uuid": key_uuid(operation_id),
        "sessionId": _CLAUDE_SESSION,
        "isSidechain": False,
        "timestamp": _NOW.isoformat(),
        "message": {"role": "user", "content": "hi"},
    }
    api_err_row: dict[str, object] = {
        "type": "assistant",
        "uuid": str(UUID(int=100)),
        "sessionId": _CLAUDE_SESSION,
        "isSidechain": False,
        "isApiErrorMessage": True,
        "apiErrorStatus": 429,
        "error": "rate_limit",
        "timestamp": _NOW.isoformat(),
        "message": {
            "id": str(UUID(int=101)),
            "model": "<synthetic>",
            "role": "assistant",
            "content": [{"type": "text", "text": "   "}],
        },
    }
    _ = _claude_record(home, workspace, [prompt_row, api_err_row])
    source = ExternalRecordSource("claude_code", home, workspace)
    _ = store_scan(conn, source, _CLAUDE_SESSION, now=_NOW)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None
    assert stored.status is ProjectedTurnStatus.FAILED
    assert stored.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
    assert stored.failure_detail == "rate_limit (HTTP 429)"


def test_observe_meiva_turn_and_observed_turn_fill_provider_failed_detail() -> None:
    committed = CommittedTurn(
        ref=TurnRef(session_id="sess-1", turn_id="turn-1", checkpoint_id="ckpt-1"),
        status="failed",
        started_at=_NOW,
        ended_at=_NOW,
        inputs=(),
        reply=None,
        items=(),
        context=None,
    )
    obs = observe_meiva_turn(committed)
    assert obs.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
    assert obs.failure_detail is not None and obs.failure_detail.strip()
    assert "meiva" in obs.failure_detail

    blank_obs = TurnObservation(
        ProjectedTurnResult(harness="codex", session_id="sess-2", provider_turn_id="t-2"),
        ProjectedTurnStatus.FAILED,
        origin="harness",
        failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
        failure_detail="   ",
    )
    projected = observed_turn(blank_obs)
    assert projected.failure_detail is not None and projected.failure_detail.strip()
    assert "codex" in projected.failure_detail


def test_projection_store_writes_nonempty_detail_and_reads_legacy_null_rows() -> None:
    conn = _database()
    result = ProjectedTurnResult(
        harness="antigravity", session_id=_AGY_SESSION, provider_turn_id="agy:0"
    )
    turn_key = result_turn_key(result)
    written = write_projected_turn(
        conn,
        ProjectedTurn(
            turn_key=turn_key,
            status=ProjectedTurnStatus.FAILED,
            result=result,
            failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
            failure_detail=None,
            started_at=_NOW.isoformat(),
            ended_at=_NOW.isoformat(),
            origin="harness",
        ),
    )
    assert written.failure_detail is not None and "antigravity" in written.failure_detail
    reloaded = read_projected_turn(conn, turn_key)
    assert reloaded is not None and reloaded.failure_detail == written.failure_detail

    legacy_result = ProjectedTurnResult(
        harness="claude_code", session_id=_CLAUDE_SESSION, provider_turn_id="legacy-0"
    )
    legacy_key = result_turn_key(legacy_result)
    _ = conn.execute(
        """INSERT INTO host_projected_turns (
            turn_key, origin, status, result_json, reply_item_id, failure_reason,
            failure_detail, started_at, ended_at, projection_version
        ) VALUES (?, 'harness', 'failed', ?, NULL, 'provider_failed', NULL, ?, ?, 2)""",
        (legacy_key, legacy_result.model_dump_json(), _NOW.isoformat(), _NOW.isoformat()),
    )
    legacy = read_projected_turn(conn, legacy_key)
    assert legacy is not None
    assert legacy.failure_reason is ProjectedTurnFailure.PROVIDER_FAILED
    assert legacy.failure_detail is None

    # Rescanning the historical NULL row with a newly synthesized fallback does not raise.
    rescanned = write_projected_turn(
        conn,
        ProjectedTurn(
            turn_key=legacy_key,
            status=ProjectedTurnStatus.FAILED,
            result=legacy_result,
            failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
            failure_detail="Provider reported a failed turn without error details (claude_code)",
            started_at=_NOW.isoformat(),
            ended_at=_NOW.isoformat(),
            origin="harness",
        ),
    )
    assert rescanned.failure_detail is None

    # Mutating a non-null failure_detail on a closed turn is still rejected.
    with pytest.raises(ValueError, match="immutable"):
        _ = write_projected_turn(
            conn,
            ProjectedTurn(
                turn_key=turn_key,
                status=ProjectedTurnStatus.FAILED,
                result=result,
                failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
                failure_detail="different error",
                started_at=_NOW.isoformat(),
                ended_at=_NOW.isoformat(),
                origin="harness",
            ),
        )
