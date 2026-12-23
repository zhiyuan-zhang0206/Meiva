from __future__ import annotations

import json
from pathlib import Path

import pytest
import zstandard

from base.api_contracts.harness.values import TimelineItem
from base.lm.harness.session.transcript.record_file import UnreadRows, ZstdRecordFile
from base.log import logger
from meiva_meta_harness.agent_host.history.transcript_timeline.items import format_tool_use
from meiva_meta_harness.agent_host.history.transcript_timeline.record.read import (
    MAX_REQUEST_BYTES,
    read_window,
)
from meiva_meta_harness.agent_host.history.transcript_timeline.tests.support import (
    POLICY,
    fixture_text,
    generation,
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


def _offsets(text: str) -> set[int]:
    offsets, at = set[int](), 0
    for line in text.splitlines(keepends=True):
        offsets.add(at)
        at += len(line.encode())
    return offsets


def test_a_real_turn_is_named_by_the_offsets_of_its_rows(tmp_path: Path) -> None:
    text = fixture_text("basic")
    file = write(tmp_path / "basic.jsonl", text)
    result = window(file, sent={"basic-input": [inbound(5)]})
    items = [projected.item for projected in result.items]
    assert [item.kind for item in items] == BASIC_KINDS
    assert all(projected.offset in _offsets(text) for projected in result.items)
    assert [item.item_id for item in items] == [
        f"h{projected.offset}.0" for projected in result.items
    ]
    assert items[0].inbound_id == 5
    assert items[0].source == "user"
    assert not result.has_more
    assert result.size == len(text.encode())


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


def test_pages_before_a_cursor_tile_the_record_without_gaps_or_repeats(tmp_path: Path) -> None:
    text = fixture_text("long_session")
    file = write(tmp_path / "long.jsonl", text)
    whole = [p.item.item_id for p in window(file, limit=1000).items]
    pages: list[str] = []
    before: int | None = None
    while True:
        page = window(file, limit=4, before=before)
        ids = [p.item.item_id for p in page.items]
        pages = [*ids, *pages]
        if not page.has_more:
            break
        before = page.before
    assert pages == whole
    assert len(whole) > 8


def test_pages_above_a_floor_tile_the_rows_from_it_and_stop_there(tmp_path: Path) -> None:
    file = write(tmp_path / "long.jsonl", fixture_text("long_session"))
    whole = window(file, limit=1000).items
    floor = whole[len(whole) // 2].offset
    expected = [p.item.item_id for p in whole if p.offset >= floor]
    pages: list[str] = []
    before: int | None = None
    while True:
        page = window(file, limit=3, before=before, floor=floor)
        pages = [*(p.item.item_id for p in page.items), *pages]
        if not page.has_more:
            break
        before = page.before
    assert pages == expected
    assert window(file, limit=1000, floor=floor).has_more is False


def test_a_window_that_ends_at_its_floor_is_empty_and_final(tmp_path: Path) -> None:
    file = write(tmp_path / "long.jsonl", fixture_text("long_session"))
    floor = window(file, limit=1000).items[3].offset
    page = window(file, before=floor, floor=floor)
    assert (page.items, page.has_more) == ((), False)


@pytest.mark.parametrize("native_session", [False, True])
def test_a_call_without_a_result_is_running_until_its_result_is_in_the_record(
    tmp_path: Path, native_session: bool
) -> None:
    lines = fixture_text("basic").splitlines(keepends=True)
    call_at = next(i for i, line in enumerate(lines) if '"type":"tool_use"' in line)
    path = tmp_path / "record.jsonl"
    file = write(path, "".join(lines[: call_at + 1]))
    first = window(file, native_session=native_session)
    call = next(p.item for p in first.items if p.item.kind == "tool_call")
    assert call.activity_pending is True
    with path.open("a") as stream:
        _ = stream.writelines(lines[call_at + 1 :])
    updated = window(file, native_session=native_session)
    settled = next(p.item for p in updated.items if p.item.kind == "tool_call")
    assert settled.activity_pending is None
    assert settled.item_id == call.item_id, "the same item, updated in place"


def test_the_window_of_an_old_page_shows_no_call_as_running(tmp_path: Path) -> None:
    text = fixture_text("basic")
    file = write(tmp_path / "basic.jsonl", text)
    last = window(file).items[-1]
    older = window(file, before=last.offset).items
    assert all(p.item.activity_pending is None for p in older)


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


def test_a_request_reads_about_the_window_and_not_the_file(tmp_path: Path) -> None:
    turn = fixture_text("basic")
    small = write(tmp_path / "small.jsonl", "".join(generation(turn, i) for i in range(1, 40)))
    large = write(tmp_path / "large.jsonl", "".join(generation(turn, i) for i in range(1, 1600)))
    assert large.size() > 40 * small.size()
    _ = window(small, limit=20)
    _ = window(large, limit=20)
    assert large.bytes_read <= 2 * small.bytes_read
    assert large.bytes_read < large.size() / 40


def test_a_result_is_read_together_with_its_call(tmp_path: Path) -> None:
    turn = fixture_text("basic")
    file = write(tmp_path / "pairs.jsonl", "".join(generation(turn, i) for i in range(1, 30)))
    page = window(file, limit=3)
    kinds = [p.item.kind for p in page.items]
    assert kinds[0] != "tool_call_output", (
        "a window never starts with the result of a call it lacks"
    )


def _filler(megabytes: float) -> str:
    row = json.dumps({"type": "api-request-blob", "blob": "x" * 100_000}) + "\n"
    return row * int(megabytes * 1024 * 1024 / len(row))


def test_the_inbox_is_asked_only_about_a_stretch_with_a_persons_input(tmp_path: Path) -> None:
    lines = fixture_text("basic").splitlines(keepends=True)
    asked: list[int] = []

    def ask(_until: object, _wanted: object) -> dict[str, list[TimelineItem]]:
        asked.append(1)
        return {}

    def read(text: str) -> None:
        _ = read_window(
            write(tmp_path / "f.jsonl", text),
            harness="claude_code",
            limit=50,
            before=None,
            policy=POLICY,
            render_tool=format_tool_use,
            load_sent=ask,
            unread=UnreadRows(),
        )

    read("".join(line for line in lines if '"role":"user"' not in line or "tool_result" in line))
    assert asked == [], "no person's input in the rows, no query"
    read("".join(lines))
    assert asked != []


def test_a_sparse_record_costs_work_in_proportion_to_the_range_it_has_to_cover(
    tmp_path: Path,
) -> None:
    turn = fixture_text("basic")
    file = write(tmp_path / "sparse.jsonl", generation(turn, 1) + _filler(3) + generation(turn, 2))
    found = window(file, limit=50)
    assert [p.item.kind for p in found.items].count("assistant_message") == 2, (
        "both turns are reached"
    )
    assert file.bytes_read <= 3 * file.size(), (
        "the look-back doubles: a small multiple of the range"
    )


def test_a_request_never_reads_past_its_hard_cap_and_says_there_is_more(tmp_path: Path) -> None:
    file = write(tmp_path / "huge.jsonl", generation(fixture_text("basic"), 1) + _filler(40))
    found = window(file, limit=50)
    assert found.items == () and found.has_more
    assert file.bytes_read <= MAX_REQUEST_BYTES
    assert found.before is not None and 0 < found.before < file.size()
    second = window(file, limit=50, before=found.before)
    assert second.before is not None and second.before < found.before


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


def test_inclusive_anchor_keeps_every_block_of_the_complete_source_row(tmp_path: Path) -> None:
    text = with_wire_ids(fixture_text("basic"), {"ae862918-422f-52d6-87ee-116f8211642e": "group"})
    file = write(tmp_path / "group-anchor.jsonl", text)
    sent = {"group": [inbound(7, "first"), inbound(8, "second")]}
    rows = window(file, sent=sent).items
    target = next(item for item in rows if item.item.inbound_id == 8)
    inclusive = window(file, sent=sent, anchor=target.offset, limit=1)
    assert [item.item.inbound_id for item in inclusive.items if item.offset == target.offset] == [
        7,
        8,
    ]
    half_row = window(file, sent=sent, anchor=target.offset + 1, limit=1)
    assert half_row.items == ()


def test_inclusive_anchor_refuses_an_unfinished_or_over_budget_row(tmp_path: Path) -> None:
    partial = write(tmp_path / "partial-anchor.jsonl", '{"type":"assistant"')
    assert window(partial, anchor=0).items == ()
    oversized = write(
        tmp_path / "oversized-anchor.jsonl", '{"text":"' + "x" * MAX_REQUEST_BYTES + '"}\n'
    )
    assert window(oversized, anchor=0).items == ()
    assert oversized.bytes_read <= MAX_REQUEST_BYTES


@pytest.mark.parametrize("newer", [False, True])
@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("partial_next", [False, True])
def test_anchored_tool_activity_depends_on_reaching_record_tail(
    tmp_path: Path, newer: bool, compressed: bool, partial_next: bool
) -> None:
    lines = fixture_text("basic").splitlines(keepends=True)
    call_at = next(i for i, line in enumerate(lines) if '"type":"tool_use"' in line)
    prefix = "".join(lines[: call_at + 1])
    file = write(
        tmp_path / "anchor-tail.jsonl",
        prefix
        + ("".join(lines[call_at + 1 :]) if newer else "")
        + ('{"type":"assistant"' if partial_next else ""),
    )
    if compressed:
        packed = tmp_path / "anchor-tail.jsonl.zst"
        _ = packed.write_bytes(
            zstandard.ZstdCompressor().compress((tmp_path / "anchor-tail.jsonl").read_bytes())
        )
        file = ZstdRecordFile(packed)
    offset = len("".join(lines[:call_at]).encode())
    head_call = next(p.item for p in window(file).items if p.item.kind == "tool_call")
    assert head_call.activity_pending is (None if newer else True)
    call = next(p.item for p in window(file, anchor=offset).items if p.item.kind == "tool_call")
    assert call.activity_pending is (None if newer else True)


def test_incomplete_text_is_not_an_anchor_source_and_keeps_other_block_ids(tmp_path: Path) -> None:
    row = {
        "type": "assistant",
        "uuid": "aborted",
        "timestamp": "2026-11-18T00:00:00Z",
        "isAbortedMidStream": True,
        "message": {
            "id": "aborted",
            "content": [
                {"type": "text", "text": "unfinished"},
                {
                    "type": "tool_use",
                    "id": "complete-call",
                    "name": "Bash",
                    "input": {"command": "echo complete"},
                },
            ],
        },
    }
    file = write(tmp_path / "aborted.jsonl", json.dumps(row) + "\n")
    head = window(file)
    assert [(p.item.item_id, p.item.kind) for p in head.items] == [
        ("h0.0", "assistant_message"),
        ("h0.1", "tool_call"),
    ]
    anchored = window(file, anchor=0)
    assert [(p.item.item_id, p.item.kind) for p in anchored.items] == [("h0.1", "tool_call")]
    assert anchored.items[0].item.activity_pending is True
