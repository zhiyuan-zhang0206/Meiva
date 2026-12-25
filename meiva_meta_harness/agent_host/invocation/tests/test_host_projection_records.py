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
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnStatus,
    mask_keys,
)
from meiva_meta_harness.agent_host.invocation.provider.records.agy_record import (
    AgyTerminalReason,
    read_agy_turn_reply_with_work,
    scan_agy_record,
)
from meiva_meta_harness.agent_host.invocation.provider.records.claude_record import cli_turn_id
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn,
    read_projected_turn_for_inbox,
)
from meiva_meta_harness.agent_host.invocation.settlement.turn_rows import write_status_row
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
_CODEX_TURN_A = str(UUID(int=2))
_CODEX_TURN_B = str(UUID(int=3))


def _database() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    _ = conn.executescript(AGENT_DB.ddl)
    _ = conn.execute("BEGIN")
    return conn


def _fact(conn: sqlite3.Connection, key: str, text: str = "question") -> tuple[int, str]:
    request = InboundRequest(_AGENT, _USER, OperationKey(key), InboxKind.USER, text)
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


def test_claude_multi_turn_stores_both_turns_idempotently_and_normalizes_timestamps(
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
    follow = store_scan(conn, source, _CLAUDE_SESSION, now=_NOW)
    assert follow.written == tuple(turn.turn_key for turn in scan.turns)
    turns = [read_projected_turn_for_inbox(conn, inbox) for inbox in (first, second)]
    assert [turn and (turn.turn_key, turn.status) for turn in turns] == [
        (key, ProjectedTurnStatus.COMPLETED) for key in follow.written
    ]
    assert store_scan(conn, source, _CLAUDE_SESSION, now=_NOW).written == ()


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
    follow = store_scan(conn, source, _CLAUDE_SESSION, now=_NOW)
    assert follow.written == (scan.turns[0].turn_key,)
    first_turn = read_projected_turn_for_inbox(conn, first)
    second_turn = read_projected_turn_for_inbox(conn, second)
    assert first_turn is not None and second_turn is not None
    assert first_turn.turn_key == second_turn.turn_key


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
    follow = store_scan(conn, source, _CLAUDE_SESSION, now=_NOW)
    assert len(follow.written) == 1 and len(follow.gaps) == 1
    assert read_projected_turn_for_inbox(conn, good) is not None
    assert read_projected_turn_for_inbox(conn, bad) is None
    assert stored_gap_refs(conn) == [gap.source_ref for gap in follow.gaps]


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
    follow = store_scan(conn, source, _CLAUDE_SESSION, now=_NOW)
    assert follow.written == (
        f"claude_code:{_CLAUDE_SESSION}:{cli_turn_id(_CLAUDE_SESSION, 'own-prompt')}",
    )
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None
    assert stored.result.provider_turn_id == cli_turn_id(_CLAUDE_SESSION, "own-prompt")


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
    follow = store_scan(conn, source, _CODEX_SESSION, now=_NOW)
    assert follow.written == (
        f"codex:{_CODEX_SESSION}:{_CODEX_TURN_A}",
        f"codex:{_CODEX_SESSION}:{_CODEX_TURN_B}",
    )
    turns = [read_projected_turn_for_inbox(conn, inbox) for inbox in (first, second, steer)]
    assert [turn and (turn.turn_key, turn.status) for turn in turns] == [
        (key, ProjectedTurnStatus.COMPLETED)
        for key in (follow.written[0], follow.written[1], follow.written[1])
    ]
    assert store_scan(conn, source, _CODEX_SESSION, now=_NOW).written == ()


def test_codex_open_turn_and_duplicate_stop_gap(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".codex", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{_CODEX_SESSION}.jsonl"
    conn = _database()
    _, open_key = _fact(conn, "codex-open")
    good_inbox, good_key = _fact(conn, "codex-good")
    bad_inbox, bad_key = _fact(conn, "codex-bad")
    _write_codex(path, _codex_turn_rows(_CODEX_SESSION, _CODEX_TURN_A, [open_key], stop=False))
    source = ExternalRecordSource("codex", home, workspace)
    alive = scan_external_record(source, _CODEX_SESSION, (open_key,), now=_NOW, writer_alive=True)
    assert alive.turns == () and not alive.gaps
    rows = [
        _codex_turn_rows(_CODEX_SESSION, _CODEX_TURN_A, [good_key]),
        _codex_turn_rows(_CODEX_SESSION, _CODEX_TURN_B, [bad_key], duplicate_stop=True),
    ]
    rows = [row for turn_rows in rows for row in turn_rows]
    _write_codex(path, rows)
    scan = scan_external_record(source, _CODEX_SESSION, (good_key, bad_key), now=_NOW)
    assert len(scan.turns) == 1 and scan.turns[0].input_keys == (good_key,)
    assert len(scan.gaps) == 1
    _ = store_scan(conn, source, _CODEX_SESSION, now=_NOW)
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


def test_agy_multi_turn_keeps_each_turn(tmp_path: Path) -> None:
    conn, source, first_fact, second_fact = _agy_two_turn_fixture(tmp_path)
    first, first_key = first_fact
    second, second_key = second_fact
    scan = scan_external_record(source, _AGY_SESSION, (first_key, second_key), now=_NOW)
    assert len(scan.turns) == 2 and not scan.gaps
    first_turn = next(turn for turn in scan.turns if turn.input_keys == (first_key,))
    second_turn = next(turn for turn in scan.turns if turn.input_keys == (second_key,))
    assert first_turn.turn_key != second_turn.turn_key
    follow = store_scan(conn, source, _AGY_SESSION, now=_NOW)
    assert set(follow.written) == {first_turn.turn_key, second_turn.turn_key}
    stored_first = read_projected_turn_for_inbox(conn, first)
    stored_second = read_projected_turn_for_inbox(conn, second)
    assert stored_first is not None and stored_second is not None
    assert (stored_first.turn_key, stored_second.turn_key) == (
        first_turn.turn_key,
        second_turn.turn_key,
    )
    assert store_scan(conn, source, _AGY_SESSION, now=_NOW).written == ()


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
    follow = store_scan(conn, source, _AGY_SESSION, now=_NOW)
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
    _ = store_scan(conn, source, _AGY_SESSION, now=_NOW)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED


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
    follow = store_scan(conn, source, _AGY_SESSION, now=_NOW)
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
    follow = store_scan(conn, source, _AGY_SESSION, now=_NOW)
    assert follow.written == (f"antigravity:{_AGY_SESSION}:agy:{offsets[0]}",)
    assert read_projected_turn_for_inbox(conn, good) is not None
    assert read_projected_turn_for_inbox(conn, bad) is None
    (gap,) = follow.gaps
    assert gap.source_ref == f"agy:turn:agy:{offsets[2]}"
    assert "invalid stop reason" in gap.detail
    assert stored_gap_refs(conn) == [gap.source_ref for gap in follow.gaps]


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
    follow = store_scan(conn, source, _AGY_SESSION, now=_NOW, live_stop_reasons=live)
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


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("Incorrect API key provided: sk-proj-ab*****wxyz", "Incorrect API key provided: ***"),
        ("bad header Authorization: Bearer abc.def-ghi", "bad header Authorization: ***"),
        ("skipping the task: limit resets at 5 pm", "skipping the task: limit resets at 5 pm"),
        (None, None),
    ],
)
def test_a_providers_text_is_shown_without_the_keys_it_quotes(
    text: str | None, shown: str | None
) -> None:
    assert mask_keys(text) == shown


def _agy_error_row(error: str, *, step: int) -> dict[str, object]:
    return {
        "step_index": step,
        "type": "ERROR_MESSAGE",
        "source": "SYSTEM",
        "status": "DONE",
        "error": error,
        "created_at": "2026-12-12T12:00:02Z",
    }


def _agy_failed_planner_row(*, step: int) -> dict[str, object]:
    return {
        "step_index": step,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "ERROR",
        "content": "",
        "created_at": "2026-12-12T12:00:01Z",
    }


def _agy_system_notice_row(*, step: int) -> dict[str, object]:
    return {
        "step_index": step,
        "type": "SYSTEM_MESSAGE",
        "source": "SYSTEM",
        "status": "DONE",
        "content": (
            "<SYSTEM_MESSAGE>\n"
            "[Message] timestamp=2026-12-12T12:00:00Z sender=bg/task-1 priority=normal "
            'content=Task id "bg/task-1" finished with result: Command exited with code 0.\n'
            "</SYSTEM_MESSAGE>"
        ),
        "created_at": "2026-12-12T12:00:00Z",
    }


def _agy_env(tmp_path: Path) -> tuple[Path, Path, Path, sqlite3.Connection]:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(_AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    return home, workspace, path, _database()


def _materialise_status_notes(conn: sqlite3.Connection, turn_keys: tuple[str, ...]) -> None:
    for turn_key in turn_keys:
        if (turn := read_projected_turn(conn, turn_key)) is not None:
            write_status_row(conn, turn, None)


def _status_failed_notes(conn: sqlite3.Connection) -> list[str]:
    rows: list[tuple[str]] = conn.execute(
        "SELECT payload FROM timeline_items WHERE source = 'status:failed' ORDER BY seq"
    ).fetchall()
    return [payload for (payload,) in rows]


def _agy_reply(home: Path, key: str | None) -> tuple[str | None, list[str]]:
    keys = () if key is None else (key,)
    analysis, scan = scan_agy_record(home, _AGY_SESSION, keys, now=_NOW, writer_alive=False)
    assert analysis is not None and not scan.gaps
    (observed,) = scan.turns
    assert observed.status is ProjectedTurnStatus.COMPLETED
    assert observed.failure_detail is None
    evidence = read_agy_turn_reply_with_work(
        analysis,
        observed.result.provider_turn_id,
        key,
        project_reply=lambda blocks: "\n".join(blocks) or None,
    )
    assert evidence is not None
    reply, work = evidence
    return reply, [item.payload for item in work if item.kind == "assistant_message"]


def test_agy_transient_api_error_recovers_with_reply_and_no_status_failed_note(
    tmp_path: Path,
) -> None:
    home, workspace, path, conn = _agy_env(tmp_path)
    inbox_id, key = _fact(conn, "agy-transient-retry", "check ci")
    rows: list[dict[str, object]] = [
        _agy_input_row(key, "check ci", step=0),
        _agy_planner_row("", step=1, tool_calls=[{"name": "run_command", "args": {"cmd": "ok"}}]),
        {"step_index": 2, "type": "GENERIC", "source": "MODEL", "status": "DONE", "content": "ok"},
        _agy_error_row("API error (attempt 1): request failed: connection reset by peer", step=3),
        _agy_planner_row("MEIVA_DISPLAY_TO_USER\nrecovered cleanly", step=4),
    ]
    offsets = _write_agy(path, rows)
    _bind_agy(path, [(rows[0], offsets[0], key)])
    reply, _ = _agy_reply(home, key)
    assert reply == "MEIVA_DISPLAY_TO_USER\nrecovered cleanly"
    follow = store_scan(
        conn, ExternalRecordSource("antigravity", home, workspace), _AGY_SESSION, now=_NOW
    )
    _materialise_status_notes(conn, follow.written)
    assert not follow.gaps
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED
    assert _status_failed_notes(conn) == []


def test_agy_failed_planner_then_error_then_done_projects_without_gap(tmp_path: Path) -> None:
    home, workspace, path, conn = _agy_env(tmp_path)
    inbox_id, key = _fact(conn, "agy-planner-error-recover", "summarize")
    rows = [
        _agy_input_row(key, "summarize", step=0),
        _agy_failed_planner_row(step=1),
        _agy_error_row("API error (attempt 1): stream idle timeout (5m0s)", step=2),
        _agy_planner_row("MEIVA_DISPLAY_TO_USER\nfinal visible answer", step=3),
    ]
    offsets = _write_agy(path, rows)
    _bind_agy(path, [(rows[0], offsets[0], key)])
    reply, assistant_items = _agy_reply(home, key)
    assert reply == "MEIVA_DISPLAY_TO_USER\nfinal visible answer"
    assert assistant_items == ["MEIVA_DISPLAY_TO_USER\nfinal visible answer"]
    follow = store_scan(
        conn, ExternalRecordSource("antigravity", home, workspace), _AGY_SESSION, now=_NOW
    )
    _materialise_status_notes(conn, follow.written)
    assert not follow.gaps
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED
    assert _status_failed_notes(conn) == []


def test_agy_exhausted_retries_report_last_error_and_do_not_absorb_next_input(
    tmp_path: Path,
) -> None:
    home, workspace, path, conn = _agy_env(tmp_path)
    first_id, first_key = _fact(conn, "agy-exhaust-1", "first")
    second_id, second_key = _fact(conn, "agy-exhaust-2", "second")
    rows = [
        _agy_input_row(first_key, "first", step=0),
        _agy_error_row("API error (attempt 1): connection reset", step=1),
        _agy_error_row("API error (attempt 2): connection reset", step=2),
        _agy_error_row("API error (attempt 3): connection reset", step=3),
        _agy_input_row(second_key, "second", step=4),
        _agy_planner_row("MEIVA_DISPLAY_TO_USER\nsecond succeeded", step=5),
    ]
    offsets = _write_agy(path, rows)
    _bind_agy(path, [(rows[0], offsets[0], first_key), (rows[4], offsets[4], second_key)])
    source = ExternalRecordSource("antigravity", home, workspace)
    follow = store_scan(conn, source, _AGY_SESSION, now=_NOW, writer_alive=False)
    _materialise_status_notes(conn, follow.written)
    assert not follow.gaps
    first_turn = read_projected_turn_for_inbox(conn, first_id)
    second_turn = read_projected_turn_for_inbox(conn, second_id)
    assert first_turn is not None and first_turn.status is ProjectedTurnStatus.FAILED
    assert first_turn.failure_detail == "API error (attempt 3): connection reset"
    assert second_turn is not None and second_turn.status is ProjectedTurnStatus.COMPLETED
    assert _status_failed_notes(conn) == ["API error (attempt 3): connection reset"]


def test_agy_trailing_error_stays_open_when_writer_alive_and_fails_when_stopped(
    tmp_path: Path,
) -> None:
    home, workspace, path, conn = _agy_env(tmp_path)
    inbox_id, key = _fact(conn, "agy-trailing-error", "hello")
    rows = [
        _agy_input_row(key, "hello", step=0),
        _agy_error_row("Individual quota reached.", step=1),
    ]
    offsets = _write_agy(path, rows)
    _bind_agy(path, [(rows[0], offsets[0], key)])
    source = ExternalRecordSource("antigravity", home, workspace)
    alive_follow = store_scan(conn, source, _AGY_SESSION, now=_NOW, writer_alive=True)
    _materialise_status_notes(conn, alive_follow.written)
    assert not alive_follow.gaps and alive_follow.written == ()
    assert read_projected_turn_for_inbox(conn, inbox_id) is None
    assert _status_failed_notes(conn) == []

    stopped_follow = store_scan(conn, source, _AGY_SESSION, now=_NOW, writer_alive=False)
    _materialise_status_notes(conn, stopped_follow.written)
    assert not stopped_follow.gaps
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.FAILED
    assert stored.failure_detail == "Individual quota reached."
    assert _status_failed_notes(conn) == ["Individual quota reached."]


def test_agy_background_failed_planner_recovers_without_gap(tmp_path: Path) -> None:
    home, _, path, _ = _agy_env(tmp_path)
    rows = [
        _agy_system_notice_row(step=0),
        _agy_failed_planner_row(step=1),
        _agy_error_row("API error (attempt 1): stream idle timeout", step=2),
        _agy_planner_row("MEIVA_HIDE_FROM_USER\nbackground done", step=3),
    ]
    _ = _write_agy(path, rows)
    reply, _ = _agy_reply(home, None)
    assert reply == "MEIVA_HIDE_FROM_USER\nbackground done"
