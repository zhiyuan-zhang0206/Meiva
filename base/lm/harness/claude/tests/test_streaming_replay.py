from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.events import AssistantText, ReasoningText
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.claude.mapping import StreamedMessage, map_message
from base.lm.harness.claude.transcript.parse import ParseState, parse_row
from base.lm.harness.session.transcript.entries import AgentText, Reasoning

STREAMING = Path(__file__).parent / "fixtures" / "streaming"


def _lines(scenario: str, name: str) -> list[dict[str, object]]:
    path = next(
        path
        for path in STREAMING.glob("*/*.jsonl")
        if path.parent.name == scenario and path.name == name
    )
    rows = [object_of(json.loads, line) for line in path.read_text().splitlines()]
    return [row for row in rows if is_object_dict(row)]


@pytest.mark.parametrize(
    ("scenario", "streams"), [("blank_text_block", True), ("non_streaming_fallback", False)]
)
def test_a_finished_block_carries_the_id_its_record_row_has(scenario: str, streams: bool) -> None:
    streamed = StreamedMessage()
    finished = [
        (event.block, event.text, event.already_streamed)
        for frame in _lines(scenario, "stream.jsonl")
        for event in map_message(frame, turn_id="turn", streamed=streamed)
        if isinstance(event, AssistantText | ReasoningText)
    ]
    recorded = [
        (entry.block, entry.text, streams)
        for line, row in enumerate(_lines(scenario, "record.jsonl"))
        for entry in parse_row(ParseState(), row, line=line)[1]
        if isinstance(entry, AgentText | Reasoning) and entry.text.strip()
    ]
    assert len(recorded) >= 5
    assert finished == recorded
