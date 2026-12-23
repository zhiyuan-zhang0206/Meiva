from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.log import logger
from meiva_meta_harness.agent_host.history.transcript_timeline.tests.support import (
    fixture_text,
    inbound,
    window,
    with_wire_ids,
    write,
)

BASIC_KINDS = [
    "user_message",
    "reasoning",
    "tool_call",
    "tool_call_output",
    "reasoning",
    "assistant_message",
]


def test_a_real_turn_is_named_by_the_offsets_of_its_rows(tmp_path: Path) -> None:
    text = fixture_text("basic")
    file = write(tmp_path / "basic.jsonl", text)
    result = window(file, sent={"basic-input": [inbound(5)]})
    offsets, at = set[int](), 0
    for line in text.splitlines(keepends=True):
        offsets.add(at)
        at += len(line.encode())
    items = [projected.item for projected in result.items]
    assert [item.kind for item in items] == BASIC_KINDS
    assert all(projected.offset in offsets for projected in result.items)
    assert [item.item_id for item in items] == [
        f"h{projected.offset}.0" for projected in result.items
    ]
    assert items[0].inbound_id == 5
    assert items[0].source == "user"


def test_an_input_nobody_registered_is_not_shown(tmp_path: Path) -> None:
    file = write(tmp_path / "basic.jsonl", fixture_text("basic"))
    items = window(file).items
    assert [projected.item.kind for projected in items] == BASIC_KINDS[1:]


def test_one_input_of_several_messages_shows_one_item_per_message(tmp_path: Path) -> None:
    text = with_wire_ids(fixture_text("basic"), {"ae862918-422f-52d6-87ee-116f8211642e": "group"})
    file = write(tmp_path / "group.jsonl", text)
    items = window(file, sent={"group": [inbound(7, "first"), inbound(8, "second")]}).items
    shown = [projected.item for projected in items if projected.item.kind == "user_message"]
    assert [(item.inbound_id, item.payload) for item in shown] == [(7, "first"), (8, "second")]
    assert shown[0].item_id.split(".")[0] == shown[1].item_id.split(".")[0]
    assert [item.item_id.split(".")[1] for item in shown] == ["0", "1"]


def test_an_interrupted_turn_shows_the_interrupt_the_record_wrote(tmp_path: Path) -> None:
    file = write(tmp_path / "interrupt.jsonl", fixture_text("interrupt"))
    payloads = [p.item.payload for p in window(file).items if p.item.kind == "system_note"]
    assert "status:Turn interrupted" in payloads


# meiva:note
# A page shows a marker that is not a tagged note only as a `status:` or an `error:` line; any other payload it flags
# as a marker it does not recognise. A notice the CLI files (a finished background task) is such a marker.
@pytest.mark.parametrize(
    "scenario", ["compact", "long_session", "subagents", "interrupt", "api_error"]
)
def test_every_marker_of_a_record_is_a_line_a_page_shows(tmp_path: Path, scenario: str) -> None:
    file = write(tmp_path / f"{scenario}.jsonl", fixture_text(scenario))
    markers = [p.item for p in window(file).items if p.item.kind == "system_note"]
    assert markers
    assert [m.payload for m in markers if not m.payload.startswith(("status:", "error:"))] == []


# meiva:note
# A row of a kind the reader does not know is skipped and said once, so a CLI that begins to write something new is
# noticed and not silently missing from the timeline.
def test_a_row_the_reader_does_not_know_is_skipped_and_reported_once(tmp_path: Path) -> None:
    unknown = (
        json.dumps({"type": "mystery-row", "uuid": "u", "timestamp": "2026-11-01T00:00:00Z"}) + "\n"
    )
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        text = unknown + fixture_text("basic") + unknown + unknown
        kinds = [p.item.kind for p in window(write(tmp_path / "unknown.jsonl", text)).items]
    finally:
        logger.remove(sink)
    assert kinds == [k for k in BASIC_KINDS if k != "user_message"]
    assert len([m for m in messages if "mystery-row" in m]) == 1
