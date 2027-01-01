from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from base.lm.harness.antigravity.transcript import agy_ledger
from base.lm.harness.antigravity.transcript.input_store import inputs_path, text_sha256
from base.lm.harness.antigravity.transcript.snapshot import transcript_paths
from mmhr.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
)
from mmhr.agent_host.invocation.projected_turn import ProjectedTurnStatus
from mmhr.agent_host.invocation.provider.records.agy_record import (
    AgyTerminalReason,
    read_agy_turn_reply_with_work,
    scan_agy_record,
)
from mmhr.agent_host.invocation.settlement.projection_store import (
    read_projected_turn,
    read_projected_turn_for_inbox,
)
from mmhr.agent_host.invocation.settlement.turn_rows import write_status_row
from mmhr.agent_host.invocation.tests.record_projection import (
    show_external_turn,
    store_scan,
    stored_gap_refs,
)
from mmhr.domain.timeline.v4_store import TimelineStoreV4

from .projection_fixture import (
    AGY_SESSION,
    NOW,
    agy_input_row,
    agy_planner_row,
    bind_agy,
    database,
    fact,
    write_agy,
)


def _agy_two_turn_fixture(
    tmp_path: Path,
) -> tuple[sqlite3.Connection, ExternalRecordSource, tuple[int, str], tuple[int, str]]:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = database()
    first, first_key = fact(conn, "agy-first", "first")
    second, second_key = fact(conn, "agy-second", "second")
    rows = [
        agy_input_row(first_key, "first", step=0),
        agy_planner_row("MEIVA_DISPLAY_TO_USER\nfirst reply", step=1),
        agy_input_row(second_key, "second", step=2),
        agy_planner_row("MEIVA_DISPLAY_TO_USER\nsecond reply", step=3),
    ]
    offsets = write_agy(path, rows)
    bind_agy(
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
    scan = scan_external_record(source, AGY_SESSION, (first_key, second_key), now=NOW)
    assert len(scan.turns) == 2 and not scan.gaps
    first_turn = next(turn for turn in scan.turns if turn.input_keys == (first_key,))
    second_turn = next(turn for turn in scan.turns if turn.input_keys == (second_key,))
    assert first_turn.turn_key != second_turn.turn_key
    follow = store_scan(conn, source, AGY_SESSION, now=NOW)
    assert set(follow.written) == {first_turn.turn_key, second_turn.turn_key}
    stored_first = read_projected_turn_for_inbox(conn, first)
    stored_second = read_projected_turn_for_inbox(conn, second)
    assert stored_first is not None and stored_second is not None
    assert (stored_first.turn_key, stored_second.turn_key) == (
        first_turn.turn_key,
        second_turn.turn_key,
    )
    assert store_scan(conn, source, AGY_SESSION, now=NOW).written == ()


def test_agy_steered_inputs_open_turn_and_non_background_message(tmp_path: Path) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = database()
    first, first_key = fact(conn, "agy-steer-first", "first")
    second, second_key = fact(conn, "agy-steer-second", "second")
    rows: list[dict[str, object]] = [
        agy_input_row(first_key, "first", step=0),
        agy_planner_row("", step=1, tool_calls=[{"name": "run_command", "args": {"cmd": "ok"}}]),
        {"step_index": 2, "type": "GENERIC", "source": "MODEL", "status": "DONE", "content": "ok"},
        agy_input_row(second_key, "second", step=3),
        agy_planner_row("MEIVA_DISPLAY_TO_USER\nsteered reply", step=4),
    ]
    offsets = write_agy(path, rows)
    bind_agy(
        path,
        [
            (rows[0], offsets[0], first_key),
            (rows[3], offsets[3], second_key),
        ],
    )
    source = ExternalRecordSource("antigravity", home, workspace)
    scan = scan_external_record(source, AGY_SESSION, (first_key, second_key), now=NOW)
    assert len(scan.turns) == 1 and not scan.gaps
    assert scan.turns[0].input_keys == (first_key, second_key)
    _ = show_external_turn(conn, source, scan.turns[0], now=NOW)
    assert read_projected_turn_for_inbox(conn, first) == read_projected_turn_for_inbox(conn, second)
    rows_in_order = TimelineStoreV4().read_page(conn).items
    assert [(row.kind.value, row.inbox_id) for row in rows_in_order] == [
        ("user_message", first),
        ("tool_call", None),
        ("tool_call_output", None),
        ("user_message", second),
        ("assistant_message", None),
    ]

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
                agy_planner_row("MEIVA_DISPLAY_TO_USER\nno turn", step=3),
            )
        ),
        encoding="utf-8",
    )
    ignored = scan_external_record(source, AGY_SESSION, (), now=NOW)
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
    path = transcript_paths(AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = database()
    inbox_id, key = fact(conn, "agy-after-foreign", "now")
    rows = [
        agy_input_row("forgotten", "unanswered", step=0),
        agy_input_row(key, "now", step=1),
        agy_planner_row("MEIVA_DISPLAY_TO_USER\nreply", step=2),
    ]
    offsets = write_agy(path, rows)
    foreign = [(rows[0], offsets[0], "forgotten")] if opener_bound else []
    bind_agy(path, [*foreign, (rows[1], offsets[1], key)])
    source = ExternalRecordSource("antigravity", home, workspace)
    scan = scan_external_record(source, AGY_SESSION, (key,), now=NOW)
    assert not scan.gaps
    (turn,) = scan.turns
    assert turn.input_keys == (key,)
    assert turn.result.provider_turn_id == f"agy:{offsets[1]}"
    _ = store_scan(conn, source, AGY_SESSION, now=NOW)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED


def test_agy_invalid_timestamp_becomes_a_gap(tmp_path: Path) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = database()
    inbox_id, operation_id = fact(conn, "agy-bad-time")
    rows = [
        agy_input_row(operation_id, "hello", step=0),
        agy_planner_row("MEIVA_DISPLAY_TO_USER\nreply", step=1) | {"created_at": "not-a-time"},
    ]
    offsets = write_agy(path, rows)
    bind_agy(path, [(rows[0], offsets[0], operation_id)])
    source = ExternalRecordSource("antigravity", home, workspace)
    follow = store_scan(conn, source, AGY_SESSION, now=NOW)
    assert follow.written == ()
    assert len(follow.gaps) == 1
    assert read_projected_turn_for_inbox(conn, inbox_id) is None


def test_agy_malformed_stop_reason_gaps_only_its_turn(tmp_path: Path) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = database()
    good, good_key = fact(conn, "agy-good-stop", "first")
    bad, bad_key = fact(conn, "agy-bad-stop", "second")
    rows = [
        agy_input_row(good_key, "first", step=0),
        agy_planner_row("MEIVA_DISPLAY_TO_USER\ngood reply", step=1),
        agy_input_row(bad_key, "second", step=2),
        agy_planner_row("MEIVA_DISPLAY_TO_USER\nbad stop reply", step=3)
        | {"stop_reason": "future_stop_reason"},
    ]
    offsets = write_agy(path, rows)
    bind_agy(
        path,
        [
            (rows[0], offsets[0], good_key),
            (rows[2], offsets[2], bad_key),
        ],
    )
    source = ExternalRecordSource("antigravity", home, workspace)
    follow = store_scan(conn, source, AGY_SESSION, now=NOW)
    assert follow.written == (f"antigravity:{AGY_SESSION}:agy:{offsets[0]}",)
    assert read_projected_turn_for_inbox(conn, good) is not None
    assert read_projected_turn_for_inbox(conn, bad) is None
    (gap,) = follow.gaps
    assert gap.source_ref == f"agy:turn:agy:{offsets[2]}"
    assert "invalid stop reason" in gap.detail
    assert stored_gap_refs(conn) == [gap.source_ref for gap in follow.gaps]


def test_agy_live_stop_witness_overrides_invalid_record_stop_reason(tmp_path: Path) -> None:
    home, workspace = tmp_path, tmp_path / "work"
    workspace.mkdir()
    path = transcript_paths(AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    conn = database()
    inbox_id, operation_id = fact(conn, "agy-live-stop", "hello")
    rows = [
        agy_input_row(operation_id, "hello", step=0),
        agy_planner_row("MEIVA_DISPLAY_TO_USER\nreply", step=1)
        | {"stop_reason": "future_stop_reason"},
    ]
    offsets = write_agy(path, rows)
    bind_agy(path, [(rows[0], offsets[0], operation_id)])
    source = ExternalRecordSource("antigravity", home, workspace)
    live: dict[str, AgyTerminalReason] = {f"agy:{offsets[0]}": "refusal"}
    follow = store_scan(conn, source, AGY_SESSION, now=NOW, live_stop_reasons=live)
    assert follow.written == (f"antigravity:{AGY_SESSION}:agy:{offsets[0]}",)
    assert not follow.gaps
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED
    assert stored.result.provider_status == "refused"


def test_agy_legacy_input_with_missing_journal_fails_closed(tmp_path: Path) -> None:
    path = transcript_paths(AGY_SESSION, home=tmp_path)[0]
    path.parent.mkdir(parents=True)
    key = "legacy"
    _ = write_agy(
        path,
        [
            agy_input_row(key, f"<!-- meiva-input:{text_sha256(key)} -->\nhello", step=0),
            agy_planner_row("MEIVA_DISPLAY_TO_USER\nreply"),
        ],
    )
    source = ExternalRecordSource("antigravity", tmp_path)
    scan = scan_external_record(source, AGY_SESSION, (key,), now=NOW)
    assert scan.turns == ()
    (gap,) = scan.gaps
    assert gap.source_ref == "agy:turn:agy:0"
    assert gap.detail.startswith("FileNotFoundError:")


def test_agy_tampered_sent_proof_records_only_the_affected_turn_gap(tmp_path: Path) -> None:
    conn, source, first, second = _agy_two_turn_fixture(tmp_path)
    conn.close()
    path = transcript_paths(AGY_SESSION, home=source.provider_home)[0]
    journal = inputs_path(path)
    original = journal.read_text()
    _ = journal.write_text(original.replace(text_sha256("first"), text_sha256("tampered")))
    scan = scan_external_record(source, AGY_SESSION, (first[1], second[1]), now=NOW)
    (good,) = scan.turns
    assert good.input_keys == (second[1],)
    (gap,) = scan.gaps
    assert gap.source_ref == "agy:turn:agy:0"
    assert gap.detail == "AgyHostRecordError: Antigravity input row does not match its journal"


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
    path = transcript_paths(AGY_SESSION, home=home)[0]
    path.parent.mkdir(parents=True)
    return home, workspace, path, database()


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
    analysis, scan = scan_agy_record(home, AGY_SESSION, keys, now=NOW, writer_alive=False)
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
    inbox_id, key = fact(conn, "agy-transient-retry", "check ci")
    rows: list[dict[str, object]] = [
        agy_input_row(key, "check ci", step=0),
        agy_planner_row("", step=1, tool_calls=[{"name": "run_command", "args": {"cmd": "ok"}}]),
        {"step_index": 2, "type": "GENERIC", "source": "MODEL", "status": "DONE", "content": "ok"},
        _agy_error_row("API error (attempt 1): request failed: connection reset by peer", step=3),
        agy_planner_row("MEIVA_DISPLAY_TO_USER\nrecovered cleanly", step=4),
    ]
    offsets = write_agy(path, rows)
    bind_agy(path, [(rows[0], offsets[0], key)])
    reply, _ = _agy_reply(home, key)
    assert reply == "MEIVA_DISPLAY_TO_USER\nrecovered cleanly"
    follow = store_scan(
        conn, ExternalRecordSource("antigravity", home, workspace), AGY_SESSION, now=NOW
    )
    _materialise_status_notes(conn, follow.written)
    assert not follow.gaps
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.status is ProjectedTurnStatus.COMPLETED
    assert _status_failed_notes(conn) == []


def test_agy_failed_planner_then_error_then_done_projects_without_gap(tmp_path: Path) -> None:
    home, workspace, path, conn = _agy_env(tmp_path)
    inbox_id, key = fact(conn, "agy-planner-error-recover", "summarize")
    rows = [
        agy_input_row(key, "summarize", step=0),
        _agy_failed_planner_row(step=1),
        _agy_error_row("API error (attempt 1): stream idle timeout (5m0s)", step=2),
        agy_planner_row("MEIVA_DISPLAY_TO_USER\nfinal visible answer", step=3),
    ]
    offsets = write_agy(path, rows)
    bind_agy(path, [(rows[0], offsets[0], key)])
    reply, assistant_items = _agy_reply(home, key)
    assert reply == "MEIVA_DISPLAY_TO_USER\nfinal visible answer"
    assert assistant_items == ["MEIVA_DISPLAY_TO_USER\nfinal visible answer"]
    follow = store_scan(
        conn, ExternalRecordSource("antigravity", home, workspace), AGY_SESSION, now=NOW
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
    first_id, first_key = fact(conn, "agy-exhaust-1", "first")
    second_id, second_key = fact(conn, "agy-exhaust-2", "second")
    rows = [
        agy_input_row(first_key, "first", step=0),
        _agy_error_row("API error (attempt 1): connection reset", step=1),
        _agy_error_row("API error (attempt 2): connection reset", step=2),
        _agy_error_row("API error (attempt 3): connection reset", step=3),
        agy_input_row(second_key, "second", step=4),
        agy_planner_row("MEIVA_DISPLAY_TO_USER\nsecond succeeded", step=5),
    ]
    offsets = write_agy(path, rows)
    bind_agy(path, [(rows[0], offsets[0], first_key), (rows[4], offsets[4], second_key)])
    source = ExternalRecordSource("antigravity", home, workspace)
    follow = store_scan(conn, source, AGY_SESSION, now=NOW, writer_alive=False)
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
    inbox_id, key = fact(conn, "agy-trailing-error", "hello")
    rows = [
        agy_input_row(key, "hello", step=0),
        _agy_error_row("Individual quota reached.", step=1),
    ]
    offsets = write_agy(path, rows)
    bind_agy(path, [(rows[0], offsets[0], key)])
    source = ExternalRecordSource("antigravity", home, workspace)
    alive_follow = store_scan(conn, source, AGY_SESSION, now=NOW, writer_alive=True)
    _materialise_status_notes(conn, alive_follow.written)
    assert not alive_follow.gaps and alive_follow.written == ()
    assert read_projected_turn_for_inbox(conn, inbox_id) is None
    assert _status_failed_notes(conn) == []

    stopped_follow = store_scan(conn, source, AGY_SESSION, now=NOW, writer_alive=False)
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
        agy_planner_row("MEIVA_HIDE_FROM_USER\nbackground done", step=3),
    ]
    _ = write_agy(path, rows)
    reply, _ = _agy_reply(home, None)
    assert reply == "MEIVA_HIDE_FROM_USER\nbackground done"


def test_agy_background_multi_notice_and_blank_planner_use_first_record_notice(
    tmp_path: Path,
) -> None:
    home, _, path, _ = _agy_env(tmp_path)
    second_notice: dict[str, object] = {
        "step_index": 3,
        "type": "SYSTEM_MESSAGE",
        "source": "SYSTEM",
        "status": "DONE",
        "content": (
            "<SYSTEM_MESSAGE>\n"
            f"[Message] timestamp=2026-12-12T12:00:01Z sender={AGY_SESSION}/task-2 priority=normal "
            f'content=Task id "{AGY_SESSION}/task-2" finished with result: Command exited with code 0.\n'
            "</SYSTEM_MESSAGE>"
        ),
        "created_at": "2026-12-12T12:00:01Z",
    }
    first_notice: dict[str, object] = {
        **_agy_system_notice_row(step=0),
        "content": (
            "<SYSTEM_MESSAGE>\n"
            f"[Message] timestamp=2026-12-12T12:00:00Z sender={AGY_SESSION}/task-1 priority=normal "
            "content=timer wake\n"
            "</SYSTEM_MESSAGE>"
        ),
    }
    rows: list[dict[str, object]] = [
        first_notice,
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "content": "",
            "tool_calls": [{"name": "schedule", "args": {"DurationSeconds": 1500}}],
            "input_tokens": 10,
            "output_tokens": 5,
            "created_at": "2026-12-12T12:00:00Z",
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "content": "",
            "input_tokens": 5,
            "output_tokens": 0,
            "created_at": "2026-12-12T12:00:01Z",
        },
        second_notice,
        dict(agy_planner_row("MEIVA_HIDE_FROM_USER\nhandled both", step=4)),
    ]
    offsets = write_agy(path, rows)
    analysis, scan = scan_agy_record(home, AGY_SESSION, (), now=NOW, writer_alive=False)
    assert analysis is not None and not scan.gaps
    (observed,) = scan.turns
    assert observed.status is ProjectedTurnStatus.COMPLETED
    assert observed.result.provider_turn_id == f"agy-background:{offsets[0]}"
    assert len(agy_ledger(analysis.rows, ())) == 1


def _notice_row(
    step: int, sender: str, content: str, ts: str = "2026-12-12T12:00:00Z"
) -> dict[str, object]:
    return {
        "step_index": step,
        "type": "SYSTEM_MESSAGE",
        "source": "SYSTEM",
        "status": "DONE",
        "content": (
            "<SYSTEM_MESSAGE>\n"
            f"[Message] timestamp={ts} sender={sender} priority=normal content={content}\n"
            "</SYSTEM_MESSAGE>"
        ),
        "created_at": ts,
    }


def _agy_command_rows(key: str, completion: str) -> list[dict[str, object]]:
    task = f"{AGY_SESSION}/task-2"
    launch = "other-session/task-2" if completion == "foreign-launch" else task
    notice = _notice_row(
        3 if completion == "same-turn" else 4,
        task,
        f'Task id "{task}" finished with result:\n'
        "Duration: 8s\nCommand exited with code 7.\n\nCommand output:\nfailed\n"
        "Log: file:///tmp/task-2.log",
        "2026-12-12T12:00:03Z",
    )
    rows: list[dict[str, object]] = [
        agy_input_row(key, "start a command"),
        {
            **agy_planner_row(
                "", tool_calls=[{"name": "run_command", "args": {"CommandLine": "echo hello"}}]
            ),
            "thinking": "Start the command",
        },
        {
            "step_index": 2,
            "type": "GENERIC",
            "source": "MODEL",
            "status": "RUNNING",
            "created_at": "2026-12-12T12:00:02Z",
            "content": (
                "Created At: 2026-12-12T12:00:02Z\n"
                f"Tool is running as a background task with task id: {launch}"
            ),
        },
    ]
    if completion == "same-turn":
        rows.append(notice)
    rows.append(agy_planner_row("MEIVA_DISPLAY_TO_USER\nCommand started", step=len(rows)))
    if completion == "next-turn":
        rows.extend((notice, agy_planner_row("MEIVA_HIDE_FROM_USER\nCommand finished", step=5)))
    return rows


@pytest.mark.parametrize(
    ("completion", "output_text", "is_error"),
    [
        ("absent", f"background task with task id: {AGY_SESSION}/task-2", None),
        ("next-turn", f"background task with task id: {AGY_SESSION}/task-2", None),
        ("same-turn", "Command exited with code 7.", True),
        ("foreign-launch", None, None),
    ],
)
def test_agy_publishes_background_command_launch_in_its_own_turn(
    tmp_path: Path, completion: str, output_text: str | None, is_error: bool | None
) -> None:
    home, _, path, conn = _agy_env(tmp_path)
    _, key = fact(conn, "agy-async-command", "start a command")
    rows = _agy_command_rows(key, completion)
    offsets = write_agy(path, rows)
    bind_agy(path, [(rows[0], offsets[0], key)])
    analysis, scan = scan_agy_record(home, AGY_SESSION, (key,), now=NOW, writer_alive=False)
    assert analysis is not None and not scan.gaps
    foreground = read_agy_turn_reply_with_work(
        analysis, f"agy:{offsets[0]}", key, project_reply="\n".join
    )
    assert foreground is not None and foreground[0] == "MEIVA_DISPLAY_TO_USER\nCommand started"
    steps = [item for item in foreground[1] if item.kind != "assistant_message"]
    if output_text is None:
        assert [item.kind for item in steps] == ["reasoning"]
    else:
        assert [item.kind for item in steps] == ["reasoning", "tool_call", "tool_call_output"]
        call, output = steps[1:]
        assert (call.source, call.payload, call.started_at) == (
            "run_command",
            "echo hello",
            "2026-12-12T12:00:02+00:00",
        )
        assert output_text in output.payload
        assert output.tool_is_error is is_error
    if completion == "next-turn":
        background = read_agy_turn_reply_with_work(
            analysis,
            f"agy-background:{offsets[4]}",
            None,
            project_reply="\n".join,
        )
        assert background is not None and background[0] == "MEIVA_HIDE_FROM_USER\nCommand finished"
        assert [item.kind for item in background[1]] == ["assistant_message"]


def test_agy_background_failure_then_new_notice_starts_at_new_notice(
    tmp_path: Path,
) -> None:
    home, _, path, _ = _agy_env(tmp_path)
    rows: list[dict[str, object]] = [
        _notice_row(0, f"{AGY_SESSION}/task-1", "first"),
        _agy_failed_planner_row(step=1),
        _agy_error_row("Quota exceeded.", step=2),
        _notice_row(3, f"{AGY_SESSION}/task-2", "second", "2026-12-12T12:00:02Z"),
        dict(agy_planner_row("MEIVA_HIDE_FROM_USER\nsecond reply", step=4)),
    ]
    offsets = write_agy(path, rows)
    analysis, scan = scan_agy_record(home, AGY_SESSION, (), now=NOW, writer_alive=False)
    assert analysis is not None and not scan.gaps
    second_turn = next(t for t in scan.turns if t.status is ProjectedTurnStatus.COMPLETED)
    assert second_turn.result.provider_turn_id == f"agy-background:{offsets[3]}"


def test_agy_background_transient_error_recovered_by_done_planner_stays_on_first_notice(
    tmp_path: Path,
) -> None:
    home, _, path, _ = _agy_env(tmp_path)
    rows: list[dict[str, object]] = [
        _notice_row(0, f"{AGY_SESSION}/task-1", "first"),
        _agy_error_row("API error (attempt 1): reset", step=1),
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "content": "",
            "tool_calls": [{"name": "schedule", "args": {"DurationSeconds": 60}}],
            "input_tokens": 10,
            "output_tokens": 4,
            "created_at": "2026-12-12T12:00:01Z",
        },
        _notice_row(3, f"{AGY_SESSION}/task-2", "second", "2026-12-12T12:00:02Z"),
        dict(agy_planner_row("MEIVA_HIDE_FROM_USER\nrecovered both", step=4)),
    ]
    offsets = write_agy(path, rows)
    analysis, scan = scan_agy_record(home, AGY_SESSION, (), now=NOW, writer_alive=False)
    assert analysis is not None and not scan.gaps
    (observed,) = scan.turns
    assert observed.result.provider_turn_id == f"agy-background:{offsets[0]}"


def test_agy_background_foreign_opening_notice_then_owned_task_use_first_notice(
    tmp_path: Path,
) -> None:
    home, _, path, _ = _agy_env(tmp_path)
    rows: list[dict[str, object]] = [
        _notice_row(0, "foreign-sender", "external note"),
        _notice_row(1, f"{AGY_SESSION}/task-2", "real task wake", "2026-12-12T12:00:01Z"),
        dict(agy_planner_row("MEIVA_HIDE_FROM_USER\nreal reply", step=2)),
    ]
    offsets = write_agy(path, rows)
    analysis, scan = scan_agy_record(home, AGY_SESSION, (), now=NOW, writer_alive=False)
    assert analysis is not None and not scan.gaps
    (observed,) = scan.turns
    assert observed.result.provider_turn_id == f"agy-background:{offsets[0]}"
