from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.lm.harness.session.transcript.record_file import (
    MAX_BLOCK_BYTES,
    RecordReadBudgetError,
)
from meiva_meta_harness.agent_host.history.transcript_timeline.tests.support import (
    fixture_text,
    generation,
    inbound,
    rows_of,
    window,
    with_wire_ids,
    write,
)
from meiva_meta_harness.domain.timeline.visibility import evaluate_item_visibility


def test_native_inputs_are_private_and_a_proved_input_keeps_its_envelope(tmp_path: Path) -> None:
    text = with_wire_ids(fixture_text("basic"), {"ae862918-422f-52d6-87ee-116f8211642e": "sent"})
    native = generation(text, 7)
    rows = rows_of(native)
    input_row = next(row for row in rows if row.get("type") == "user")
    attached = [
        {**input_row, "uuid": "meta-input", "isMeta": True},
        {**input_row, "uuid": "task-input", "origin": {"kind": "task-notification"}},
    ]
    file = write(
        tmp_path / "native.jsonl", text + native + "".join(json.dumps(r) + "\n" for r in attached)
    )
    items = window(file, native_session=True, sent={"sent": [inbound(5)]}).timeline_items
    inputs = [item for item in items if item.kind == "user_message"]
    assert [(item.inbound_id, item.source) for item in inputs] == [(5, "user"), (None, "native")]
    assert inputs[1].source == "native"
    assert all(
        not evaluate_item_visibility(item).user_facing
        for item in items
        if item.kind == "assistant_message"
    )
    assert any(item.kind == "system_note" and item.source == "background_task" for item in items)


def test_native_pages_keep_record_order_across_equal_missing_and_backward_dates(
    tmp_path: Path,
) -> None:
    stamps = ("2026-11-12T12:00:00Z", "2026-11-12T12:00:00Z", None, "2026-11-12T10:00:00Z")
    rows = [
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": index,
            "content": f"Reply {index}",
            **({"created_at": stamp} if stamp else {}),
        }
        for index, stamp in enumerate(stamps)
    ]
    file = write(tmp_path / "native.jsonl", "".join(json.dumps(row) + "\n" for row in rows))
    first = window(file, harness="antigravity", native_session=True, limit=2)
    assert first.before is not None
    older = window(file, harness="antigravity", native_session=True, limit=2, before=first.before)
    assert older.before is None
    items = (*older.items, *first.items)
    assert [item.offset for item in items] == sorted(item.offset for item in items)
    assert len(items) == len({item.item.item_id for item in items}) == 4
    assert [item.item.payload for item in items] == [f"Reply {i}" for i in range(4)]
    assert [item.at for item in items] == [
        "2026-11-12T12:00:00+00:00",
        "2026-11-12T12:00:00+00:00",
        None,
        "2026-11-12T10:00:00+00:00",
    ]


def test_a_tool_result_later_in_the_page_keeps_its_call(tmp_path: Path) -> None:
    lines = fixture_text("basic").splitlines(keepends=True)
    result = next(i for i, line in enumerate(lines) if '"type":"tool_result"' in line)
    reasoning = next(i for i in range(result, len(lines)) if '"type":"thinking"' in lines[i])
    lines.insert(result, lines.pop(reasoning))
    file = write(tmp_path / "interleaved.jsonl", "".join(lines))
    page = window(file, native_session=True, limit=3)
    assert [item.item.kind for item in page.items] == [
        "tool_call",
        "reasoning",
        "tool_call_output",
        "assistant_message",
    ]
    assert page.before is not None and page.before <= page.items[0].offset
    assert page.items[0].call_id == page.items[2].call_id


def test_record_budget_can_stop_at_an_unreadable_gap(tmp_path: Path) -> None:
    file = write(tmp_path / "large-row.jsonl", '{"value":"' + "x" * MAX_BLOCK_BYTES + '"}\n')
    with pytest.raises(RecordReadBudgetError, match="could not cross this row"):
        _ = window(file, native_session=True)
    assert file.bytes_read <= MAX_BLOCK_BYTES
