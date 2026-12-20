from __future__ import annotations

import asyncio
from pathlib import Path

from base.clock import Clock
from base.clock.tests.fakes import clock_over
from base.clock.tests.manual_timers import ManualTimers
from meiva_meta_harness.harness.codex import CHILD_SILENCE_SECONDS
from meiva_meta_harness.harness.codex.tests.support import Harness, replay, start
from meiva_meta_harness.harness.delivery.tests.sent import send
from meiva_meta_harness.harness.events import (
    AssistantText,
    BridgeEvent,
    ToolResult,
    ToolUse,
    TurnCompleted,
    Usage,
)
from meiva_meta_harness.harness.session import BackgroundKind


async def test_only_parent_activity_reaches_the_bridge_stream(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        turn = await send(harness, "delegate")
        await harness.turn_started(1)
        replay(harness.server, "subagent_thread", "spawn")
        assert harness.session.background_work()
        _child(
            harness,
            "thread/tokenUsage/updated",
            turnId=harness.server.current_turn,
            tokenUsage={"last": {"inputTokens": 100, "outputTokens": 50}},
        )
        replay(harness.server, "subagent_thread", "child")
        replay(harness.server, "subagent_thread", "stranger")
        assert not harness.session.background_work()
        harness.server.usage(input_tokens=12, output_tokens=4)
        harness.server.message("DONE")
        harness.server.complete()
        outcome = await asyncio.wait_for(turn.outcome(), 2)
        assert outcome.text == "DONE"
        events: list[BridgeEvent] = harness.events
        assert [event.text for event in events if isinstance(event, AssistantText)] == ["DONE"]
        assert [
            (event.tool_use_id, event.parent_tool_use_id, event.turn_id)
            for event in events
            if isinstance(event, ToolUse)
        ] == [("call-spawn", None, turn.turn_id)]
        assert [
            (event.tool_use_id, event.parent_tool_use_id, event.turn_id)
            for event in events
            if isinstance(event, ToolResult)
        ] == [("call-spawn", None, turn.turn_id)]
        [completed] = [event for event in events if isinstance(event, TurnCompleted)]
        assert completed.turn_id == turn.turn_id
        assert completed.usage == Usage(input_tokens=12, output_tokens=4)
    finally:
        await harness.stop()


async def _spawn_then_finish_parent(tmp_path: Path, *, clock: Clock | None = None) -> Harness:
    harness = await start(tmp_path, clock=clock)
    turn = await send(harness, "delegate")
    await harness.turn_started(1)
    replay(harness.server, "subagent_thread", "spawn")
    harness.server.message("DONE")
    harness.server.complete()
    await asyncio.wait_for(turn.outcome(), 2)
    return harness


def _child(harness: Harness, method: str, **params: object) -> None:
    harness.server.emit(method, {"threadId": "child-thread-1", **params})


# meiva:note
# A child thread that is still working holds the session after the parent's turn ended: the host's
# idle TTL must not close the app-server it lives in.
# meiva:link meiva_meta_harness/harness/codex/docs/codex.md
async def test_a_working_child_holds_the_session_until_it_goes_idle(tmp_path: Path) -> None:
    harness = await _spawn_then_finish_parent(tmp_path)
    try:
        [held] = harness.session.background_work().items
        assert held.kind is BackgroundKind.AGENT
        assert held.description.startswith("Say the word ALPHA")
        _child(harness, "turn/started", turn={"id": "child-turn-1", "status": "inProgress"})
        assert harness.session.background_work(), "a turn of the child keeps it held"
        _child(harness, "turn/completed", turn={"id": "child-turn-1", "status": "completed"})
        assert not harness.session.background_work(), "an idle child is not work"
        _child(harness, "thread/status/changed", status={"type": "active", "activeFlags": []})
        assert harness.session.background_work(), "a child given more work holds it again"
        _child(harness, "thread/status/changed", status={"type": "idle"})
        assert not harness.session.background_work()
    finally:
        await harness.stop()


async def test_a_child_that_failed_or_was_closed_does_not_hold_the_session(
    tmp_path: Path,
) -> None:
    harness = await _spawn_then_finish_parent(tmp_path)
    try:
        _child(harness, "error", turnId="child-turn-1", willRetry=True, error={"message": "x"})
        assert harness.session.background_work(), "an error that will be retried is not the end"
        _child(harness, "error", turnId="child-turn-1", willRetry=False, error={"message": "x"})
        assert not harness.session.background_work()
        _child(harness, "turn/started", turn={"id": "child-turn-2", "status": "inProgress"})
        assert harness.session.background_work()
        harness.server.emit(
            "item/completed",
            {
                "threadId": harness.server.thread_id,
                "turnId": "t-after",
                "item": {
                    "type": "collabAgentToolCall",
                    "id": "call-close",
                    "tool": "closeAgent",
                    "status": "completed",
                    "receiverThreadIds": ["child-thread-1"],
                },
            },
        )
        assert not harness.session.background_work()
    finally:
        await harness.stop()


async def test_a_child_the_spawn_call_reports_finished_holds_nothing(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        turn = await send(harness, "delegate")
        await harness.turn_started(1)
        harness.server.emit(
            "item/completed",
            {
                "threadId": harness.server.thread_id,
                "turnId": harness.server.current_turn,
                "item": {
                    "type": "collabAgentToolCall",
                    "id": "call-spawn",
                    "tool": "spawnAgent",
                    "status": "completed",
                    "receiverThreadIds": ["child-thread-1"],
                    "prompt": "quick",
                    "agentsStates": {"child-thread-1": {"status": "completed", "message": "ok"}},
                },
            },
        )
        harness.server.complete()
        await asyncio.wait_for(turn.outcome(), 2)
        assert not harness.session.background_work()
    finally:
        await harness.stop()


async def test_a_child_that_goes_silent_stops_holding_the_session_after_the_bound(
    tmp_path: Path,
) -> None:
    timers = ManualTimers()
    harness = await _spawn_then_finish_parent(tmp_path, clock=clock_over(timers))
    try:
        timers.advance(CHILD_SILENCE_SECONDS - 1)
        assert harness.session.background_work(), "inside the bound it still holds"
        _child(
            harness,
            "item/completed",
            turnId="child-turn-1",
            item={"type": "agentMessage", "id": "m", "text": "still going", "phase": "commentary"},
        )
        timers.advance(CHILD_SILENCE_SECONDS - 1)
        assert harness.session.background_work(), "any frame of the child restarts the bound"
        timers.advance(2)
        assert not harness.session.background_work(), "no frame for the whole bound: finished"
        _child(harness, "turn/started", turn={"id": "child-turn-2", "status": "inProgress"})
        assert harness.session.background_work(), "a child that speaks again is working again"
    finally:
        await harness.stop()


async def test_a_child_that_ended_before_its_spawn_call_completed_is_not_held(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    try:
        turn = await send(harness, "delegate")
        await harness.turn_started(1)
        _child(harness, "turn/completed", turn={"id": "child-turn-1", "status": "completed"})
        replay(harness.server, "subagent_thread", "spawn")
        harness.server.complete()
        await asyncio.wait_for(turn.outcome(), 2)
        assert not harness.session.background_work(), (
            "its end came first and nothing clears it later"
        )
    finally:
        await harness.stop()


async def test_a_dead_app_server_holds_nothing(tmp_path: Path) -> None:
    harness = await _spawn_then_finish_parent(tmp_path)
    try:
        assert harness.session.background_work()
        await harness.server.close()
        assert not harness.session.background_work(), "nothing is running in a dead app-server"
    finally:
        await harness.stop()


async def test_a_child_that_only_sends_completed_items_is_held_across_the_bound(
    tmp_path: Path,
) -> None:
    timers = ManualTimers()
    harness = await _spawn_then_finish_parent(tmp_path, clock=clock_over(timers))
    try:
        for step in range(3):
            timers.advance(CHILD_SILENCE_SECONDS / 2)
            _child(
                harness,
                "item/completed",
                turnId="child-turn-1",
                item={
                    "type": "commandExecution",
                    "id": f"c{step}",
                    "command": "ls",
                    "status": "completed",
                },
            )
            assert harness.session.background_work(), "each completed item is a sign of life"
        timers.advance(CHILD_SILENCE_SECONDS)
        assert not harness.session.background_work()
    finally:
        await harness.stop()
