from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import uuid4

from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.record.read import project_confirmed_rows
from base.agents.runtime_events.timing import (
    BlockIdentity,
    BlockObservation,
    ObservationLedger,
)
from base.lm.harness.antigravity.transcript.window import EntryParser
from base.lm.harness.session.transcript.entries import ToolResult
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from services.agent_runner.agent_host.runtime_timeline import (
    TimelineScope,
    external_timeline_origin,
    timeline_id,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceCandidate,
    read_jsonl,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    RecoveryBinding,
    SourceWatermark,
)
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import (
    RecordSettlement,
    index_record_rows,
)
from services.agent_runner.agent_host.scheduling.record_recovery.timeline_turns import (
    RecordTurnIds,
)

_STAMP = "2026-12-07T04:00:00.000Z"


def _write_rows(path: Path, raw_rows: list[dict[str, object]]) -> list[SourceCandidate]:
    text = "".join(json.dumps(row) + "\n" for row in raw_rows)
    _ = path.write_text(text, encoding="utf-8")
    batch = read_jsonl(
        path,
        cut=ZERO_CUT,
        end=None,
        budget=ReadBudget(max_bytes=1024 * 1024, max_rows=200),
    )
    return list(batch.candidates)


def _sample_watermark(record_path: Path) -> SourceWatermark:
    return SourceWatermark(
        binding_id=uuid4(),
        source_kind=RECORD,
        source_identity="id",
        locator=str(record_path),
        record_revision="1",
        epoch_start=0,
        start_anchor_digest="",
        legacy_settled_cut=0,
        complete_position=0,
        anchor_digest="",
        handoff_end=0,
        handoff_anchor_digest="",
        range_end=None,
        ordinal=0,
        seal_id=None,
        end_anchor_digest=None,
        observation=None,
        pending_refs=[],
        settled_keys=[],
    )


def _pair_with_prefix(
    recovery: RecordRecovery,
    watermark: SourceWatermark,
    pending_row: SourceCandidate,
    generic_row: SourceCandidate,
) -> dict[int, ToolResult]:
    prefix = recovery._agy_timeline_prefix(watermark, (pending_row, generic_row))
    combined = {
        row.offset: row
        for row in (
            *prefix,
            FileRow(pending_row.main_offset or 0, pending_row.record_end or 0, pending_row.data),
            FileRow(generic_row.main_offset or 0, generic_row.record_end or 0, generic_row.data),
        )
    }
    entries = EntryParser(UnreadRows()).entries(tuple(combined[pos] for pos in sorted(combined)))
    return {e.order.seq: e for e in entries if isinstance(e, ToolResult)}


def test_agy_timeline_prefix_bridges_pending_gap_so_later_generics_never_hijack_old_call(
    tmp_path: Path,
) -> None:
    record_path = tmp_path / "transcript_full.jsonl"
    raw_rows: list[dict[str, object]] = [
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 1,
            "created_at": _STAMP,
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "bg_cmd"}}],
        },
        {
            "type": "GENERIC",
            "status": "RUNNING",
            "step_index": 2,
            "created_at": _STAMP,
            "content": "Tool is running as a background task with task id: c/task-2",
        },
        {
            "type": "PLANNER_RESPONSE",
            "status": "GENERATING",
            "step_index": 3,
            "created_at": _STAMP,
            "content": "",
        },
    ]
    for idx in range(4):
        step = 3 + idx * 2
        raw_rows.extend(
            [
                {
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "step_index": step,
                    "created_at": _STAMP,
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": f"cmd-{idx}"}}],
                },
                {
                    "type": "GENERIC",
                    "status": "DONE",
                    "step_index": step + 1,
                    "created_at": _STAMP,
                    "content": f"output-{idx}",
                },
            ]
        )

    candidates = _write_rows(record_path, raw_rows)
    pending_bg_generic = candidates[1]
    recovery = RecordRecovery(
        cast(RecordStore, object()),
        budget=ReadBudget(max_bytes=1024 * 1024, max_rows=200),
        scan_limit=10,
        check_interval_s=0.0,
    )
    watermark = _sample_watermark(record_path)

    seen_call_ids: list[str] = []
    for idx in range(4):
        planner_cand = candidates[3 + idx * 2]
        generic_cand = candidates[4 + idx * 2]
        by_offset = _pair_with_prefix(recovery, watermark, pending_bg_generic, generic_cand)
        assert by_offset[pending_bg_generic.main_offset or 0].call_id == "agy:0:call:0"
        expected_call = f"agy:{planner_cand.main_offset}:call:0"
        actual_call = by_offset[generic_cand.main_offset or 0].call_id
        assert actual_call == expected_call
        seen_call_ids.append(actual_call)

    assert len(set(seen_call_ids)) == 4


def test_active_turn_attribution_defers_unobserved_tool_call_and_never_claims_pre_turn_rows() -> (
    None
):
    agent_id = 2697
    epoch = 1
    context = uuid4()
    active_turn = uuid4()
    session_id = "sess-agy-1"
    origin = external_timeline_origin(epoch, "antigravity", session_id)
    turn_started = datetime(2026, 12, 7, 4, 10, 0, 500000, tzinfo=UTC)
    now = turn_started + timedelta(seconds=2)

    observations = ObservationLedger(64)
    observations.open_turn(
        str(active_turn),
        agent_id=agent_id,
        harness="antigravity",
        now=lambda: now,
        started_at=turn_started,
    )

    pre_turn_row = FileRow(
        0,
        100,
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 1,
            "created_at": "2026-12-07T04:09:50Z",
            "content": "old reply before turn opened",
        },
    )
    active_planner_row = FileRow(
        100,
        300,
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 2,
            "created_at": "2026-12-07T04:10:00Z",
            "thinking": "checking status",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls"}}],
        },
    )
    reasoning_block = timeline_id(origin, "agy:100:thinking")
    _ = observations.observe(
        BlockIdentity(str(active_turn), "reasoning", str(reasoning_block)),
        BlockObservation(turn_started, turn_started + timedelta(milliseconds=100)),
        initial=True,
    )

    projected = project_confirmed_rows(
        (pre_turn_row, active_planner_row),
        "antigravity",
        policy=ReplyPolicy(False, "naive"),
        render_tool=format_tool_use,
        unread=UnreadRows(),
        load_sent=lambda _until, _wanted: {},
    )
    binding = RecoveryBinding(
        binding_id=uuid4(),
        agent_id=agent_id,
        machine="company-mini",
        epoch=epoch,
        harness="antigravity",
        session_id=session_id,
        placement_revision=1,
        process_generation=1,
        state="active",
        revision=1,
    )
    scope = TimelineScope(epoch=epoch, context_id=context, mode="naive", reference_ready=True)
    turns = RecordTurnIds(origin, {}, preceding=None, implicit_continuation_only=True)
    settlement = RecordSettlement({0: "dig-0", 100: "dig-100"})

    events, _ = index_record_rows(
        binding,
        0,
        scope,
        context,
        turns,
        (pre_turn_row, active_planner_row),
        projected,
        pickup_ids=set(),
        observations=observations,
        settlement=settlement,
    )

    by_kind = {event.kind.value: event for event in events}
    assert by_kind["reply"].turn_id is None
    assert by_kind["reasoning"].turn_id == active_turn
    assert "tool_call" not in by_kind
    assert any(ref.endswith(f":{active_turn}") for ref in settlement.pending)


def test_same_second_cross_turn_trailing_row_is_never_misattributed_to_new_active_turn() -> None:
    agent_id = 2697
    epoch = 1
    context = uuid4()
    turn1, turn2 = uuid4(), uuid4()
    session_id = "sess-agy-same-sec"
    origin = external_timeline_origin(epoch, "antigravity", session_id)
    turn1_started = datetime(2026, 12, 7, 12, 0, 1, 0, tzinfo=UTC)
    turn1_ended = datetime(2026, 12, 7, 12, 0, 5, 200000, tzinfo=UTC)
    turn2_started = datetime(2026, 12, 7, 12, 0, 5, 600000, tzinfo=UTC)
    now = datetime(2026, 12, 7, 12, 0, 6, 500000, tzinfo=UTC)

    observations = ObservationLedger(64)
    observations.open_turn(
        str(turn1),
        agent_id=agent_id,
        harness="antigravity",
        now=lambda: turn1_ended,
        started_at=turn1_started,
    )
    observations.end_turn(str(turn1), ended_at=turn1_ended)
    observations.open_turn(
        str(turn2),
        agent_id=agent_id,
        harness="antigravity",
        now=lambda: now,
        started_at=turn2_started,
    )

    trailing_turn1_row = FileRow(
        500,
        650,
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 4,
            "created_at": "2026-12-07T12:00:05Z",
            "content": "turn 1 trailing reply",
        },
    )
    turn2_input_row = FileRow(
        700,
        850,
        {
            "type": "USER_INPUT",
            "status": "DONE",
            "step_index": 5,
            "created_at": "2026-12-07T12:00:05Z",
            "content": "<USER_REQUEST>next prompt</USER_REQUEST>",
        },
    )
    turn2_next_sec_row = FileRow(
        900,
        1050,
        {
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "step_index": 6,
            "created_at": "2026-12-07T12:00:06Z",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pwd"}}],
        },
    )
    rows = (trailing_turn1_row, turn2_input_row, turn2_next_sec_row)
    projected = project_confirmed_rows(
        rows,
        "antigravity",
        policy=ReplyPolicy(False, "naive"),
        render_tool=format_tool_use,
        unread=UnreadRows(),
        load_sent=lambda _until, _wanted: {},
    )
    binding = RecoveryBinding(
        binding_id=uuid4(),
        agent_id=agent_id,
        machine="company-mini",
        epoch=epoch,
        harness="antigravity",
        session_id=session_id,
        placement_revision=1,
        process_generation=1,
        state="active",
        revision=1,
    )
    scope = TimelineScope(epoch=epoch, context_id=context, mode="naive", reference_ready=True)
    turns = RecordTurnIds(origin, {}, preceding=None, implicit_continuation_only=True)
    settlement = RecordSettlement({500: "dig-500", 700: "dig-700", 900: "dig-900"})

    events, _ = index_record_rows(
        binding,
        0,
        scope,
        context,
        turns,
        rows,
        projected,
        pickup_ids=set(),
        observations=observations,
        settlement=settlement,
    )

    by_offset = {event.start_pos: event for event in events}
    assert 500 in by_offset
    assert by_offset[500].turn_id is None
    assert not any(ref.startswith("timeline-row:500:") for ref in settlement.pending)
    assert 900 not in by_offset
    assert any(
        ref.startswith("timeline-row:900:") and ref.endswith(f":{turn2}")
        for ref in settlement.pending
    )

    standalone_projected = project_confirmed_rows(
        (trailing_turn1_row,),
        "antigravity",
        policy=ReplyPolicy(False, "naive"),
        render_tool=format_tool_use,
        unread=UnreadRows(),
        load_sent=lambda _until, _wanted: {},
    )
    standalone_settlement = RecordSettlement({500: "dig-500"})
    standalone_events, _ = index_record_rows(
        binding,
        0,
        scope,
        context,
        turns,
        (trailing_turn1_row,),
        standalone_projected,
        pickup_ids=set(),
        observations=observations,
        settlement=standalone_settlement,
    )
    assert len(standalone_events) == 1
    assert standalone_events[0].turn_id is None
    assert standalone_settlement.pending == set()
