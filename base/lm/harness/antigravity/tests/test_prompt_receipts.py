from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.lm.harness.antigravity.transcript.window import EntryParser
from base.lm.harness.session.transcript.entries import AgentText, ToolCall, ToolResult
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records


@pytest.fixture
def orchestrator_rows() -> list[dict[str, object]]:
    """Load a written round trip whose row order follows agy 1.5.20."""
    fixture = Path(__file__).with_name("fixtures") / "orchestrator_round_trip.jsonl"
    return [json.loads(line) for line in fixture.read_text().splitlines()]


def test_orchestrator_transcript_pairs_tools_across_handoffs(
    orchestrator_rows: list[dict[str, object]], loguru_records: LogRecords
) -> None:
    rows = orchestrator_rows
    entries = EntryParser(UnreadRows()).entries(
        [FileRow(offset=index, end=index + 1, row=row) for index, row in enumerate(rows)]
    )
    calls = [entry for entry in entries if isinstance(entry, ToolCall)]
    results = [entry for entry in entries if isinstance(entry, ToolResult)]
    assert [call.name for call in calls] == ["exit_plan_mode", "read_file", "enter_plan_mode"]
    assert [result.call_id for result in results] == [call.call_id for call in calls]
    assert [entry.text for entry in entries if isinstance(entry, AgentText)] == ["LANTERN"]
    assert not loguru_records.extras(event="harness_record_row_unread")
