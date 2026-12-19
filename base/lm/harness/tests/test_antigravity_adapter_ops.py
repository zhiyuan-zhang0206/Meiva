from __future__ import annotations

import json
from pathlib import Path

from base.lm.harness.antigravity.session import AgySession
from base.lm.harness.antigravity.tests.support import start, streaming_session
from base.lm.harness.events import BridgeEvent, ContextCompacted, ContextUsage


def _usage_update(used: int) -> dict[str, object]:
    return {"sessionUpdate": "usage_update", "used": used, "size": 1048576}


def _drain_events(session: AgySession, collected: list[BridgeEvent]) -> list[BridgeEvent]:
    while not session._events.empty():
        if isinstance(item := session._events.get_nowait(), BridgeEvent):
            collected.append(item)
    return collected


def _append_row(record: Path, row: dict[str, object]) -> None:
    with record.open("a", encoding="utf-8") as handle:
        _ = handle.write(json.dumps(row) + "\n")


def test_usage_update_emits_context_usage_and_a_checkpoint_emits_live_compaction(
    tmp_path: Path,
) -> None:
    session, _turn, emitted, record = streaming_session(tmp_path)
    session._handle_update(_usage_update(60))
    _ = _drain_events(session, emitted)
    assert [event for event in emitted if isinstance(event, ContextUsage)] == [
        ContextUsage(used_tokens=60, window_tokens=1048576, turn_id="turn-1")
    ]
    assert not [event for event in emitted if isinstance(event, ContextCompacted)]

    _append_row(record, {"type": "CHECKPOINT", "status": "DONE", "content": "compacted"})
    session._handle_update(_usage_update(20))
    _ = _drain_events(session, emitted)
    assert [event for event in emitted if isinstance(event, ContextCompacted)] == [
        ContextCompacted(turn_id="turn-1")
    ]
    assert [event for event in emitted if isinstance(event, ContextUsage)][-1] == ContextUsage(
        used_tokens=20, window_tokens=1048576, turn_id="turn-1"
    )
    assert session.context_usage() == ContextUsage(
        used_tokens=20, window_tokens=1048576, turn_id="turn-1"
    )

    session._handle_update(_usage_update(30))
    _ = _drain_events(session, emitted)
    assert len([event for event in emitted if isinstance(event, ContextCompacted)]) == 1


def test_existing_checkpoints_before_session_start_are_not_replayed(tmp_path: Path) -> None:
    session, _turn, emitted, record = streaming_session(tmp_path)
    _append_row(record, {"type": "CHECKPOINT", "status": "DONE", "content": "old"})
    session._observe_compaction(session.transcript(), emit=False)
    session._handle_update(_usage_update(10))
    _ = _drain_events(session, emitted)
    assert not [event for event in emitted if isinstance(event, ContextCompacted)]


async def test_compact_sends_a_slash_command_prompt_and_emits_context_compacted(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.compact()
        await harness.wait_for_type(ContextCompacted)
        [prompt] = harness.prompts()
        assert prompt["params"] == {
            "sessionId": "conv-acp",
            "prompt": [{"type": "text", "text": "/compact"}],
        }
        usage = await harness.wait_for_type(ContextUsage)
        assert usage.used_tokens == 10 and usage.window_tokens == 100
        assert harness.session.context_usage() == usage
    finally:
        await harness.stop()
