from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from base.agents.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    request_digest,
)
from base.agents.inbox.sqlite_store import insert_inbound, install_inbox_schema
from base.agents.to_user.delivery.sqlite_store import ensure_publication_schema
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
from services.agent_runner.agent_host.invocation.external.host_projection import (
    ExternalRecordReader,
    ExternalRecordSource,
    follow_external_record,
    scan_external_record,
)
from services.agent_runner.agent_host.invocation.host_turn_projection import (
    ProjectedTurnFailure,
    ProjectedTurnStatus,
    attach_projected_reply_publication,
    ensure_projection_schema,
    read_projected_input_timestamp,
    read_projected_reply,
    read_projected_turn_for_inbox,
    read_projected_work,
    read_projected_work_steps,
    read_projection_gaps,
)
from services.agent_runner.agent_host.invocation.provider.claude_record import cli_turn_id

_AGENT = UUID("0190a000-0000-7000-8000-000000000305")
_OPERATOR = OriginPrincipal("operator:cluster")
_NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
_CLAUDE_SESSION = "00000000-0000-4000-9000-00000000f01d"
_AGY_SESSION = "00000000-0000-4000-8000-00000000f010"
_CODEX_SESSION = str(UUID(int=1))
_CODEX_TURN = str(UUID(int=2))


def _database() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    _ = conn.execute("BEGIN")
    install_inbox_schema(conn)
    ensure_publication_schema(conn)
    ensure_projection_schema(conn)
    return conn


def _fact(
    conn: sqlite3.Connection, key: str, text: str, *, agent: UUID = _AGENT
) -> tuple[int, str]:
    request = InboundRequest(agent, _OPERATOR, OperationKey(key), "chat", text)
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


def test_claude_record_follow_and_read_api(tmp_path: Path) -> None:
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
    follow = follow_external_record(conn, source, _CLAUDE_SESSION, now=_NOW)
    assert follow.written == (observed.turn_key,)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.turn_key == observed.turn_key
    steps = read_projected_work_steps(conn, (stored.turn_key,))[stored.turn_key]
    assert steps

    _ = attach_projected_reply_publication(
        conn,
        stored.turn_key,
        inbox_operation_id=operation_id,
        mode="prefix",
        created_at=_NOW,
    )
    reader = ExternalRecordReader(conn, {"claude_code": source})
    assert read_projected_reply(conn, inbox_id, reader) == "hi there"
    replay = read_projected_work(conn, inbox_id, reader)
    assert replay is not None and replay[0] == "hi there" and replay[1]
    assert read_projected_input_timestamp(conn, inbox_id, reader) == "2026-12-17T00:00:00Z"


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
    follow = follow_external_record(conn, source, _CLAUDE_SESSION, now=_NOW)
    assert follow.written == (scan.turns[0].turn_key,)
    first_turn = read_projected_turn_for_inbox(conn, first)
    second_turn = read_projected_turn_for_inbox(conn, second)
    assert first_turn is not None and second_turn is not None
    assert first_turn.turn_key == second_turn.turn_key
    _ = attach_projected_reply_publication(
        conn,
        first_turn.turn_key,
        inbox_operation_id=first_key,
        mode="prefix",
        created_at=_NOW,
    )
    reader = ExternalRecordReader(conn, {"claude_code": source})
    assert read_projected_reply(conn, first, reader) == "merged answer"
    assert read_projected_reply(conn, second, reader) == "merged answer"


def test_claude_cli_origin_turn_stays_out_of_the_projected_store(tmp_path: Path) -> None:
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
    follow = follow_external_record(_database(), source, _CLAUDE_SESSION, now=_NOW)
    assert follow.written == ()
    assert len(follow.cli_turns) == 1
    cli = follow.cli_turns[0]
    assert (cli.origin, cli.status, cli.input_keys) == (
        "cli",
        ProjectedTurnStatus.COMPLETED,
        (),
    )
    assert cli.result.provider_turn_id == cli_turn_id(_CLAUDE_SESSION, "own-prompt")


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


def test_codex_record_follow_read_api_and_failure(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".codex", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_CODEX_SESSION}.jsonl"
    conn = _database()
    inbox_id, operation_id = _fact(conn, "codex-input", "question")
    _write_codex(path, _codex_turn(operation_id))
    source = ExternalRecordSource("codex", home, workspace)
    follow = follow_external_record(conn, source, _CODEX_SESSION, now=_NOW)
    assert follow.written == (f"codex:{_CODEX_SESSION}:{_CODEX_TURN}",)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED
    _ = attach_projected_reply_publication(
        conn,
        stored.turn_key,
        inbox_operation_id=operation_id,
        mode="prefix",
        created_at=_NOW,
    )
    reader = ExternalRecordReader(conn, {"codex": source})
    assert read_projected_reply(conn, inbox_id, reader) == "answer"
    assert read_projected_work(conn, inbox_id, reader) == ("answer", ())
    assert read_projected_input_timestamp(conn, inbox_id, reader) == "2026-12-12T00:00:00Z"

    failed_conn = _database()
    failed_id, failed_key = _fact(failed_conn, "codex-failed", "question")
    _write_codex(path, _codex_turn(failed_key, error={"message": "boom"}))
    failed = follow_external_record(failed_conn, source, _CODEX_SESSION, now=_NOW, rebuild=True)
    assert failed.written == (f"codex:{_CODEX_SESSION}:{_CODEX_TURN}",)
    failed_turn = read_projected_turn_for_inbox(failed_conn, failed_id)
    assert failed_turn is not None
    assert (failed_turn.status, failed_turn.failure_reason, failed_turn.failure_detail) == (
        ProjectedTurnStatus.FAILED,
        ProjectedTurnFailure.PROVIDER_FAILED,
        "boom",
    )
    assert read_projected_reply(failed_conn, failed_id, reader) is None


def test_codex_unreadable_compressed_record_is_recorded_as_a_gap(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".codex", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    archive = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_CODEX_SESSION}.jsonl.zst"
    archive.parent.mkdir(parents=True)
    _ = archive.write_bytes(b"not a zstandard frame")
    conn = _database()
    source = ExternalRecordSource("codex", home, workspace)
    follow = follow_external_record(conn, source, _CODEX_SESSION, now=_NOW)
    assert follow.written == ()
    assert len(follow.gaps) == 1
    gaps = read_projection_gaps(conn, harness="codex", session_id=_CODEX_SESSION)
    assert len(gaps) == 1 and gaps[0].source_ref == "codex:record:" + _CODEX_SESSION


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


def test_agy_record_follow_read_api_and_cli_origin_turn(tmp_path: Path) -> None:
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
    follow = follow_external_record(conn, source, _AGY_SESSION, now=_NOW)
    assert follow.written == (f"antigravity:{_AGY_SESSION}:agy:176",)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED
    _ = attach_projected_reply_publication(
        conn,
        stored.turn_key,
        inbox_operation_id=operation_id,
        mode="prefix",
        created_at=_NOW,
    )
    reader = ExternalRecordReader(conn, {"antigravity": source})
    assert read_projected_reply(conn, inbox_id, reader) == "reply"
    replay = read_projected_work(conn, inbox_id, reader)
    assert replay is not None and replay[0] == "reply"
    assert read_projected_input_timestamp(conn, inbox_id, reader) == "2026-12-12T12:00:00Z"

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
    again = follow_external_record(conn, source, _AGY_SESSION, now=_NOW)
    assert again.written == ()
    assert len(again.cli_turns) == 1
    cli = again.cli_turns[0]
    assert cli.origin == "cli" and cli.input_keys == ()
    assert cli.result is not None and cli.result.provider_turn_id.startswith("agy-background:")
