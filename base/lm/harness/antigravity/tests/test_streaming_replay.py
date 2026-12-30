from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from base.api_contracts.harness.arp.events import (
    ContextUsage,
    ReasoningDelta,
    RecordChanged,
    TextBlockCompleted,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnCompleted,
    Usage,
)
from base.lm.harness.antigravity.tests.support import make_session
from base.lm.harness.antigravity.transcript.snapshot import TranscriptSnapshot
from base.lm.harness.antigravity.turns.foreground import PromptTurn
from base.lm.harness.base_session import ActiveTurn


def _chunk(kind: str, text: str) -> dict[str, object]:
    return {"sessionUpdate": kind, "content": {"type": "text", "text": text}}


def test_acp_previews_stream_before_any_record_and_usage_updates_keep_the_block(
    tmp_path: Path,
) -> None:
    session = make_session(tmp_path)
    turn = PromptTurn(ActiveTurn(turn_id="turn", key="key", blocks=()), 0)
    session._prompt_turn = turn
    updates: tuple[dict[str, object], ...] = (
        _chunk("agent_thought_chunk", "think "),
        {"sessionUpdate": "usage_update", "used": 100, "size": 1000},
        _chunk("agent_thought_chunk", "now"),
        {"sessionUpdate": "tool_call", "toolCallId": "call", "name": "lookup"},
        {"sessionUpdate": "tool_call_update", "toolCallId": "call", "status": "completed"},
        _chunk("agent_message_chunk", "MEIVA_DIS"),
        {"sessionUpdate": "usage_update", "used": 101, "size": 1000},
        _chunk("agent_message_chunk", "PLAY_TO_USER\nlive draft"),
    )
    for update in updates:
        session._handle_update(update)

    events = [session._events.get_nowait() for _ in range(session._events.qsize())]
    _assert_preview_events(events)


def _assert_preview_events(events: Sequence[object]) -> None:
    thoughts = [e for e in events if isinstance(e, ReasoningDelta)]
    assert "".join(e.text for e in thoughts) == "think now"
    assert len({e.block for e in thoughts}) == 1
    assert [e.used_tokens for e in events if isinstance(e, ContextUsage)] == [100, 101]
    assert [e.tool_use_id for e in events if isinstance(e, ToolUse | ToolResult)] == [
        "call",
        "call",
    ]
    deltas = [e for e in events if isinstance(e, TextDelta)]
    assert "".join(e.text for e in deltas) == "MEIVA_DISPLAY_TO_USER\nlive draft"
    assert len({e.block for e in deltas}) == 1
    assert [e.kind for e in events if isinstance(e, TextBlockCompleted)] == ["reasoning"]
    assert not any(isinstance(e, RecordChanged | TurnCompleted) for e in events)


def test_interleaved_notices_leave_foreground_usage_uncertain() -> None:
    turn = PromptTurn(ActiveTurn(turn_id="turn", key="key", blocks=()), 0)
    turn.register_request(1, "key")
    rows: list[dict[str, object]] = [
        {"type": "USER_INPUT", "meiva_input_key": "key"},
        {
            "type": "SYSTEM_MESSAGE",
            "content": "[Message] timestamp=2026-11-16T19:38:44Z sender=conv/task-1 priority=normal content=wake",
        },
        {"type": "PLANNER_RESPONSE", "status": "DONE", "input_tokens": 40, "output_tokens": 7},
    ]
    completion = turn.complete(TranscriptSnapshot(rows, ()), "end_turn", "session", 1.0, 1)
    assert completion.usage_uncertain and completion.usage == Usage()
