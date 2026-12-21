from __future__ import annotations

import pytest

from base.lm.harness.antigravity.transcript.window import EntryParser, system_message_subagent
from base.lm.harness.session.transcript.entries import AgentText, ToolCall, ToolResult
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records

_STAMP = "2026-11-22T06:00:00Z"


@pytest.mark.parametrize(
    "status",
    ["GENERATING", "RUNNING", "CANCELED", "CANCELLED", "ERROR", "FAILED"],
)
def test_planner_response_known_non_done_statuses_skip_without_unread_warning(
    status: str, loguru_records: LogRecords
) -> None:
    unread = UnreadRows()
    row = FileRow(
        offset=0,
        end=100,
        row={"type": "PLANNER_RESPONSE", "status": status, "created_at": _STAMP, "content": ""},
    )

    entries = EntryParser(unread).entries([row])

    assert entries == ()
    assert not any(
        record["extra"].get("event") == "harness_record_row_unread" for record in loguru_records
    )


def test_planner_response_unknown_status_still_reports_unread_anomaly(
    loguru_records: LogRecords,
) -> None:
    unread = UnreadRows()
    row = FileRow(
        offset=0,
        end=100,
        row={"type": "PLANNER_RESPONSE", "status": "MYSTERY_STATE", "created_at": _STAMP},
    )

    entries = EntryParser(unread).entries([row])

    assert entries == ()
    unread_events = [
        record["extra"]
        for record in loguru_records
        if record["extra"].get("event") == "harness_record_row_unread"
    ]
    assert len(unread_events) == 1
    assert unread_events[0]["detail"] == "PLANNER_RESPONSE.status"


def test_planner_response_done_still_emits_agent_text() -> None:
    unread = UnreadRows()
    row = FileRow(
        offset=0,
        end=100,
        row={
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": _STAMP,
            "content": "hello",
        },
    )

    entries = EntryParser(unread).entries([row])

    assert len(entries) == 1
    assert isinstance(entries[0], AgentText)
    assert entries[0].text == "hello"


def test_tool_result_without_completion_stamp_does_not_take_next_turn_time() -> None:
    result = FileRow(
        offset=0,
        end=100,
        row={"type": "GENERIC", "status": "DONE", "created_at": _STAMP, "content": "done"},
    )
    next_input = FileRow(
        offset=100,
        end=200,
        row={
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-11-22T09:12:00Z",
            "content": "new request",
        },
    )
    entries = EntryParser(UnreadRows()).entries([result, next_input])
    assert isinstance(entries[0], ToolResult)
    assert entries[0].at is None
    assert entries[0].content == "done"


def test_background_running_parallel_out_of_order_and_late_step_updates_pair_1_to_1() -> None:
    rows = [
        FileRow(
            0,
            100,
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 10,
                "created_at": _STAMP,
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "sleep 60"}},
                ],
            },
        ),
        FileRow(
            100,
            200,
            {
                "type": "GENERIC",
                "status": "RUNNING",
                "step_index": 11,
                "created_at": _STAMP,
                "content": "Tool is running as a background task with task id: c/task-11",
            },
        ),
        FileRow(
            200,
            300,
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 12,
                "created_at": _STAMP,
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": "a.py"}},
                    {"name": "read_file", "args": {"Path": "b.py"}},
                ],
            },
        ),
        FileRow(
            300,
            400,
            {
                "type": "GENERIC",
                "status": "RUNNING",
                "step_index": 11,
                "created_at": _STAMP,
                "content": "Tool is running as a background task with task id: c/task-11",
            },
        ),
        FileRow(
            400,
            500,
            {
                "type": "GENERIC",
                "status": "DONE",
                "step_index": 14,
                "created_at": _STAMP,
                "content": "contents of b.py",
            },
        ),
        FileRow(
            500,
            600,
            {
                "type": "GENERIC",
                "status": "DONE",
                "step_index": 13,
                "created_at": _STAMP,
                "content": "contents of a.py",
            },
        ),
    ]

    entries = EntryParser(UnreadRows()).entries(rows)
    calls = [e for e in entries if isinstance(e, ToolCall)]
    results = [e for e in entries if isinstance(e, ToolResult)]

    assert [c.call_id for c in calls] == ["agy:0:call:0", "agy:200:call:0", "agy:200:call:1"]
    assert [(r.call_id, r.content) for r in results] == [
        ("agy:0:call:0", "Tool is running as a background task with task id: c/task-11"),
        ("agy:0:call:0", "Tool is running as a background task with task id: c/task-11"),
        ("agy:200:call:1", "contents of b.py"),
        ("agy:200:call:0", "contents of a.py"),
    ]


def test_plan_review_due_is_skipped_and_system_message_sender_extracts_child(
    loguru_records: LogRecords,
) -> None:
    unread = UnreadRows()
    reminder = FileRow(
        0,
        100,
        {
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": _STAMP,
            "content": "<SYSTEM_MESSAGE>\n[plan review due] Check progress.\n</SYSTEM_MESSAGE>",
        },
    )
    subagent_msg = FileRow(
        100,
        200,
        {
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": _STAMP,
            "content": (
                "<SYSTEM_MESSAGE>\n"
                "[Message] timestamp=2026-12-21T08:00:00Z "
                "sender=00000000-0000-4000-8000-00000000f013 "
                "priority=MESSAGE_PRIORITY_HIGH content=Subagent report ready\n"
                "</SYSTEM_MESSAGE>"
            ),
        },
    )
    entries = EntryParser(unread).entries([reminder, subagent_msg])
    assert len(entries) == 1
    assert not any(
        record["extra"].get("event") == "harness_record_row_unread" for record in loguru_records
    )
    assert system_message_subagent(reminder) is None
    assert system_message_subagent(subagent_msg) == "00000000-0000-4000-8000-00000000f013"
