from __future__ import annotations

import json
from pathlib import Path

from meiva_meta_harness.harness.antigravity.timing_store import store_timings, timing_path
from meiva_meta_harness.harness.antigravity.trajectory import parse_trajectory
from meiva_meta_harness.harness.session.transcript.record_file import UnreadRows
from meiva_meta_harness.history.transcript_timeline.items import format_tool_use
from meiva_meta_harness.history.transcript_timeline.record.harness import record_file
from meiva_meta_harness.history.transcript_timeline.record.read import reasoning_refresh
from meiva_meta_harness.history.transcript_timeline.tests.support import POLICY, window


def test_native_duration_revises_only_same_reasoning_id_and_survives_cold_restart(
    tmp_path: Path,
) -> None:
    path = tmp_path / "transcript_full.jsonl"
    row = {
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "step_index": 0,
        "created_at": "2026-11-17T05:30:00Z",
        "thinking": "synthetic thought",
        "content": "MEIVA_DISPLAY_TO_USER\nanswer",
        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo fixture"}}],
    }
    path.write_text(json.dumps(row) + "\n")
    file = record_file("antigravity", path)
    before = window(file, harness="antigravity").timeline_items
    reasoning = next(item for item in before if item.kind == "agent_reasoning")
    assert reasoning.measured_duration_ms is None
    assert any(item.kind == "agent_chat" for item in before)
    native = parse_trajectory(
        {
            "status": "CASCADE_RUN_STATUS_IDLE",
            "numTotalSteps": 1,
            "trajectory": {
                "steps": [
                    {
                        "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                        "status": "CORTEX_STEP_STATUS_DONE",
                        "metadata": {"createdAt": "2026-11-17T05:30:00.123456789Z"},
                        "plannerResponse": {
                            "thinking": "synthetic thought",
                            "thinkingDuration": "30.265829s",
                        },
                    }
                ]
            },
        }
    )
    revision = file.revision()
    store_timings(path, native)
    assert file.revision() != revision
    refresh = reasoning_refresh(
        file,
        harness="antigravity",
        start=0,
        policy=POLICY,
        render_tool=format_tool_use,
        unread=UnreadRows(),
    )
    assert len(refresh.items) == 1
    item = refresh.items[0].item
    assert item.item_id == reasoning.item_id
    assert item.kind == "agent_reasoning" and item.measured_duration_ms == 30265
    assert refresh.turns_closed == 0 and not refresh.pending
    reloaded = window(record_file("antigravity", path), harness="antigravity").timeline_items
    assert [(i.item_id, i.measured_duration_ms) for i in reloaded] == [
        (i.item_id, 30265 if i.kind == "agent_reasoning" else i.measured_duration_ms)
        for i in before
    ]
    timing_path(path).unlink()
    lost = reasoning_refresh(
        file,
        harness="antigravity",
        start=0,
        policy=POLICY,
        render_tool=format_tool_use,
        unread=UnreadRows(),
    )
    assert lost.items[0].item.item_id == reasoning.item_id
    assert lost.items[0].item.measured_duration_ms is None
    assert record_file("codex", path).revision() == 0


def test_native_duration_advances_reasoning_created_at_to_completion_time(tmp_path: Path) -> None:
    path = tmp_path / "transcript_full.jsonl"
    row: dict[str, object] = {
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "step_index": 0,
        "created_at": "2026-11-17T05:30:00Z",
        "thinking": "synthetic thought",
        "content": "MEIVA_DISPLAY_TO_USER\nanswer",
        "tool_calls": [],
    }
    path.write_text(json.dumps(row) + "\n")
    native = parse_trajectory(
        {
            "status": "CASCADE_RUN_STATUS_IDLE",
            "numTotalSteps": 1,
            "trajectory": {
                "steps": [
                    {
                        "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                        "status": "CORTEX_STEP_STATUS_DONE",
                        "metadata": {"createdAt": "2026-11-17T05:30:00.123456789Z"},
                        "plannerResponse": {
                            "thinking": "synthetic thought",
                            "thinkingDuration": "30.265829s",
                        },
                    }
                ]
            },
        }
    )
    store_timings(path, native)
    items = window(record_file("antigravity", path), harness="antigravity").timeline_items
    reasoning = next(item for item in items if item.kind == "agent_reasoning")
    assert reasoning.measured_duration_ms == 30265
    assert reasoning.created_at == "2026-11-17T05:30:30.265000+00:00"
