from __future__ import annotations

from pathlib import Path

import pytest

from base.lm.harness.claude.delivery import key_uuid
from mmhr.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
)
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedTurnStatus,
    mask_keys,
)
from mmhr.agent_host.invocation.provider.records.claude_record import cli_turn_id
from mmhr.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)
from mmhr.agent_host.invocation.tests.record_projection import (
    show_external_turn,
    store_scan,
    stored_gap_refs,
)
from mmhr.domain.timeline.v4_store import TimelineStoreV4

from .projection_fixture import (
    CLAUDE_SESSION,
    CODEX_SESSION,
    CODEX_TURN_A,
    CODEX_TURN_B,
    NOW,
    claude_record,
    claude_row,
    claude_text_row,
    claude_turn,
    codex_event,
    codex_row,
    database,
    fact,
    write_codex,
)


def test_claude_multi_turn_stores_both_turns_idempotently_and_normalizes_timestamps(
    tmp_path: Path,
) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = database()
    first, first_key = fact(conn, "claude-first", "first")
    second, second_key = fact(conn, "claude-second", "second")
    rows: list[dict[str, object]] = [
        *claude_turn(first_key, answer="first answer", timestamp="2026-12-17T00:00:00"),
        *claude_turn(second_key, answer="second answer"),
    ]
    _ = claude_record(home, workspace, rows)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = scan_external_record(source, CLAUDE_SESSION, (first_key, second_key), now=NOW)
    assert len(scan.turns) == 2 and not scan.gaps
    assert scan.turns[0].started_at == "2026-12-17T00:00:00+00:00"
    follow = store_scan(conn, source, CLAUDE_SESSION, now=NOW)
    assert follow.written == tuple(turn.turn_key for turn in scan.turns)
    turns = [read_projected_turn_for_inbox(conn, inbox) for inbox in (first, second)]
    assert [turn and (turn.turn_key, turn.status) for turn in turns] == [
        (key, ProjectedTurnStatus.COMPLETED) for key in follow.written
    ]
    assert store_scan(conn, source, CLAUDE_SESSION, now=NOW).written == ()


def test_claude_merged_send_uuids_attribute_every_wire_id(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = database()
    first, first_key = fact(conn, "merged-send-first", "first")
    second, second_key = fact(conn, "merged-send-second", "second")
    opening = key_uuid(first_key)
    rows = [
        claude_text_row(
            "user",
            opening,
            None,
            "first\nsecond",
            mergedSendUuids=[key_uuid(second_key)],
        ),
        claude_text_row(
            "assistant",
            "final-row",
            opening,
            "MEIVA_DISPLAY_TO_USER\nmerged answer",
            message_id="msg-merged",
            stop_reason="end_turn",
        ),
    ]
    _ = claude_record(home, workspace, rows)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = scan_external_record(source, CLAUDE_SESSION, (first_key, second_key), now=NOW)
    assert len(scan.turns) == 1 and not scan.gaps
    assert scan.turns[0].input_keys == (first_key, second_key)
    follow = store_scan(conn, source, CLAUDE_SESSION, now=NOW)
    assert follow.written == (scan.turns[0].turn_key,)
    first_turn = read_projected_turn_for_inbox(conn, first)
    second_turn = read_projected_turn_for_inbox(conn, second)
    assert first_turn is not None and second_turn is not None
    assert first_turn.turn_key == second_turn.turn_key


def test_claude_gap_with_a_valid_turn_keeps_the_valid_turn(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = database()
    good, good_key = fact(conn, "claude-good")
    bad, bad_key = fact(conn, "claude-bad")
    bad_opening = key_uuid(bad_key)
    rows = [
        *claude_turn(good_key, answer="good"),
        claude_text_row(
            "user",
            bad_opening,
            None,
            "bad",
            promptId="bad-prompt",
            timestamp="2026-12-17T00:01:00Z",
        ),
        claude_text_row(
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
    _ = claude_record(home, workspace, rows)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = scan_external_record(source, CLAUDE_SESSION, (good_key, bad_key), now=NOW)
    assert len(scan.turns) == 1 and scan.turns[0].input_keys == (good_key,)
    assert len(scan.gaps) == 1
    follow = store_scan(conn, source, CLAUDE_SESSION, now=NOW)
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
    conn = database()
    inbox_id, operation_id = fact(conn, "claude-absorbed")
    rows: list[dict[str, object]] = [
        {
            **claude_text_row(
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
            "sessionId": CLAUDE_SESSION,
            "isSidechain": False,
            "timestamp": "2026-12-17T00:00:01Z",
            "attachment": {
                "type": "queued_command",
                "prompt": "steered",
                "source_uuid": key_uuid(operation_id),
                "commandMode": "prompt",
            },
        },
        claude_text_row(
            "assistant",
            "own-close",
            "queued-row",
            "MEIVA_DISPLAY_TO_USER\nabsorbed answer",
            message_id="msg-own",
            stop_reason="end_turn",
            timestamp="2026-12-17T00:00:02Z",
        ),
    ]
    _ = claude_record(home, workspace, rows)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = scan_external_record(source, CLAUDE_SESSION, (operation_id,), now=NOW)
    assert len(scan.turns) == 1 and not scan.gaps
    assert scan.turns[0].origin == "harness"
    assert scan.turns[0].input_keys == (operation_id,)
    follow = store_scan(conn, source, CLAUDE_SESSION, now=NOW)
    assert follow.written == (
        f"claude_code:{CLAUDE_SESSION}:{cli_turn_id(CLAUDE_SESSION, 'own-prompt')}",
    )
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None
    assert stored.result.provider_turn_id == cli_turn_id(CLAUDE_SESSION, "own-prompt")


def test_claude_keeps_a_queued_input_between_work_and_reply(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = database()
    first, first_key = fact(conn, "claude-first")
    steer, steer_key = fact(conn, "claude-steer")
    first_uuid = key_uuid(first_key)
    rows: list[dict[str, object]] = [
        claude_text_row("user", first_uuid, None, "start"),
        claude_row(
            "assistant",
            "call",
            first_uuid,
            [{"type": "tool_use", "id": "call-id", "name": "Read", "input": {}}],
            message_id="model-before",
            stop_reason="tool_use",
        ),
        {
            "type": "attachment",
            "uuid": "queued",
            "parentUuid": "call",
            "sessionId": CLAUDE_SESSION,
            "isSidechain": False,
            "timestamp": "2026-12-17T00:00:01Z",
            "attachment": {
                "type": "queued_command",
                "prompt": "steered",
                "source_uuid": key_uuid(steer_key),
                "commandMode": "prompt",
            },
        },
        claude_row(
            "user",
            "result",
            "queued",
            [{"type": "tool_result", "tool_use_id": "call-id", "content": "read"}],
            message_id="result",
        ),
        claude_text_row(
            "assistant",
            "close",
            "result",
            "MEIVA_DISPLAY_TO_USER\nDone",
            message_id="model-after",
            stop_reason="end_turn",
        ),
    ]
    _ = claude_record(home, workspace, rows)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = scan_external_record(source, CLAUDE_SESSION, (first_key, steer_key), now=NOW)
    (observation,) = scan.turns
    assert observation.input_keys == (first_key, steer_key) and not scan.gaps
    _ = show_external_turn(conn, source, observation, now=NOW)
    assert [(row.kind.value, row.inbox_id) for row in TimelineStoreV4().read_page(conn).items] == [
        ("user_message", first),
        ("tool_call", None),
        ("tool_call_output", None),
        ("user_message", steer),
        ("assistant_message", None),
    ]


def _codex_turn_rows(
    session: str, turn: str, keys: list[str], *, stop: bool = True, duplicate_stop: bool = False
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = [
        codex_row("session_meta", id=session),
        codex_event(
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
        codex_event(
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
                codex_event(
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
                codex_event(
                    "task_complete",
                    turn_id=turn,
                    root_turn_id=turn,
                    last_agent_message=f"MEIVA_DISPLAY_TO_USER\nanswer {turn}",
                ),
            ]
        )
        if duplicate_stop:
            rows.append(
                codex_event(
                    "task_complete",
                    turn_id=turn,
                    root_turn_id=turn,
                    last_agent_message=f"MEIVA_DISPLAY_TO_USER\nanswer {turn}",
                )
            )
    return rows


def test_codex_multi_turn_steered_inputs_and_idempotent_follow(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".codex", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{CODEX_SESSION}.jsonl"
    conn = database()
    first, first_key = fact(conn, "codex-first")
    second, second_key = fact(conn, "codex-second")
    steer, steer_key = fact(conn, "codex-steer")
    rows = [
        *_codex_turn_rows(CODEX_SESSION, CODEX_TURN_A, [first_key]),
        *_codex_turn_rows(CODEX_SESSION, CODEX_TURN_B, [second_key, steer_key]),
    ]
    write_codex(path, rows)
    source = ExternalRecordSource("codex", home, workspace)
    scan = scan_external_record(source, CODEX_SESSION, (first_key, second_key, steer_key), now=NOW)
    assert len(scan.turns) == 2
    assert not scan.gaps
    steered_turn = next(turn for turn in scan.turns if turn.input_keys[:1] == (second_key,))
    assert steered_turn.input_keys == (second_key, steer_key)
    follow = store_scan(conn, source, CODEX_SESSION, now=NOW)
    assert follow.written == (
        f"codex:{CODEX_SESSION}:{CODEX_TURN_A}",
        f"codex:{CODEX_SESSION}:{CODEX_TURN_B}",
    )
    turns = [read_projected_turn_for_inbox(conn, inbox) for inbox in (first, second, steer)]
    assert [turn and (turn.turn_key, turn.status) for turn in turns] == [
        (key, ProjectedTurnStatus.COMPLETED)
        for key in (follow.written[0], follow.written[1], follow.written[1])
    ]
    assert store_scan(conn, source, CODEX_SESSION, now=NOW).written == ()


def test_codex_record_keeps_a_steer_after_model_work(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".codex", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{CODEX_SESSION}.jsonl"
    conn = database()
    first, first_key = fact(conn, "codex-first")
    steer, steer_key = fact(conn, "codex-steer")
    rows = _codex_turn_rows(CODEX_SESSION, CODEX_TURN_A, [first_key, steer_key])
    rows[-2] = codex_event(
        "item_completed",
        started_at_ms=4,
        completed_at_ms=5,
        turn_id=CODEX_TURN_A,
        thread_id=CODEX_SESSION,
        item={
            "type": "AgentMessage",
            "id": "final",
            "phase": "final_answer",
            "content": [
                {
                    "type": "Text",
                    "text": f"MEIVA_DISPLAY_TO_USER\nanswer {CODEX_TURN_A}",
                }
            ],
        },
    )
    rows.insert(
        3,
        codex_event(
            "item_completed",
            started_at_ms=2,
            completed_at_ms=3,
            turn_id=CODEX_TURN_A,
            thread_id=CODEX_SESSION,
            item={
                "type": "AgentMessage",
                "id": "first-step",
                "phase": "commentary",
                "content": [{"type": "Text", "text": "MEIVA_HIDE_FROM_USER\nWorking"}],
            },
        ),
    )
    write_codex(path, rows)
    source = ExternalRecordSource("codex", home, workspace)
    scan = scan_external_record(source, CODEX_SESSION, (first_key, steer_key), now=NOW)
    (observation,) = scan.turns
    assert observation.input_keys == (first_key, steer_key) and not scan.gaps
    _ = show_external_turn(conn, source, observation, now=NOW)

    items = TimelineStoreV4().read_page(conn).items
    assert [(row.kind.value, row.inbox_id) for row in items] == [
        ("user_message", first),
        ("assistant_message", None),
        ("user_message", steer),
        ("assistant_message", None),
    ]
    _ = show_external_turn(conn, source, observation, now=NOW)
    assert TimelineStoreV4().read_page(conn).items == items


def test_codex_open_turn_and_duplicate_stop_gap(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".codex", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{CODEX_SESSION}.jsonl"
    conn = database()
    _, open_key = fact(conn, "codex-open")
    good_inbox, good_key = fact(conn, "codex-good")
    bad_inbox, bad_key = fact(conn, "codex-bad")
    write_codex(path, _codex_turn_rows(CODEX_SESSION, CODEX_TURN_A, [open_key], stop=False))
    source = ExternalRecordSource("codex", home, workspace)
    alive = scan_external_record(source, CODEX_SESSION, (open_key,), now=NOW, writer_alive=True)
    assert alive.turns == () and not alive.gaps
    rows = [
        _codex_turn_rows(CODEX_SESSION, CODEX_TURN_A, [good_key]),
        _codex_turn_rows(CODEX_SESSION, CODEX_TURN_B, [bad_key], duplicate_stop=True),
    ]
    rows = [row for turn_rows in rows for row in turn_rows]
    write_codex(path, rows)
    scan = scan_external_record(source, CODEX_SESSION, (good_key, bad_key), now=NOW)
    assert len(scan.turns) == 1 and scan.turns[0].input_keys == (good_key,)
    assert len(scan.gaps) == 1
    _ = store_scan(conn, source, CODEX_SESSION, now=NOW)
    assert read_projected_turn_for_inbox(conn, good_inbox) is not None
    assert read_projected_turn_for_inbox(conn, bad_inbox) is None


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
