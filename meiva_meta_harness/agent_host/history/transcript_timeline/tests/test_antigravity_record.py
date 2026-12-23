from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from base.lm.harness.antigravity.transcript.window import (
    EntryParser,
    wire_id,
)
from base.lm.harness.session.transcript.entries import (
    Failure,
    HumanInput,
    Notice,
    ToolCall,
    ToolResult,
    ToolStatus,
)
from base.lm.harness.session.transcript.record_file import (
    FileRow,
    UnreadRows,
)
from base.log import logger
from meiva_meta_harness.agent_host.history.transcript_timeline.tests.support import window, write

STAMP = "2026-11-13T08:00:00Z"


def row(kind: str, **extra: object) -> dict[str, object]:
    return {"type": kind, "status": "DONE", "step_index": 1, "created_at": STAMP, **extra}


def rows() -> list[dict[str, object]]:
    return [
        row(
            "PLANNER_RESPONSE",
            thinking="reason",
            content="answer",
            tool_calls=[
                {"name": "run_command", "args": {"CommandLine": "echo one"}},
                {"name": "read_file", "args": {"Path": "own.txt"}},
            ],
        ),
        row("GENERIC", content="one"),
        row("GENERIC", content="two"),
        row("ERROR_MESSAGE", error="synthetic failure"),
        row("CHECKPOINT", content="hidden summary"),
    ]


def test_offsets_pairing_and_append_reads_agree_with_duplicate_steps() -> None:
    source = [FileRow(i * 100, (i + 1) * 100, r) for i, r in enumerate(rows())]
    whole = EntryParser(UnreadRows()).entries(source)
    live = EntryParser(UnreadRows())
    assert whole == tuple(e for r in source for e in live.entries([r]))
    calls = [e for e in whole if isinstance(e, ToolCall)]
    results = [e for e in whole if isinstance(e, ToolResult)]
    assert [e.call_id for e in results] == [e.call_id for e in calls]
    assert len({e.key for e in whole}) == len(whole)
    assert any(isinstance(e, Failure) for e in whole)


def test_notices_do_not_break_continuation_and_invalid_is_an_error() -> None:
    records = [
        row("PLANNER_RESPONSE", tool_calls=[{"name": "run_command", "args": {"synthetic": True}}]),
        row("GENERIC", status="RUNNING", content="background"),
        row(
            "SYSTEM_MESSAGE",
            content="The following is a <SYSTEM_MESSAGE> from the CLI.\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=t sender=c/task-1 priority=normal content=done\n</SYSTEM_MESSAGE>",
        ),
        row("GENERIC", status="INVALID", content="failed", error="bad argument"),
    ]
    entries = EntryParser(UnreadRows()).entries(
        [FileRow(i, i + 1, r) for i, r in enumerate(records)]
    )
    result = [e for e in entries if isinstance(e, ToolResult)]
    assert len(result) == 2
    assert result[0].call_id == result[1].call_id
    assert result[1].status is ToolStatus.ERROR
    assert "bad argument" in result[1].content
    assert any(isinstance(e, Notice) for e in entries)


def test_invalid_input_and_notice_report_shape_without_logging_body() -> None:
    bad = [
        FileRow(0, 1, row("USER_INPUT", content=7)),
        FileRow(1, 2, row("SYSTEM_MESSAGE", content="DO_NOT_LOG_SYNTHETIC_BODY")),
    ]
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        assert EntryParser(UnreadRows()).entries(bad) == ()
    finally:
        logger.remove(sink)
    assert len(messages) == 2
    assert "DO_NOT_LOG_SYNTHETIC_BODY" not in "".join(messages)


def test_cli_reminder_system_message_is_ignored_without_unread_warning() -> None:
    reminder = (
        "The following is a <SYSTEM_MESSAGE> not actually sent by the user. It is provided by the "
        "system as important information to pay attention to.\n\n"
        "<SYSTEM_MESSAGE>\n"
        "Reminder: work efficiently. In this turn, issue in parallel every independent search, "
        "read and edit or write you need next.\n"
        "</SYSTEM_MESSAGE>"
    )
    records = [FileRow(0, 1, row("SYSTEM_MESSAGE", content=reminder))]
    warnings: list[str] = []
    sink = logger.add(lambda message: warnings.append(str(message)), level="WARNING")
    try:
        assert EntryParser(UnreadRows()).entries(records) == ()
    finally:
        logger.remove(sink)
    assert warnings == []


def legacy_marker(key: str) -> str:
    return f"<!-- meiva-input:{hashlib.sha256(key.encode()).hexdigest()} -->"


@pytest.mark.parametrize(
    "body",
    [
        "before <USER_REQUEST>literal opening after",
        "before <USER_REQUEST>nested</USER_REQUEST> after",
        "before </USER_REQUEST>literal closing after",
    ],
)
def test_literal_request_tags_keep_the_whole_text_and_the_bound_key_names_the_input(
    body: str,
) -> None:
    content = (
        f"<USER_REQUEST>\n{body}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>time</ADDITIONAL_METADATA>"
    )
    records = [FileRow(100, 200, row("USER_INPUT", content=content, meiva_input_key="inbound-1"))]
    wire = wire_id("inbound-1")
    whole = EntryParser(UnreadRows()).entries(records)
    live = EntryParser(UnreadRows())
    assert whole == tuple(entry for record in records for entry in live.entries([record]))
    assert len(whole) == 1 and isinstance(whole[0], HumanInput)
    assert whole[0].text == body
    assert whole[0].wire_id == wire


def test_a_row_no_ledger_binds_is_never_wanted_matched_by_text_or_shown(tmp_path: Path) -> None:
    pasted = legacy_marker("inbound-2")
    records = [
        row("USER_INPUT", content="<USER_REQUEST>hello</USER_REQUEST>"),
        row("USER_INPUT", content=f"<USER_REQUEST>\nhi\n{pasted}\n</USER_REQUEST>"),
    ]
    text = "".join(json.dumps(r) + "\n" for r in records)
    file_rows = [FileRow(0, 1, records[0]), FileRow(1, 2, records[1])]
    entries = EntryParser(UnreadRows()).entries(file_rows)
    wires = [e.wire_id for e in entries if isinstance(e, HumanInput)]
    assert wires == ["agy-unmarked:0", "agy-unmarked:1"]
    shown = window(write(tmp_path / "record.jsonl", text), harness="antigravity").items
    assert [p.item for p in shown if p.item.kind == "user_message"] == []


def test_a_row_with_a_legacy_first_line_marker_is_named_in_the_same_namespace_as_a_bound_key() -> (
    None
):
    legacy = row(
        "USER_INPUT", content=f"<USER_REQUEST>\n{legacy_marker('inbound-7')}\nold\n</USER_REQUEST>"
    )
    bound = row(
        "USER_INPUT", content="<USER_REQUEST>\nnew\n</USER_REQUEST>", meiva_input_key="inbound-8"
    )
    records = [FileRow(100, 200, legacy), FileRow(200, 300, bound)]
    humans = [e for e in EntryParser(UnreadRows()).entries(records) if isinstance(e, HumanInput)]
    assert [(h.wire_id, h.text) for h in humans] == [
        (wire_id("inbound-7"), "old"),
        (wire_id("inbound-8"), "new"),
    ]
