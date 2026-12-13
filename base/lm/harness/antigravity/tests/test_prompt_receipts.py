from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.lm.harness.antigravity.foreground import PromptTurn, PromptUsage, turn_usage
from base.lm.harness.antigravity.mapping import OutputProjection
from base.lm.harness.antigravity.session import ActiveTurn
from base.lm.harness.antigravity.transcript.snapshot import TranscriptSnapshot
from base.lm.harness.antigravity.transcript.window import EntryParser
from base.lm.harness.events import Usage
from base.lm.harness.session.transcript.entries import AgentText, ToolCall, ToolResult
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records


@pytest.mark.parametrize(
    ("total", "expected_output"),
    [(52, 5), (54, 7), (None, 5), (999, 5), ("54", 5)],
)
def test_prompt_billing_uses_total_to_detect_separate_thoughts(
    total: int | str | None, expected_output: int
) -> None:
    result = {
        "inputTokens": 10,
        "cachedReadTokens": 30,
        "cachedWriteTokens": 7,
        "outputTokens": 5,
        "thoughtTokens": 2,
    }
    report = PromptUsage.from_result(result if total is None else {**result, "totalTokens": total})
    assert report is not None
    assert report.output == 5 and report.thought == 2
    assert report.billed() == Usage(47, expected_output, 7, 30)

    steps = (Usage(40, 5, 0, 30), Usage(20, 9))
    cancelled = turn_usage((report,), steps, request_count=2, terminal_reported=False)
    assert cancelled.usage == Usage(67, expected_output + 9, 7, 30) and cancelled.uncertain


@pytest.fixture
def orchestrator_rows() -> list[dict[str, object]]:
    """Load counters and row order from an agy 1.5.20 Carbon round trip."""
    fixture = Path(__file__).with_name("fixtures") / "orchestrator_round_trip.jsonl"
    return [json.loads(line) for line in fixture.read_text().splitlines()]


def test_orchestrator_round_trip_stays_in_one_prompt(
    orchestrator_rows: list[dict[str, object]],
) -> None:
    rows = orchestrator_rows
    key = "one"
    turn = PromptTurn(ActiveTurn(turn_id="turn", key=key, blocks=()), 0)
    turn.register_request(1, key)
    turn.stop_reason = "end_turn"
    receipt = PromptUsage.from_result(
        {
            "inputTokens": 35474,
            "cachedReadTokens": 28574,
            "outputTokens": 1564,
            "thoughtTokens": 1181,
            "totalTokens": 65612,
        }
    )
    assert receipt is not None
    turn.reports[1] = receipt
    projection = OutputProjection(0, keys=[key])
    projection.pending.append(
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "LANTERN"}}
    )
    turn.prove_projection(projection, rows)
    [reply] = projection.project(rows)
    assert reply.input_key == key and reply.notice is None
    assert turn.projection_ready(projection, rows)
    done = turn.complete(TranscriptSnapshot(rows, ()), "end_turn", "conv", 0.0, 1)
    assert done.text == "LANTERN" and done.usage == Usage(64_048, 1_564, 0, 28_574)
    assert done.num_turns == len(done.steps) == 4 and not done.usage_uncertain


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
    assert not any(
        record["extra"].get("event") == "harness_record_row_unread" for record in loguru_records
    )
