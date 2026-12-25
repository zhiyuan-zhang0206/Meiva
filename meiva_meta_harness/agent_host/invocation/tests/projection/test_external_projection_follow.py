from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

from base.lm.harness.antigravity.transcript.snapshot import transcript_paths
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
    startup_external_scan,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnFailure,
    ProjectedTurnStatus,
)
from meiva_meta_harness.agent_host.invocation.provider.records.claude_record import cli_turn_id
from meiva_meta_harness.agent_host.invocation.provider.records.record_analysis import (
    RecordAnalysisBatch,
    load_record_analysis,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn,
    read_projected_turn_for_inbox,
    read_projected_turn_inputs,
)
from meiva_meta_harness.agent_host.invocation.tests.record_projection import (
    store_scan,
    stored_gap_refs,
)

from .projection_fixture import (
    AGENT,
    AGY_SESSION,
    CLAUDE_SESSION,
    CODEX_SESSION,
    CODEX_TURN_A,
    NOW,
    agy_input_row,
    agy_planner_row,
    bind_agy,
    claude_record,
    claude_row,
    codex_event,
    codex_row,
    database,
    fact,
    write_codex,
)


def test_claude_record_follow(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = database()
    inbox_id, operation_id = fact(conn, "claude-input", "run tool")
    opening = key_uuid(operation_id)
    rows = [
        claude_row(
            "user",
            opening,
            None,
            [{"type": "text", "text": "run tool"}],
            message_id="",
        ),
        claude_row(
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
        claude_row(
            "user",
            "result-row",
            "tool-row",
            [{"type": "tool_result", "tool_use_id": "tool-1", "content": "hi"}],
            message_id="",
            timestamp="2026-12-17T00:00:02Z",
        ),
        claude_row(
            "assistant",
            "final-row",
            "result-row",
            [{"type": "text", "text": "MEIVA_DISPLAY_TO_USER\nhi there"}],
            message_id="msg-final",
            stop_reason="end_turn",
            timestamp="2026-12-17T00:00:03Z",
        ),
    ]
    _ = claude_record(home, workspace, rows)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = scan_external_record(source, CLAUDE_SESSION, (operation_id,), now=NOW)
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
    follow = store_scan(conn, source, CLAUDE_SESSION, now=NOW)
    assert follow.written == (observed.turn_key,)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.turn_key == observed.turn_key


def test_a_combined_delivery_batch_is_one_turn(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = database()
    first, _first_key = fact(conn, "batch-first", "first")
    second, _ = fact(conn, "batch-second", "second")
    key = combined_input_key(AGENT, [first, second])
    record_delivery_batch(
        conn, key, [first, second], agent=AGENT, created_at="2026-12-19T11:00:00+00:00"
    )
    _ = claude_record(
        home,
        workspace,
        [
            claude_row(
                "user",
                key_uuid(key),
                None,
                [{"type": "text", "text": "first\n\nsecond"}],
                message_id="",
            ),
            claude_row(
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
    follow = store_scan(conn, source, CLAUDE_SESSION, now=NOW)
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
    conn = database()
    first, first_key = fact(conn, "merged-first", "first")
    second, second_key = fact(conn, "merged-second", "second")
    rows: list[dict[str, object]] = [
        claude_row(
            "user",
            key_uuid(first_key),
            None,
            [{"type": "text", "text": "first"}],
            message_id="",
        ),
        claude_row(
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
        claude_row(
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
            "sessionId": CLAUDE_SESSION,
            "isSidechain": False,
            "timestamp": "2026-12-17T00:00:03Z",
            "attachment": {
                "type": "queued_command",
                "prompt": "second",
                "source_uuid": key_uuid(second_key),
                "commandMode": "prompt",
            },
        },
        claude_row(
            "assistant",
            "final-row",
            "queued-row",
            [{"type": "text", "text": "MEIVA_DISPLAY_TO_USER\nmerged answer"}],
            message_id="msg-final",
            stop_reason="end_turn",
            timestamp="2026-12-17T00:00:04Z",
        ),
    ]
    _ = claude_record(home, workspace, rows)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = scan_external_record(source, CLAUDE_SESSION, (second_key, first_key), now=NOW)
    assert len(scan.turns) == 1
    assert scan.turns[0].input_keys == (first_key, second_key)
    follow = store_scan(conn, source, CLAUDE_SESSION, now=NOW)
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
            **claude_row(
                "user",
                "own-open",
                None,
                [{"type": "text", "text": "<task-notification>done</task-notification>"}],
                message_id="",
            ),
            "promptId": "own-prompt",
            "origin": {"kind": "task-notification"},
        },
        claude_row(
            "assistant",
            "own-close",
            "own-open",
            [{"type": "text", "text": "background done"}],
            message_id="msg-own",
            stop_reason="end_turn",
            timestamp="2026-12-17T00:00:01Z",
        ),
    ]
    _ = claude_record(home, workspace, rows)
    source = ExternalRecordSource("claude_code", home, workspace)
    scan = scan_external_record(source, CLAUDE_SESSION, (), now=NOW)
    assert len(scan.turns) == 1
    cli = scan.turns[0]
    assert (cli.origin, cli.status, cli.input_keys) == (
        "harness",
        ProjectedTurnStatus.COMPLETED,
        (),
    )
    assert cli.result.provider_turn_id == cli_turn_id(CLAUDE_SESSION, "own-prompt")
    conn = database()
    follow = store_scan(conn, source, CLAUDE_SESSION, now=NOW)
    assert follow.written == (cli.turn_key,)
    stored = read_projected_turn(conn, cli.turn_key)
    assert stored is not None and stored.origin == "harness"
    assert read_projected_turn_inputs(conn, cli.turn_key) == ()
    assert store_scan(conn, source, CLAUDE_SESSION, now=NOW).written == ()


def test_startup_projects_autonomous_turns_from_the_session_linked_by_an_input(
    tmp_path: Path,
) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = database()
    _, key = fact(conn, "first-link", "hello")
    own_opening = {
        **claude_row(
            "user",
            "own",
            None,
            [{"type": "text", "text": "<task-notification>done</task-notification>"}],
            message_id="",
        ),
        "promptId": "own",
        "origin": {"kind": "task-notification"},
    }
    own_reply = claude_row(
        "assistant",
        "own-close",
        "own",
        [{"type": "text", "text": "done"}],
        message_id="own-message",
        stop_reason="end_turn",
    )
    first = claude_row(
        "user",
        key_uuid(key),
        None,
        [{"type": "text", "text": "hello"}],
        message_id="",
    )
    _ = claude_record(home, workspace, [own_opening, own_reply, first])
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
        source, (key,), (), now=NOW, analyses=RecordAnalysisBatch(load_record_analysis)
    )
    assert not scan.gaps
    autonomous, opening = scan.turns
    assert autonomous.origin == "harness" and autonomous.input_keys == ()
    assert opening.origin == "input" and opening.input_keys == (key,)
    assert opening.status is ProjectedTurnStatus.INTERRUPTED
    assert all(turn.result.session_id == CLAUDE_SESSION for turn in scan.turns)


def _codex_turn(
    key: str, *, last_message: str = "MEIVA_DISPLAY_TO_USER\nanswer", error: object = None
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = [
        codex_row("session_meta", id=CODEX_SESSION),
        codex_event(
            "task_started",
            root_turn_id=CODEX_TURN_A,
            turn_id=CODEX_TURN_A,
            turn_attribution={
                "turn_id": CODEX_TURN_A,
                "root_turn_id": CODEX_TURN_A,
                "parent_turn_id": None,
                "turn_trigger": None,
            },
        ),
        codex_event(
            "item_completed",
            started_at_ms=1,
            completed_at_ms=2,
            turn_id=CODEX_TURN_A,
            thread_id=CODEX_SESSION,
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
                codex_event(
                    "item_completed",
                    started_at_ms=1,
                    completed_at_ms=2,
                    turn_id=CODEX_TURN_A,
                    thread_id=CODEX_SESSION,
                    item={
                        "type": "AgentMessage",
                        "id": "reply-1",
                        "phase": "final_answer",
                        "content": [{"type": "Text", "text": "answer"}],
                    },
                ),
                codex_event(
                    "task_complete",
                    turn_id=CODEX_TURN_A,
                    root_turn_id=CODEX_TURN_A,
                    last_agent_message=last_message,
                ),
            ]
        )
    else:
        rows.append(
            codex_event(
                "task_complete",
                turn_id=CODEX_TURN_A,
                root_turn_id=CODEX_TURN_A,
                error=error,
            )
        )
    return rows


def test_codex_record_follow_and_failure(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".codex", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{CODEX_SESSION}.jsonl"
    conn = database()
    inbox_id, operation_id = fact(conn, "codex-input", "question")
    write_codex(path, _codex_turn(operation_id))
    source = ExternalRecordSource("codex", home, workspace)
    follow = store_scan(conn, source, CODEX_SESSION, now=NOW)
    assert follow.written == (f"codex:{CODEX_SESSION}:{CODEX_TURN_A}",)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED

    failed_conn = database()
    failed_id, failed_key = fact(failed_conn, "codex-failed", "question")
    write_codex(path, _codex_turn(failed_key, error={"message": "boom"}))
    failed = store_scan(failed_conn, source, CODEX_SESSION, now=NOW)
    assert failed.written == (f"codex:{CODEX_SESSION}:{CODEX_TURN_A}",)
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
    archive = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{CODEX_SESSION}.jsonl.zst"
    archive.parent.mkdir(parents=True)
    _ = archive.write_bytes(b"not a zstandard frame")
    conn = database()
    source = ExternalRecordSource("codex", home, workspace)
    follow = store_scan(conn, source, CODEX_SESSION, now=NOW)
    assert follow.written == ()
    assert len(follow.gaps) == 1
    assert stored_gap_refs(conn) == ["codex:record:" + CODEX_SESSION]


def test_agy_record_follow_and_cli_origin_turn(tmp_path: Path) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = database()
    inbox_id, operation_id = fact(conn, "agy-input", "hello")
    prompt = agy_input_row(operation_id, "hello")
    final = agy_planner_row("MEIVA_DISPLAY_TO_USER\nreply")
    _ = path.write_text(
        "".join(json.dumps(row) + "\n" for row in (prompt, final)), encoding="utf-8"
    )
    bind_agy(path, [(prompt, 0, operation_id)])
    source = ExternalRecordSource("antigravity", home, workspace)
    follow = store_scan(conn, source, AGY_SESSION, now=NOW)
    assert follow.written == (f"antigravity:{AGY_SESSION}:agy:0",)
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
        agy_planner_row("MEIVA_DISPLAY_TO_USER\ndetached", step=2),
    ]
    with path.open("a", encoding="utf-8") as stream:
        for row in background:
            _ = stream.write(json.dumps(row) + "\n")
    again = store_scan(conn, source, AGY_SESSION, now=NOW)
    assert len(again.written) == 1 and "agy-background:" in again.written[0]
    scan = scan_external_record(source, AGY_SESSION, (operation_id,), now=NOW)
    cli_turns = [turn for turn in scan.turns if turn.origin == "harness"]
    assert len(cli_turns) == 1 and cli_turns[0].input_keys == ()
    assert cli_turns[0].result.provider_turn_id.startswith("agy-background:")


def test_claude_late_close_replaces_the_interrupted_projection(tmp_path: Path) -> None:
    home, workspace = tmp_path / ".claude", tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    conn = database()
    inbox_id, operation_id = fact(conn, "claude-late", "hello")
    opening = key_uuid(operation_id)
    _ = claude_record(
        home,
        workspace,
        [claude_row("user", opening, None, [{"type": "text", "text": "hello"}], message_id="")],
    )
    source = ExternalRecordSource("claude_code", home, workspace)
    alive = scan_external_record(
        source, CLAUDE_SESSION, (operation_id,), now=NOW, writer_alive=True
    )
    assert alive.turns == () and not alive.gaps
    _ = store_scan(conn, source, CLAUDE_SESSION, now=NOW, writer_alive=False)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.INTERRUPTED
    assert stored.failure_reason is ProjectedTurnFailure.INTERRUPTED
    path = project_record_path(home, workspace, CLAUDE_SESSION)
    closing = claude_row(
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
    follow = store_scan(conn, source, CLAUDE_SESSION, now=NOW, writer_alive=False)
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
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-local-{CODEX_SESSION}.jsonl"
    conn = database()
    inbox_id, operation_id = fact(conn, "codex-late", "question")
    full = _codex_turn(operation_id)
    write_codex(path, full[:3])
    source = ExternalRecordSource("codex", home, workspace)
    alive = scan_external_record(source, CODEX_SESSION, (operation_id,), now=NOW, writer_alive=True)
    assert alive.turns == () and not alive.gaps
    _ = store_scan(conn, source, CODEX_SESSION, now=NOW, writer_alive=False)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.INTERRUPTED
    write_codex(path, full)
    follow = store_scan(conn, source, CODEX_SESSION, now=NOW, writer_alive=False)
    assert follow.written == (stored.turn_key,)
    assert follow.gaps == ()
    closed = read_projected_turn(conn, stored.turn_key)
    assert closed is not None and closed.status is ProjectedTurnStatus.COMPLETED
    assert closed.result.provider_turn_id == CODEX_TURN_A
    assert closed.failure_reason is None


def test_agy_late_close_replaces_the_interrupted_projection_with_a_stable_identity(
    tmp_path: Path,
) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = database()
    inbox_id, operation_id = fact(conn, "agy-late", "hello")
    prompt = agy_input_row(operation_id, "hello")
    planner = agy_planner_row("", step=1, tool_calls=[{"name": "run_command", "args": {}}])
    _ = path.write_text(
        "".join(json.dumps(row) + "\n" for row in (prompt, planner)), encoding="utf-8"
    )
    bind_agy(path, [(prompt, 0, operation_id)])
    source = ExternalRecordSource("antigravity", home, workspace)
    alive = scan_external_record(source, AGY_SESSION, (operation_id,), now=NOW, writer_alive=True)
    assert alive.turns == () and not alive.gaps
    _ = store_scan(conn, source, AGY_SESSION, now=NOW, writer_alive=False)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.INTERRUPTED
    assert stored.result.provider_turn_id == "agy:0"
    final = agy_planner_row("MEIVA_DISPLAY_TO_USER\nlate agy answer", step=2)
    with path.open("a", encoding="utf-8") as stream:
        _ = stream.write(json.dumps(final) + "\n")
    follow = store_scan(conn, source, AGY_SESSION, now=NOW, writer_alive=False)
    assert follow.written == (stored.turn_key,)
    assert follow.gaps == ()
    closed = read_projected_turn(conn, stored.turn_key)
    assert closed is not None and closed.status is ProjectedTurnStatus.COMPLETED
    assert closed.result.provider_turn_id == "agy:0"
    assert closed.failure_reason is None
