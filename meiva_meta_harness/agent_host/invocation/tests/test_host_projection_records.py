from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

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
    ExternalRecordReader,
    ExternalRecordSource,
    follow_external_record,
    scan_external_record,
)
from meiva_meta_harness.agent_host.invocation.host_turn_projection import (
    read_projected_reply,
    read_projected_work,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnFailure,
    ProjectedTurnStatus,
)
from meiva_meta_harness.agent_host.invocation.provider.agy_record import AgyTerminalReason
from meiva_meta_harness.agent_host.invocation.provider.claude_record import cli_turn_id
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    attach_projected_reply_publication,
    has_projected_reply,
    read_projected_turn,
    read_projected_turn_for_inbox,
    read_projection_gaps,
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
_CODEX_TURN_A = str(UUID(int=2))
_CODEX_TURN_B = str(UUID(int=3))


def _database() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    _ = conn.executescript(AGENT_DB.ddl)
    _ = conn.execute("BEGIN")
    return conn


def _fact(conn: sqlite3.Connection, key: str, text: str = "question") -> tuple[int, str]:
    request = InboundRequest(_AGENT, _USER, OperationKey(key), "chat", text)
    receipt = insert_inbound(conn, request, digest=request_digest(request))
    return receipt.inbox_id, receipt.inbox_operation_id


def _claude_row(
    kind: str,
    uuid: str,
    parent: str | None,
    text: str,
    *,
    message_id: str = "",
    stop_reason: str | None = None,
    timestamp: str = "2026-12-17T00:00:00Z",
    session: str = _CLAUDE_SESSION,
    **extra: object,
) -> dict[str, object]:
    content: list[dict[str, object]] = [{"type": "text", "text": text}]
    message: dict[str, object] = {"role": kind, "content": content}
    if kind == "assistant":
        message |= {
            "id": message_id,
            "model": "claude-sonnet-5-5",
            "stop_reason": stop_reason,
        }
    return {
        "type": kind,
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": session,
        "isSidechain": False,
        "timestamp": timestamp,
        "message": message,
    } | extra


def _claude_record(home: Path, workspace: Path, rows: list[dict[str, object]]) -> None:
    path = project_record_path(home, workspace, _CLAUDE_SESSION)
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _claude_turn(
    key: str,
    *,
    answer: str,
    prompt_id: str | None = None,
    timestamp: str = "2026-12-17T00:00:00Z",
    session: str = _CLAUDE_SESSION,
) -> list[dict[str, object]]:
    opening = key_uuid(key)
    opening_row = _claude_row(
        "user",
        opening,
        None,
        "question",
        timestamp=timestamp,
        session=session,
    )
    if prompt_id is not None:
        opening_row["promptId"] = prompt_id
    return [
        opening_row,
        _claude_row(
            "assistant",
            f"close-{opening}",
            opening,
            f"MEIVA_DISPLAY_TO_USER\n{answer}",
            message_id=f"msg-{opening}",
            stop_reason="end_turn",
            timestamp=timestamp,
            session=session,
        ),
    ]


def test_claude_multi_turn_reads_both_turns_idempotently_and_normalizes_timestamps(
    tmp_path: Path,
) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = _database()
    first, first_key = _fact(conn, "claude-first", "first")
    second, second_key = _fact(conn, "claude-second", "second")
    rows: list[dict[str, object]] = [
        *_claude_turn(first_key, answer="first answer", timestamp="2026-12-17T00:00:00"),
        *_claude_turn(second_key, answer="second answer"),
    ]
    _claude_record(home, workspace, rows)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = scan_external_record(source, _CLAUDE_SESSION, (first_key, second_key), now=_NOW)
    assert len(scan.turns) == 2 and not scan.gaps
    assert scan.turns[0].started_at == "2026-12-17T00:00:00+00:00"
    follow = follow_external_record(conn, source, _CLAUDE_SESSION, now=_NOW)
    assert follow.written == tuple(turn.turn_key for turn in scan.turns)
    for inbox_id, _operation in ((first, first_key), (second, second_key)):
        stored = read_projected_turn_for_inbox(conn, inbox_id)
        assert stored is not None
        assert stored.status is ProjectedTurnStatus.COMPLETED
        _ = attach_projected_reply_publication(
            conn,
            stored,
            mode="prefix",
            created_at=_NOW,
        )
    reader = ExternalRecordReader(conn, {"claude_code": source})
    assert read_projected_reply(conn, first, reader) == "first answer"
    assert read_projected_reply(conn, second, reader) == "second answer"
    assert follow_external_record(conn, source, _CLAUDE_SESSION, now=_NOW).written == ()


def test_claude_merged_send_uuids_attribute_every_wire_id(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = _database()
    first, first_key = _fact(conn, "merged-send-first", "first")
    second, second_key = _fact(conn, "merged-send-second", "second")
    opening = key_uuid(first_key)
    rows = [
        _claude_row(
            "user",
            opening,
            None,
            "first\nsecond",
            mergedSendUuids=[key_uuid(second_key)],
        ),
        _claude_row(
            "assistant",
            "final-row",
            opening,
            "MEIVA_DISPLAY_TO_USER\nmerged answer",
            message_id="msg-merged",
            stop_reason="end_turn",
        ),
    ]
    _claude_record(home, workspace, rows)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = scan_external_record(source, _CLAUDE_SESSION, (first_key, second_key), now=_NOW)
    assert len(scan.turns) == 1 and not scan.gaps
    assert scan.turns[0].input_keys == (first_key, second_key)
    follow = follow_external_record(conn, source, _CLAUDE_SESSION, now=_NOW)
    assert follow.written == (scan.turns[0].turn_key,)
    first_turn = read_projected_turn_for_inbox(conn, first)
    second_turn = read_projected_turn_for_inbox(conn, second)
    assert first_turn is not None and second_turn is not None
    assert first_turn.turn_key == second_turn.turn_key
    _ = attach_projected_reply_publication(
        conn,
        first_turn,
        mode="prefix",
        created_at=_NOW,
    )
    reader = ExternalRecordReader(conn, {"claude_code": source})
    assert read_projected_reply(conn, first, reader) == "merged answer"
    assert read_projected_reply(conn, second, reader) == "merged answer"
    work = read_projected_work(conn, first, reader)
    assert work is not None and work[0] == "merged answer"
    assert read_projected_work(conn, second, reader) == work
    assert has_projected_reply(conn, first) and has_projected_reply(conn, second)


def test_claude_open_turn_waits_for_writer_then_projects_interrupted(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = _database()
    inbox_id, operation_id = _fact(conn, "claude-open")
    opening = key_uuid(operation_id)
    _claude_record(
        home,
        workspace,
        [_claude_row("user", opening, None, "hello", promptId="open-turn")],
    )
    source = ExternalRecordSource("claude_code", home, workspace)
    alive = scan_external_record(
        source, _CLAUDE_SESSION, (operation_id,), now=_NOW, writer_alive=True
    )
    assert alive.turns == () and not alive.gaps
    follow = follow_external_record(conn, source, _CLAUDE_SESSION, now=_NOW, writer_alive=False)
    assert len(follow.written) == 1
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None
    assert stored.status is ProjectedTurnStatus.INTERRUPTED
    assert stored.failure_reason is ProjectedTurnFailure.INTERRUPTED
    assert stored.result.provider_turn_id == key_uuid(operation_id)


def test_claude_gap_with_a_valid_turn_keeps_the_valid_turn(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = _database()
    good, good_key = _fact(conn, "claude-good")
    bad, bad_key = _fact(conn, "claude-bad")
    bad_opening = key_uuid(bad_key)
    rows = [
        *_claude_turn(good_key, answer="good"),
        _claude_row(
            "user",
            bad_opening,
            None,
            "bad",
            promptId="bad-prompt",
            timestamp="2026-12-17T00:01:00Z",
        ),
        _claude_row(
            "assistant",
            "bad-close",
            bad_opening,
            "MEIVA_DISPLAY_TO_USER\nbad",
            message_id="msg-bad",
            stop_reason="end_turn",
            timestamp="2026-12-17T00:01:01Z",
            session="11111111-1111-4111-8111-111111111111",
            promptId="bad-prompt",
        ),
    ]
    _claude_record(home, workspace, rows)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = scan_external_record(source, _CLAUDE_SESSION, (good_key, bad_key), now=_NOW)
    assert len(scan.turns) == 1 and scan.turns[0].input_keys == (good_key,)
    assert len(scan.gaps) == 1
    follow = follow_external_record(conn, source, _CLAUDE_SESSION, now=_NOW)
    assert len(follow.written) == 1 and len(follow.gaps) == 1
    assert read_projected_turn_for_inbox(conn, good) is not None
    assert read_projected_turn_for_inbox(conn, bad) is None
    assert len(read_projection_gaps(conn, harness="claude_code", session_id=_CLAUDE_SESSION)) == 1


def test_corrupted_record_reads_return_none(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = _database()
    inbox_id, operation_id = _fact(conn, "claude-corrupt")
    _claude_record(home, workspace, _claude_turn(operation_id, answer="answer"))
    source = ExternalRecordSource("claude_code", home, workspace)
    _ = follow_external_record(conn, source, _CLAUDE_SESSION, now=_NOW)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None
    _ = attach_projected_reply_publication(
        conn,
        stored,
        mode="prefix",
        created_at=_NOW,
    )
    path = project_record_path(home, workspace, _CLAUDE_SESSION)
    _ = path.write_text("not json\n", encoding="utf-8")
    reader = ExternalRecordReader(conn, {"claude_code": source})
    assert read_projected_reply(conn, inbox_id, reader) is None
    assert read_projected_work(conn, inbox_id, reader) is None


def test_claude_cli_origin_turn_that_absorbs_an_input_is_projected_with_cli_identity(
    tmp_path: Path,
) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = _database()
    inbox_id, operation_id = _fact(conn, "claude-absorbed")
    rows: list[dict[str, object]] = [
        {
            **_claude_row(
                "user",
                "own-open",
                None,
                "<task-notification>done</task-notification>",
                promptId="own-prompt",
                origin={"kind": "task-notification"},
            ),
        },
        {
            "type": "attachment",
            "uuid": "queued-row",
            "parentUuid": "own-open",
            "sessionId": _CLAUDE_SESSION,
            "isSidechain": False,
            "timestamp": "2026-12-17T00:00:01Z",
            "attachment": {
                "type": "queued_command",
                "prompt": "steered",
                "source_uuid": key_uuid(operation_id),
                "commandMode": "prompt",
            },
        },
        _claude_row(
            "assistant",
            "own-close",
            "queued-row",
            "MEIVA_DISPLAY_TO_USER\nabsorbed answer",
            message_id="msg-own",
            stop_reason="end_turn",
            timestamp="2026-12-17T00:00:02Z",
        ),
    ]
    _claude_record(home, workspace, rows)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = scan_external_record(source, _CLAUDE_SESSION, (operation_id,), now=_NOW)
    assert len(scan.turns) == 1 and not scan.gaps
    assert scan.turns[0].origin == "harness"
    assert scan.turns[0].input_keys == (operation_id,)
    follow = follow_external_record(conn, source, _CLAUDE_SESSION, now=_NOW)
    assert follow.written == (
        f"claude_code:{_CLAUDE_SESSION}:{cli_turn_id(_CLAUDE_SESSION, 'own-prompt')}",
    )
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None
    assert stored.result.provider_turn_id == cli_turn_id(_CLAUDE_SESSION, "own-prompt")
    _ = attach_projected_reply_publication(
        conn,
        stored,
        mode="prefix",
        created_at=_NOW,
    )
    reader = ExternalRecordReader(conn, {"claude_code": source})
    assert read_projected_reply(conn, inbox_id, reader) == "absorbed answer"


def _codex_row(kind: str, **payload: object) -> dict[str, object]:
    return {"type": kind, "timestamp": "2026-12-12T00:00:00Z", "payload": payload}


def _codex_turn_rows(
    session: str, turn: str, keys: list[str], *, stop: bool = True, duplicate_stop: bool = False
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = [
        _codex_row("session_meta", id=session),
        _codex_event(
            "task_started",
            root_turn_id=turn,
            turn_id=turn,
            turn_attribution={
                "turn_id": turn,
                "root_turn_id": turn,
                "parent_turn_id": None,
                "turn_trigger": None,
            },
        ),
    ]
    rows.extend(
        _codex_event(
            "item_completed",
            started_at_ms=1,
            completed_at_ms=2,
            turn_id=turn,
            thread_id=session,
            item={
                "type": "UserMessage",
                "id": f"input-{key}",
                "client_id": key,
                "content": [{"type": "text", "text": f"question {key}"}],
            },
        )
        for key in keys
    )
    if stop:
        rows.extend(
            [
                _codex_event(
                    "item_completed",
                    started_at_ms=3,
                    completed_at_ms=4,
                    turn_id=turn,
                    thread_id=session,
                    item={
                        "type": "AgentMessage",
                        "id": f"reply-{turn}",
                        "phase": "final_answer",
                        "content": [{"type": "Text", "text": f"answer {turn}"}],
                    },
                ),
                _codex_event(
                    "task_complete",
                    turn_id=turn,
                    root_turn_id=turn,
                    last_agent_message=f"MEIVA_DISPLAY_TO_USER\nanswer {turn}",
                ),
            ]
        )
        if duplicate_stop:
            rows.append(
                _codex_event(
                    "task_complete",
                    turn_id=turn,
                    root_turn_id=turn,
                    last_agent_message=f"MEIVA_DISPLAY_TO_USER\nanswer {turn}",
                )
            )
    return rows


def _codex_event(kind: str, **payload: object) -> dict[str, object]:
    return _codex_row("event_msg", type=kind, **payload)


def _write_codex(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _verify_codex_steered_reads(
    conn: sqlite3.Connection,
    reader: ExternalRecordReader,
    facts: tuple[tuple[int, str], ...],
) -> None:
    for inbox_id, _primary_key in facts:
        stored = read_projected_turn_for_inbox(conn, inbox_id)
        assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED
        _ = attach_projected_reply_publication(conn, stored, mode="prefix", created_at=_NOW)
    (first, _), (second, _), (steer, _) = facts
    assert read_projected_reply(conn, first, reader) == f"answer {_CODEX_TURN_A}"
    assert read_projected_reply(conn, second, reader) == f"answer {_CODEX_TURN_B}"
    assert read_projected_reply(conn, steer, reader) == f"answer {_CODEX_TURN_B}"
    second_work = read_projected_work(conn, second, reader)
    assert second_work is not None and second_work[0] == f"answer {_CODEX_TURN_B}"
    assert read_projected_work(conn, steer, reader) == second_work


def test_codex_multi_turn_steered_inputs_and_idempotent_follow(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".codex", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_CODEX_SESSION}.jsonl"
    conn = _database()
    first, first_key = _fact(conn, "codex-first")
    second, second_key = _fact(conn, "codex-second")
    steer, steer_key = _fact(conn, "codex-steer")
    rows = [
        *_codex_turn_rows(_CODEX_SESSION, _CODEX_TURN_A, [first_key]),
        *_codex_turn_rows(_CODEX_SESSION, _CODEX_TURN_B, [second_key, steer_key]),
    ]
    _write_codex(path, rows)
    source = ExternalRecordSource("codex", home, workspace)
    scan = scan_external_record(
        source, _CODEX_SESSION, (first_key, second_key, steer_key), now=_NOW
    )
    assert len(scan.turns) == 2
    assert not scan.gaps
    steered_turn = next(turn for turn in scan.turns if turn.input_keys[:1] == (second_key,))
    assert steered_turn.input_keys == (second_key, steer_key)
    follow = follow_external_record(conn, source, _CODEX_SESSION, now=_NOW)
    assert follow.written == (
        f"codex:{_CODEX_SESSION}:{_CODEX_TURN_A}",
        f"codex:{_CODEX_SESSION}:{_CODEX_TURN_B}",
    )
    reader = ExternalRecordReader(conn, {"codex": source})
    _verify_codex_steered_reads(
        conn, reader, ((first, first_key), (second, second_key), (steer, second_key))
    )
    assert follow_external_record(conn, source, _CODEX_SESSION, now=_NOW).written == ()


def test_codex_open_turn_and_duplicate_stop_gap(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".codex", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_CODEX_SESSION}.jsonl"
    conn = _database()
    open_inbox, open_key = _fact(conn, "codex-open")
    good_inbox, good_key = _fact(conn, "codex-good")
    bad_inbox, bad_key = _fact(conn, "codex-bad")
    _write_codex(path, _codex_turn_rows(_CODEX_SESSION, _CODEX_TURN_A, [open_key], stop=False))
    source = ExternalRecordSource("codex", home, workspace)
    alive = scan_external_record(source, _CODEX_SESSION, (open_key,), now=_NOW, writer_alive=True)
    assert alive.turns == () and not alive.gaps
    _ = follow_external_record(conn, source, _CODEX_SESSION, now=_NOW, writer_alive=False)
    stored = read_projected_turn_for_inbox(conn, open_inbox)
    assert stored is not None and stored.status is ProjectedTurnStatus.INTERRUPTED
    assert stored.failure_reason is ProjectedTurnFailure.INTERRUPTED
    rows = [
        _codex_turn_rows(_CODEX_SESSION, _CODEX_TURN_A, [good_key]),
        _codex_turn_rows(_CODEX_SESSION, _CODEX_TURN_B, [bad_key], duplicate_stop=True),
    ]
    rows = [row for turn_rows in rows for row in turn_rows]
    _write_codex(path, rows)
    scan = scan_external_record(source, _CODEX_SESSION, (good_key, bad_key), now=_NOW)
    assert len(scan.turns) == 1 and scan.turns[0].input_keys == (good_key,)
    assert len(scan.gaps) == 1
    _ = follow_external_record(conn, source, _CODEX_SESSION, now=_NOW, rebuild=True)
    assert read_projected_turn_for_inbox(conn, good_inbox) is not None
    assert read_projected_turn_for_inbox(conn, bad_inbox) is None


def _agy_input_row(key: str, prompt: str, *, step: int = 0) -> dict[str, object]:
    return {
        "step_index": step,
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>",
        "created_at": "2026-12-12T12:00:00Z",
    }


def _agy_planner_row(
    content: str, *, step: int = 1, tool_calls: object = None
) -> dict[str, object]:
    return {
        "step_index": step,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "content": content,
        "created_at": "2026-12-12T12:00:01Z",
    } | ({"tool_calls": tool_calls} if tool_calls is not None else {})


def _write_agy(path: Path, rows: list[dict[str, object]]) -> list[int]:
    offsets: list[int] = []
    data = b""
    for row in rows:
        offsets.append(len(data))
        data += (json.dumps(row) + "\n").encode()
    _ = path.write_bytes(data)
    return offsets


def _bind_agy(path: Path, bindings: list[tuple[dict[str, object], int, str]]) -> None:
    ledger = inputs_path(path)
    for row, offset, key in bindings:
        body = request_body(str(row["content"]))
        assert body is not None
        record_sent_input(
            ledger, key=key, min_offset=0, text_sha256=text_sha256(body), image_count=0
        )
        record_bound_inputs(ledger, {offset: BoundInput(key, offset, input_row_digest(row))})


def _agy_two_turn_fixture(
    tmp_path: Path,
) -> tuple[sqlite3.Connection, ExternalRecordSource, tuple[int, str], tuple[int, str]]:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(_AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = _database()
    first, first_key = _fact(conn, "agy-first", "first")
    second, second_key = _fact(conn, "agy-second", "second")
    rows = [
        _agy_input_row(first_key, "first", step=0),
        _agy_planner_row("MEIVA_DISPLAY_TO_USER\nfirst reply", step=1),
        _agy_input_row(second_key, "second", step=2),
        _agy_planner_row("MEIVA_DISPLAY_TO_USER\nsecond reply", step=3),
    ]
    offsets = _write_agy(path, rows)
    _bind_agy(
        path,
        [
            (rows[0], offsets[0], first_key),
            (rows[2], offsets[2], second_key),
        ],
    )
    source = ExternalRecordSource("antigravity", home, workspace)
    return conn, source, (first, first_key), (second, second_key)


def test_agy_multi_turn_reads_older_turn(tmp_path: Path) -> None:
    conn, source, first_fact, second_fact = _agy_two_turn_fixture(tmp_path)
    first, first_key = first_fact
    second, second_key = second_fact
    scan = scan_external_record(source, _AGY_SESSION, (first_key, second_key), now=_NOW)
    assert len(scan.turns) == 2 and not scan.gaps
    first_turn = next(turn for turn in scan.turns if turn.input_keys == (first_key,))
    second_turn = next(turn for turn in scan.turns if turn.input_keys == (second_key,))
    assert first_turn.turn_key != second_turn.turn_key
    follow = follow_external_record(conn, source, _AGY_SESSION, now=_NOW)
    assert set(follow.written) == {first_turn.turn_key, second_turn.turn_key}
    stored_first = read_projected_turn_for_inbox(conn, first)
    assert stored_first is not None
    _ = attach_projected_reply_publication(
        conn,
        stored_first,
        mode="prefix",
        created_at=_NOW,
    )
    stored_second = read_projected_turn_for_inbox(conn, second)
    assert stored_second is not None
    _ = attach_projected_reply_publication(
        conn,
        stored_second,
        mode="prefix",
        created_at=_NOW,
    )
    reader = ExternalRecordReader(conn, {"antigravity": source})
    assert read_projected_reply(conn, first, reader) == "first reply"
    assert read_projected_reply(conn, second, reader) == "second reply"


def test_agy_rebuild_preserves_the_publication_binding(tmp_path: Path) -> None:
    conn, source, first_fact, second_fact = _agy_two_turn_fixture(tmp_path)
    first, _first_key = first_fact
    second, _second_key = second_fact
    _ = follow_external_record(conn, source, _AGY_SESSION, now=_NOW)
    stored_first = read_projected_turn_for_inbox(conn, first)
    stored_second = read_projected_turn_for_inbox(conn, second)
    assert stored_first is not None and stored_second is not None
    publication = attach_projected_reply_publication(
        conn,
        stored_first,
        mode="prefix",
        created_at=_NOW,
    )
    _ = attach_projected_reply_publication(conn, stored_second, mode="prefix", created_at=_NOW)
    rebuilt = follow_external_record(conn, source, _AGY_SESSION, now=_NOW, rebuild=True)
    assert set(rebuilt.written) == {stored_first.turn_key, stored_second.turn_key}
    stored_after = read_projected_turn(conn, stored_first.turn_key)
    assert stored_after is not None and stored_after.reply_item_id == publication.reply_item_id
    reader = ExternalRecordReader(conn, {"antigravity": source})
    assert read_projected_reply(conn, first, reader) == "first reply"
    assert follow_external_record(conn, source, _AGY_SESSION, now=_NOW).written == ()


def test_agy_steered_inputs_open_turn_and_non_background_message(tmp_path: Path) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(_AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = _database()
    first, first_key = _fact(conn, "agy-steer-first")
    second, second_key = _fact(conn, "agy-steer-second")
    rows = [
        _agy_input_row(first_key, "first", step=0),
        _agy_input_row(second_key, "second", step=1),
        _agy_planner_row("MEIVA_DISPLAY_TO_USER\nsteered reply", step=2),
    ]
    offsets = _write_agy(path, rows)
    _bind_agy(
        path,
        [
            (rows[0], offsets[0], first_key),
            (rows[1], offsets[1], second_key),
        ],
    )
    source = ExternalRecordSource("antigravity", home, workspace)
    scan = scan_external_record(source, _AGY_SESSION, (first_key, second_key), now=_NOW)
    assert len(scan.turns) == 1 and not scan.gaps
    assert scan.turns[0].input_keys == (first_key, second_key)
    follow = follow_external_record(conn, source, _AGY_SESSION, now=_NOW)
    assert len(follow.written) == 1
    assert read_projected_turn_for_inbox(conn, first) == read_projected_turn_for_inbox(conn, second)

    _ = path.write_text(
        "".join(
            json.dumps(row) + "\n"
            for row in (
                {
                    "type": "SYSTEM_MESSAGE",
                    "status": "DONE",
                    "source": "SYSTEM",
                    "content": "<SYSTEM_MESSAGE>\nReminder: work efficiently.\n</SYSTEM_MESSAGE>",
                },
                _agy_planner_row("MEIVA_DISPLAY_TO_USER\nno turn", step=3),
            )
        ),
        encoding="utf-8",
    )
    ignored = scan_external_record(source, _AGY_SESSION, (), now=_NOW)
    assert ignored.turns == ()


@pytest.mark.parametrize("opener_bound", [True, False], ids=["forgotten-key", "typed-in-cli"])
def test_agy_input_after_an_unanswered_foreign_input_opens_its_own_turn(
    tmp_path: Path, opener_bound: bool
) -> None:
    # An input the CLI never answered, which is not one of this host's inputs (bound to a key the
    # host no longer knows, or typed into the CLI), leaves an open turn. Our next input opens its
    # own turn instead of steering into that one.
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(_AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = _database()
    inbox_id, key = _fact(conn, "agy-after-foreign", "now")
    rows = [
        _agy_input_row("forgotten", "unanswered", step=0),
        _agy_input_row(key, "now", step=1),
        _agy_planner_row("MEIVA_DISPLAY_TO_USER\nreply", step=2),
    ]
    offsets = _write_agy(path, rows)
    foreign = [(rows[0], offsets[0], "forgotten")] if opener_bound else []
    _bind_agy(path, [*foreign, (rows[1], offsets[1], key)])
    source = ExternalRecordSource("antigravity", home, workspace)
    scan = scan_external_record(source, _AGY_SESSION, (key,), now=_NOW)
    assert not scan.gaps
    (turn,) = scan.turns
    assert turn.input_keys == (key,)
    assert turn.result.provider_turn_id == f"agy:{offsets[1]}"
    _ = follow_external_record(conn, source, _AGY_SESSION, now=_NOW)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED


def test_agy_open_turn_waits_for_writer_then_interrupts(tmp_path: Path) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    session = "0190a000-0000-4a83-83bc-9714f29a9033"
    path = transcript_paths(session, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = _database()
    inbox_id, operation_id = _fact(conn, "agy-open")
    open_rows = [
        _agy_input_row(operation_id, "hello", step=0),
        _agy_planner_row(
            "",
            step=1,
            tool_calls=[{"name": "run_command", "args": {"CommandLine": "true"}}],
        ),
    ]
    offsets = _write_agy(path, open_rows)
    _bind_agy(path, [(open_rows[0], offsets[0], operation_id)])
    source = ExternalRecordSource("antigravity", home, workspace)
    alive = scan_external_record(source, session, (operation_id,), now=_NOW, writer_alive=True)
    assert alive.turns == () and not alive.gaps
    dead = scan_external_record(source, session, (operation_id,), now=_NOW, writer_alive=False)
    assert len(dead.turns) == 1
    assert dead.turns[0].status is ProjectedTurnStatus.INTERRUPTED
    assert dead.turns[0].failure_reason is ProjectedTurnFailure.INTERRUPTED
    _ = follow_external_record(conn, source, session, now=_NOW)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.INTERRUPTED


def test_agy_invalid_timestamp_becomes_a_gap(tmp_path: Path) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(_AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = _database()
    inbox_id, operation_id = _fact(conn, "agy-bad-time")
    rows = [
        _agy_input_row(operation_id, "hello", step=0),
        _agy_planner_row("MEIVA_DISPLAY_TO_USER\nreply", step=1) | {"created_at": "not-a-time"},
    ]
    offsets = _write_agy(path, rows)
    _bind_agy(path, [(rows[0], offsets[0], operation_id)])
    source = ExternalRecordSource("antigravity", home, workspace)
    follow = follow_external_record(conn, source, _AGY_SESSION, now=_NOW)
    assert follow.written == ()
    assert len(follow.gaps) == 1
    assert read_projected_turn_for_inbox(conn, inbox_id) is None


def test_agy_malformed_stop_reason_gaps_only_its_turn(tmp_path: Path) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(_AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = _database()
    good, good_key = _fact(conn, "agy-good-stop", "first")
    bad, bad_key = _fact(conn, "agy-bad-stop", "second")
    rows = [
        _agy_input_row(good_key, "first", step=0),
        _agy_planner_row("MEIVA_DISPLAY_TO_USER\ngood reply", step=1),
        _agy_input_row(bad_key, "second", step=2),
        _agy_planner_row("MEIVA_DISPLAY_TO_USER\nbad stop reply", step=3)
        | {"stop_reason": "future_stop_reason"},
    ]
    offsets = _write_agy(path, rows)
    _bind_agy(
        path,
        [
            (rows[0], offsets[0], good_key),
            (rows[2], offsets[2], bad_key),
        ],
    )
    source = ExternalRecordSource("antigravity", home, workspace)
    follow = follow_external_record(conn, source, _AGY_SESSION, now=_NOW)
    assert follow.written == (f"antigravity:{_AGY_SESSION}:agy:{offsets[0]}",)
    assert read_projected_turn_for_inbox(conn, good) is not None
    assert read_projected_turn_for_inbox(conn, bad) is None
    (gap,) = follow.gaps
    assert gap.source_ref == f"agy:turn:agy:{offsets[2]}"
    assert "invalid stop reason" in gap.detail
    assert len(read_projection_gaps(conn, harness="antigravity", session_id=_AGY_SESSION)) == 1


def test_agy_live_stop_witness_overrides_invalid_record_stop_reason(tmp_path: Path) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(_AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = _database()
    inbox_id, operation_id = _fact(conn, "agy-live-stop", "hello")
    rows = [
        _agy_input_row(operation_id, "hello", step=0),
        _agy_planner_row("MEIVA_DISPLAY_TO_USER\nreply", step=1)
        | {"stop_reason": "future_stop_reason"},
    ]
    offsets = _write_agy(path, rows)
    _bind_agy(path, [(rows[0], offsets[0], operation_id)])
    source = ExternalRecordSource("antigravity", home, workspace)
    live: dict[str, AgyTerminalReason] = {f"agy:{offsets[0]}": "refusal"}
    follow = follow_external_record(conn, source, _AGY_SESSION, now=_NOW, live_stop_reasons=live)
    assert follow.written == (f"antigravity:{_AGY_SESSION}:agy:{offsets[0]}",)
    assert not follow.gaps
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED
    assert stored.result.provider_status == "refused"


def test_agy_legacy_input_with_missing_journal_fails_closed(tmp_path: Path) -> None:
    path = transcript_paths(_AGY_SESSION, home=tmp_path)[0]
    path.parent.mkdir(parents=True)
    key = "legacy"
    _ = _write_agy(
        path,
        [
            _agy_input_row(key, f"<!-- meiva-input:{text_sha256(key)} -->\nhello", step=0),
            _agy_planner_row("MEIVA_DISPLAY_TO_USER\nreply"),
        ],
    )
    source = ExternalRecordSource("antigravity", tmp_path)
    scan = scan_external_record(source, _AGY_SESSION, (key,), now=_NOW)
    assert scan.turns == ()
    (gap,) = scan.gaps
    assert gap.source_ref == "agy:turn:agy:0"
    assert gap.detail.startswith("FileNotFoundError:")


def test_agy_tampered_sent_proof_records_only_the_affected_turn_gap(tmp_path: Path) -> None:
    conn, source, first, second = _agy_two_turn_fixture(tmp_path)
    conn.close()
    path = transcript_paths(_AGY_SESSION, home=source.provider_home)[0]
    journal = inputs_path(path)
    original = journal.read_text()
    _ = journal.write_text(original.replace(text_sha256("first"), text_sha256("tampered")))
    scan = scan_external_record(source, _AGY_SESSION, (first[1], second[1]), now=_NOW)
    (good,) = scan.turns
    assert good.input_keys == (second[1],)
    (gap,) = scan.gaps
    assert gap.source_ref == "agy:turn:agy:0"
    assert gap.detail == "AgyHostRecordError: Antigravity input row does not match its journal"
