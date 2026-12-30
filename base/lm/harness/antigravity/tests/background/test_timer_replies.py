from __future__ import annotations

import asyncio
from pathlib import Path

from base.api_contracts.harness.arp.events import (
    SessionFailed,
    ToolUse,
    TurnCompleted,
    TurnFaulted,
    Usage,
)
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.manual_timers import ManualTimers
from base.lm.harness.antigravity.tests.support import Harness, start
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session import BackgroundItem, BackgroundKind


async def _next_prompt(harness: Harness, command: str = "next") -> TurnCompleted:
    await harness.session.deliver([HarnessInput.of("next", command)])
    done = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "OK")
    assert done.usage == Usage(40, 3, 0, 30)
    assert not await harness.wait_for_work(lambda items: not items)
    assert not any(isinstance(e, SessionFailed) for e in harness.events)
    return done


async def test_prompt_rpc_error_leaves_the_peer_available_for_the_next_prompt(
    tmp_path: Path,
) -> None:
    wall = ManualTimers()
    clock = Clock(ClockConfig("UTC", "UTC"), timers=SYSTEM_TIMERS, now=wall.now)
    registry = FileSessionRegistry(tmp_path / "registry")
    harness = await start(
        tmp_path, clock=clock, registry=registry, extra_args=("--test-fault-held-prompt",)
    )
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        await harness.wait_for_type(TurnCompleted)
        old_pid = harness.session.cli_pid
        assert old_pid is not None
        await harness.session.deliver([HarnessInput.of("first", "hold")])
        tool = await harness.wait_for_type(ToolUse, lambda e: e.tool_use_id == "tool-1")
        assert harness.session.cli_pid == old_pid
        harness.release("release-fault")
        fault = await harness.wait_for_type(TurnFaulted)
        assert fault.turn_id == tool.turn_id and "provider fault" in fault.error
        await _next_prompt(harness)
        assert harness.session.cli_pid == old_pid
    finally:
        await harness.stop()


async def _pending_schedule(harness: Harness) -> tuple[BackgroundItem, ...]:
    return await harness.wait_for_work(
        lambda items: any(item.kind is BackgroundKind.SCHEDULE for item in items)
    )


async def test_held_schedule_detaches_to_schedule_and_projects_natural_wakeup(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, extra_args=("--test-hold-schedule-prompt",))
    try:
        await harness.session.deliver([HarnessInput.of("k1", "held-arm-structured-only")])
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "armed")
        assert harness.session.active_turn_id is None
        assert done.usage == Usage(200, 15, 0, 80)
        assert not done.usage_uncertain
        pid = harness.session.cli_pid
        assert pid is not None
        [item] = await _pending_schedule(harness)
        assert item.kind is BackgroundKind.SCHEDULE
        assert item.item_id == "conv-acp/task-2"
        assert not any(frame.get("method") == "session/cancel" for frame in harness.frames())

        harness.release("fire-held-timer")
        await harness.wait_for(
            lambda _event: harness.session.transcript().rows[-1].get("content") == "woken"
        )
        assert not await harness.wait_for_work(lambda items: not items)
        assert harness.session.active_turn_id is None
        assert harness.session.cli_pid == pid
    finally:
        await harness.stop()


async def test_followup_prompt_while_held_schedule_armed_preserves_timer_and_detaches(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, extra_args=("--test-hold-schedule-prompt",))
    try:
        await harness.session.deliver([HarnessInput.of("k1", "held-arm")])
        await harness.wait_for_type(TurnCompleted, lambda e: e.text == "armed")
        pid = harness.session.cli_pid
        assert pid is not None
        assert [i.item_id for i in await _pending_schedule(harness)] == ["conv-acp/task-2"]

        await harness.session.deliver([HarnessInput.of("k2", "held-followup")])
        turn2 = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "hello-while-armed")
        assert harness.session.active_turn_id is None
        assert turn2.usage == Usage(120, 7, 0, 90)
        assert not turn2.usage_uncertain
        assert harness.session.cli_pid == pid
        assert [i.kind for i in await _pending_schedule(harness)] == [BackgroundKind.SCHEDULE]
        assert not any(frame.get("method") == "session/cancel" for frame in harness.frames())

        harness.release("fire-held-timer")
        await harness.wait_for(
            lambda _event: harness.session.transcript().rows[-1].get("content") == "woken"
        )
        assert not await harness.wait_for_work(lambda items: not items)
        assert harness.session.active_turn_id is None
    finally:
        await harness.stop()


async def test_manage_task_kill_clears_detached_held_schedule_immediately(tmp_path: Path) -> None:
    harness = await start(tmp_path, extra_args=("--test-hold-schedule-prompt",))
    try:
        await harness.session.deliver([HarnessInput.of("k1", "held-arm-long")])
        await harness.wait_for_type(TurnCompleted, lambda e: e.text == "armed")
        assert [i.item_id for i in await _pending_schedule(harness)] == ["conv-acp/task-2"]

        await harness.session.deliver([HarnessInput.of("k2", "held-kill")])
        killed = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "killed")
        assert killed.usage == Usage(192, 12, 0, 165)
        assert not await harness.wait_for_work(lambda items: not items)
        assert harness.session.active_turn_id is None
        assert not any(isinstance(e, SessionFailed) for e in harness.events)
    finally:
        await harness.stop()


async def test_foreground_tool_beside_held_schedule_never_detaches_early(tmp_path: Path) -> None:
    harness = await start(tmp_path, extra_args=("--test-hold-schedule-prompt",))
    try:
        await harness.session.deliver([HarnessInput.of("k1", "held-arm-slow-tool")])
        await harness.wait_for_marker("held-slow-running")
        await harness.wait_for_type(ToolUse, lambda e: e.tool_use_id == "fg-cmd")
        await asyncio.sleep(1.2)
        assert harness.session.active_turn_id is not None
        assert not any(isinstance(e, TurnCompleted) for e in harness.events)

        harness.release("finish-slow-cmd")
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "armed")
        assert done.text == "armed"
        assert harness.session.active_turn_id is None
        assert [i.kind for i in await _pending_schedule(harness)] == [BackgroundKind.SCHEDULE]
    finally:
        await harness.stop()


async def test_cancel_during_followup_clears_held_schedule_without_stale_work(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, extra_args=("--test-hold-schedule-prompt",))
    try:
        await harness.session.deliver([HarnessInput.of("k1", "held-arm-long")])
        await harness.wait_for_type(TurnCompleted, lambda e: e.text == "armed")
        assert [i.item_id for i in await _pending_schedule(harness)] == ["conv-acp/task-2"]

        await harness.session.deliver([HarnessInput.of("k2", "held-slow")])
        await harness.wait_for_marker("held-followup-running")
        fg = await harness.wait_for_type(ToolUse, lambda e: e.tool_use_id == "fg-cmd-2")
        await asyncio.sleep(1.0)
        assert harness.session.active_turn_id == fg.turn_id

        report = await harness.session.interrupt(turn_id=fg.turn_id)
        assert report.settled
        await harness.wait_for_type(TurnCompleted, lambda e: e.interrupted)
        assert not await harness.wait_for_work(lambda items: not items)
        assert harness.session.active_turn_id is None
    finally:
        await harness.stop()


async def test_held_schedule_detaches_when_transcript_skips_internal_step_index(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, extra_args=("--test-hold-schedule-prompt",))
    try:
        await harness.session.deliver([HarnessInput.of("k1", "held-arm-gap")])
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "armed")
        rows = harness.session.transcript().rows
        # Transcript omitted internal step 3, so len(rows) == 4 while max step_index == 4 (5 steps).
        assert len(rows) == 4
        assert rows[-1].get("step_index") == 4
        assert harness.session.active_turn_id is None
        assert done.usage == Usage(200, 15, 0, 80)
        assert not done.usage_uncertain
        [item] = await _pending_schedule(harness)
        assert item.kind is BackgroundKind.SCHEDULE
        assert item.item_id == "conv-acp/task-2"

        harness.release("fire-held-timer")
        await harness.wait_for(
            lambda _event: harness.session.transcript().rows[-1].get("content") == "woken"
        )
        assert not await harness.wait_for_work(lambda items: not items)
    finally:
        await harness.stop()
