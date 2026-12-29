from __future__ import annotations

import pytest
from pydantic import TypeAdapter, ValidationError

from base.api_contracts.conversation.timeline.timeline_v4 import (
    MAX_ITEM_DELTA_BYTES,
    ItemDeltaFrame,
    ItemUpsertFrame,
    ResyncFrame,
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemStatus,
    TimelineItemV4,
    TimelinePageV4,
    TimelineStreamFrame,
    can_transition_status,
)
from base.api_contracts.runtime.agent.agent_contract import Harness

_FRAME_ADAPTER: TypeAdapter[TimelineStreamFrame] = TypeAdapter(TimelineStreamFrame)


def test_status_transition_state_machine() -> None:
    assert can_transition_status(TimelineItemStatus.PENDING, TimelineItemStatus.STREAMING)
    assert can_transition_status(TimelineItemStatus.STREAMING, TimelineItemStatus.COMPLETED)
    assert can_transition_status(TimelineItemStatus.STREAMING, TimelineItemStatus.INTERRUPTED)
    assert can_transition_status(TimelineItemStatus.INTERRUPTED, TimelineItemStatus.COMPLETED)
    assert can_transition_status(TimelineItemStatus.INTERRUPTED, TimelineItemStatus.FAILED)
    assert not can_transition_status(TimelineItemStatus.INTERRUPTED, TimelineItemStatus.STREAMING)
    assert not can_transition_status(TimelineItemStatus.COMPLETED, TimelineItemStatus.FAILED)
    assert not can_transition_status(TimelineItemStatus.COMPLETED, TimelineItemStatus.STREAMING)
    assert not can_transition_status(TimelineItemStatus.FAILED, TimelineItemStatus.COMPLETED)
    assert not can_transition_status(TimelineItemStatus.FAILED, TimelineItemStatus.PENDING)


def test_timeline_item_note_constraints_and_page_cursors() -> None:
    with pytest.raises(ValidationError):
        TimelineItemV4(
            seq="1",
            rev="1",
            item_id="t1",
            kind=TimelineItemKind.TOOL_CALL,
            status=TimelineItemStatus.COMPLETED,
            note_type="platform_notice",
            payload="ls",
        )
    with pytest.raises(ValidationError):
        TimelineItemV4(
            seq="1",
            rev="1",
            item_id="n1",
            kind=TimelineItemKind.SYSTEM_NOTE,
            status=TimelineItemStatus.COMPLETED,
            note_harness=Harness.MEIVA,
            payload="note",
        )
    note = TimelineItemV4(
        seq="1",
        rev="1",
        item_id="n1",
        kind=TimelineItemKind.SYSTEM_NOTE,
        status=TimelineItemStatus.COMPLETED,
        note_type="custom_future_note",
        note_harness=Harness.CODEX,
        payload="hello",
        body_state=TimelineBodyState.AVAILABLE,
        created_at="2026-12-20T18:00:01.123Z",
    )
    assert note.note_harness is Harness.CODEX
    with pytest.raises(ValidationError):
        TimelinePageV4(
            head_seq="2",
            head_rev="2",
            items=(note,),
            next_before_seq="1",
            next_after_seq="2",
            run_status="idle",
            server_now="2026-12-20T18:00:02Z",
        )


def test_sse_stream_frame_union_and_utf8_delta_budget() -> None:
    streaming = TimelineItemV4(
        seq="10",
        rev="12",
        item_id="m:1",
        kind=TimelineItemKind.ASSISTANT_MESSAGE,
        status=TimelineItemStatus.STREAMING,
        payload="",
    )
    upsert = ItemUpsertFrame(rev="12", item=streaming, delta_seq=0)
    parsed_upsert = _FRAME_ADAPTER.validate_json(upsert.model_dump_json())
    assert isinstance(parsed_upsert, ItemUpsertFrame)
    assert parsed_upsert.delta_seq == 0
    with pytest.raises(ValidationError):
        ItemUpsertFrame(rev="13", item=streaming, delta_seq=0)
    completed = streaming.model_copy(update={"status": TimelineItemStatus.COMPLETED})
    with pytest.raises(ValidationError):
        ItemUpsertFrame(rev="12", item=completed, delta_seq=1)
    delta = ItemDeltaFrame(item_id="m:1", base_rev="12", delta_seq=1, delta="hello 🌍")
    assert isinstance(_FRAME_ADAPTER.validate_json(delta.model_dump_json()), ItemDeltaFrame)
    oversized_cjk = "\u4e2d" * (MAX_ITEM_DELTA_BYTES // 3 + 1)
    with pytest.raises(ValidationError, match="UTF-8 bytes"):
        ItemDeltaFrame(item_id="m:1", base_rev="12", delta_seq=2, delta=oversized_cjk)
    resync = ResyncFrame(head_seq="10", head_rev="12", reason="cursor_behind")
    assert isinstance(_FRAME_ADAPTER.validate_json(resync.model_dump_json()), ResyncFrame)
