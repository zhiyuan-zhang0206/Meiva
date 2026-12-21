from __future__ import annotations

import pytest
from pydantic import TypeAdapter, ValidationError

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_note_registry import (
    CORE_NOTE_DESCRIPTORS,
    DEFAULT_SYSTEM_NOTE_DESCRIPTOR,
    HARNESS_NOTE_DESCRIPTORS,
    TIMELINE_NOTE_REGISTRY,
    HarnessNoteDescriptor,
    export_note_registry,
    is_registered_note_type,
    lookup_note_descriptor,
    validate_note_registry,
)
from base.api_contracts.conversation.timeline_v4 import (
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

_FRAME_ADAPTER: TypeAdapter[TimelineStreamFrame] = TypeAdapter(TimelineStreamFrame)


def test_locked_six_kind_closed_vocabulary() -> None:
    assert {k.value for k in TimelineItemKind} == {
        "user_message",
        "assistant_message",
        "reasoning",
        "tool_call",
        "tool_call_output",
        "system_note",
    }
    forbidden = {
        "system_prompt",
        "compact_request",
        "agent_code",
        "code_output",
        "system_marker",
        "inbound_chat",
        "agent_chat",
        "agent_reasoning",
        "attach",
    }
    assert not forbidden.intersection(k.value for k in TimelineItemKind)


def test_status_transition_state_machine() -> None:
    assert {s.value for s in TimelineItemStatus} == {
        "pending",
        "streaming",
        "completed",
        "failed",
        "interrupted",
    }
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


def test_two_layer_note_registry_layers() -> None:
    validated = validate_note_registry(CORE_NOTE_DESCRIPTORS, HARNESS_NOTE_DESCRIPTORS)
    assert validated == TIMELINE_NOTE_REGISTRY
    assert {d.note_type for d in CORE_NOTE_DESCRIPTORS} == {
        "peer_message",
        "question_answer",
        "platform_notice",
    }
    assert lookup_note_descriptor("peer_message").layer == "meta_harness"
    assert lookup_note_descriptor("question_answer").icon == "message-circle-check"
    assert lookup_note_descriptor("platform_notice").icon == "info"
    meiva_notes = {d.note_type for d in HARNESS_NOTE_DESCRIPTORS if d.harness is Harness.MEIVA}
    assert meiva_notes == {"attach", "compact_summary", "compact_request", "background_task"}
    assert lookup_note_descriptor("attach", Harness.MEIVA).icon == "paperclip"
    assert (
        lookup_note_descriptor("background_task", Harness.CLAUDE_CODE).harness
        is Harness.CLAUDE_CODE
    )


def test_antigravity_note_registry_entries() -> None:
    agy_notes = {d.note_type for d in HARNESS_NOTE_DESCRIPTORS if d.harness is Harness.ANTIGRAVITY}
    assert agy_notes == {
        "compact_summary",
        "background_task",
        "subagent_message",
        "scheduled_wake",
    }
    assert lookup_note_descriptor("subagent_message", Harness.ANTIGRAVITY).icon == "messages-square"
    assert lookup_note_descriptor("scheduled_wake", Harness.ANTIGRAVITY).icon == "clock"


def test_note_registry_lookup_fallback_and_export() -> None:
    assert lookup_note_descriptor("compact_summary", Harness.CODEX).harness is Harness.CODEX
    assert (
        lookup_note_descriptor("compact_summary", Harness.ANTIGRAVITY).harness
        is Harness.ANTIGRAVITY
    )
    assert lookup_note_descriptor("attach") is DEFAULT_SYSTEM_NOTE_DESCRIPTOR
    assert lookup_note_descriptor("attach", Harness.CODEX) is DEFAULT_SYSTEM_NOTE_DESCRIPTOR
    assert (
        lookup_note_descriptor("future_unknown_note", Harness.MEIVA)
        is DEFAULT_SYSTEM_NOTE_DESCRIPTOR
    )
    assert lookup_note_descriptor(None) is DEFAULT_SYSTEM_NOTE_DESCRIPTOR
    assert not is_registered_note_type("future_unknown_note", Harness.MEIVA)
    assert is_registered_note_type("compact_summary", "codex")
    exported = export_note_registry()
    assert set(exported) == {"default", "core", "harnesses"}


def test_note_registry_rejects_shadowing_duplicates_and_layer_mismatch() -> None:
    with pytest.raises(ValidationError):
        HarnessNoteDescriptor(
            layer="meta_harness",
            harness=Harness.MEIVA,
            note_type="peer_message",
            label="Bad",
            icon="info",
        )
    with pytest.raises(ValidationError):
        HarnessNoteDescriptor(
            layer="harness",
            harness=None,
            note_type="attach",
            label="Bad",
            icon="paperclip",
        )
    shadow = HarnessNoteDescriptor(
        layer="harness",
        harness=Harness.CODEX,
        note_type="peer_message",
        label="Shadow",
        icon="info",
    )
    with pytest.raises(ValueError, match="cannot shadow core"):
        validate_note_registry(CORE_NOTE_DESCRIPTORS, (shadow,))
    with pytest.raises(ValueError, match="Duplicate harness note"):
        validate_note_registry(
            CORE_NOTE_DESCRIPTORS,
            (HARNESS_NOTE_DESCRIPTORS[0], HARNESS_NOTE_DESCRIPTORS[0]),
        )


def test_timeline_item_note_constraints_and_page_cursors() -> None:
    with pytest.raises(ValidationError):
        TimelineItemV4(
            seq="1",
            rev="1",
            item_id="t1",
            kind=TimelineItemKind.TOOL_CALL,
            status=TimelineItemStatus.COMPLETED,
            note_type="platform_notice",
            user_facing=False,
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
            user_facing=False,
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
        user_facing=False,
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
        user_facing=True,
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
