from __future__ import annotations

import json
from pathlib import Path

import pytest

from meiva_meta_harness.agent_host.history.transcript_timeline.record.harness import record_file
from meiva_meta_harness.agent_host.history.transcript_timeline.tests.support import window


@pytest.mark.parametrize("native_duration", [None, "30.265829s"])
def test_reasoning_uses_only_the_native_transcript(
    tmp_path: Path, native_duration: str | None
) -> None:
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
    if native_duration is not None:
        row["thinkingDuration"] = native_duration
    _ = path.write_text(json.dumps(row) + "\n")
    items = window(record_file("antigravity", path), harness="antigravity").timeline_items
    reasoning = next(item for item in items if item.kind == "reasoning")
    assert reasoning.payload == "synthetic thought"
    assert reasoning.measured_duration_ms == (30265 if native_duration else None)
    assert reasoning.created_at == (
        "2026-11-17T05:30:30.265000+00:00" if native_duration else "2026-11-17T05:30:00+00:00"
    )
    assert any(item.kind == "assistant_message" for item in items)
