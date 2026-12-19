from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from base.lm.harness.antigravity.config import require_compact_version
from base.lm.harness.antigravity.session import AgySession
from base.lm.harness.antigravity.session_ops import CompactionWatcher
from base.lm.harness.antigravity.tests.support import start, streaming_session
from base.lm.harness.antigravity.transcript.snapshot import TranscriptSnapshot
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.events import (
    BridgeEvent,
    ContextCompacted,
    ContextUsage,
    TurnCompleted,
    TurnStarted,
)
from base.lm.harness.session.failure import CompactWhileRunningError, HarnessCompactError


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


def test_compaction_watcher_rebaselines_replacement_and_truncation() -> None:
    checkpoint: dict[str, object] = {
        "type": "CHECKPOINT",
        "status": "DONE",
        "content": "compacted",
    }
    malformed: dict[str, object] = {
        "type": "CHECKPOINT",
        "status": "DONE",
        "content": "bad stamp",
        "created_at": "not-a-timestamp",
    }

    def snapshot(rows: list[dict[str, object]], file_id: tuple[int, int]) -> TranscriptSnapshot:
        return TranscriptSnapshot(list(rows), tuple(range(len(rows))), file_id=file_id)

    watcher = CompactionWatcher()
    first = snapshot([checkpoint], (1, 10))
    assert watcher.observe(first, baseline=True) == 0
    assert watcher.observe(snapshot([checkpoint, checkpoint], (1, 10))) == 1

    replaced = snapshot([checkpoint], (2, 20))
    assert watcher.observe(replaced) == 0
    assert watcher.observe(snapshot([checkpoint, checkpoint], (2, 20))) == 1

    truncated = snapshot([checkpoint], (2, 20))
    assert watcher.observe(truncated) == 0
    assert watcher.observe(snapshot([checkpoint, checkpoint], (2, 20))) == 1

    assert watcher.observe(snapshot([malformed], (3, 30))) == 0
    assert watcher.observe(snapshot([malformed, checkpoint], (3, 30))) == 1


async def test_existing_checkpoints_before_session_start_are_not_replayed(tmp_path: Path) -> None:
    harness = await start(
        tmp_path,
        pre_rows=[{"type": "CHECKPOINT", "status": "DONE", "content": "old"}],
    )
    try:
        await harness.session.compact()
        await harness.wait_for_type(ContextCompacted)
        await asyncio.sleep(0)
        events = [event for event in harness.events if isinstance(event, ContextCompacted)]
        assert events == [ContextCompacted(turn_id=None)]
        assert not [
            event for event in harness.events if isinstance(event, TurnStarted | TurnCompleted)
        ]
        assert harness.session.totals.turns == 0
    finally:
        await harness.stop()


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
        assert not [
            event for event in harness.events if isinstance(event, TurnStarted | TurnCompleted)
        ]
        assert harness.session.totals.turns == 0
    finally:
        await harness.stop()


async def test_compact_cli_error_raises_harness_compact_error(tmp_path: Path) -> None:
    harness = await start(tmp_path, extra_args=("--test-compact-error",))
    try:
        with pytest.raises(HarnessCompactError, match="compaction failed"):
            await harness.session.compact()
        assert not [event for event in harness.events if isinstance(event, ContextCompacted)]
    finally:
        await harness.stop()


async def test_compact_without_a_checkpoint_raises_harness_compact_error(tmp_path: Path) -> None:
    harness = await start(tmp_path, extra_args=("--test-compact-no-checkpoint",))
    try:
        with pytest.raises(HarnessCompactError, match="checkpoint"):
            await harness.session.compact()
    finally:
        await harness.stop()


async def test_compact_refuses_while_a_turn_is_running(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.deliver([HarnessInput.of(key="k1", text="hold")])
        await harness.wait_for_type(TurnStarted)
        await harness.wait_for_method("session/prompt")
        with pytest.raises(CompactWhileRunningError):
            await harness.session.compact()
        assert len(harness.prompts()) == 1
    finally:
        await harness.stop()


async def test_compact_cli_exit_mid_compact_raises_harness_compact_error(tmp_path: Path) -> None:
    harness = await start(tmp_path, extra_args=("--test-compact-exit",))
    try:
        with pytest.raises(HarnessCompactError, match="compaction"):
            await harness.session.compact()
    finally:
        await harness.stop()


def test_compact_version_gate_names_the_minimum() -> None:
    require_compact_version("1.5.0")
    require_compact_version("1.6.1")
    with pytest.raises(RuntimeError, match=r"agy 1\.5\.0 or later"):
        require_compact_version("1.4.12")
    with pytest.raises(RuntimeError, match=r"agy 1\.5\.0 or later"):
        require_compact_version(None)
