from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.events import (
    AssistantText,
    InputInContext,
    SessionFailed,
    ToolResult,
    ToolUse,
    TurnCompleted,
    Usage,
)
from base.clock.tests.fakes import clock_over
from base.clock.tests.manual_timers import ManualTimers
from meiva_meta_harness.harness.antigravity.config import AntigravityConfig
from meiva_meta_harness.harness.antigravity.tests.support import (
    Harness,
    start,
    trajectory_http_stub,
)
from meiva_meta_harness.harness.delivery import HarnessInput, ImageBlock


class _ProbeTimers(ManualTimers):
    async def asleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


async def _start_wait(
    tmp_path: Path, *, watermark: int = 0, extra_args: tuple[str, ...] = ()
) -> tuple[Harness, list[str], ManualTimers]:
    timers = _ProbeTimers()
    harness = await start(tmp_path, clock=clock_over(timers), extra_args=extra_args)
    try:
        await harness.session.deliver(
            [replace(HarnessInput.of("wait", "reactive"), accepted_input_watermark=watermark)]
        )
        reply = await harness.wait_for_type(AssistantText)
        return harness, [reply.turn_id], timers
    except BaseException:
        await harness.stop()
        raise


async def test_conditional_timer_uses_a_real_parent_notice_as_its_wakeup(tmp_path: Path) -> None:
    harness, turns, clock = await _start_wait(tmp_path)
    session = harness.session
    try:
        turn = session._prompt_turn
        assert turn is not None
        rows = session.transcript().rows
        session._observe_parent_activity(turn, rows)
        session._track_schedule(
            ToolUse(
                turns[0], "timer", "schedule", {"DurationSeconds": 120, "TimerCondition": "any"}
            )
        )
        session._track_schedule(
            ToolResult(
                turns[0],
                "timer",
                is_error=False,
                content="Tool is running as a background task with task id: conv-acp/task-10",
            )
        )
        floor = clock.monotonic() + 120
        assert session.silence_floor_monotonic(turns) == floor

        notice = {
            "status": "DONE",
            "content": (
                "[Message] timestamp=2026-11-29T17:00:00Z sender=conv-acp/task-10 "
                "priority=MESSAGE_PRIORITY_HIGH content=timer prompt"
            ),
        }
        rows.append({**notice, "type": "USER_INPUT"})
        session._observe_parent_activity(turn, rows)
        assert session.silence_floor_monotonic(turns) == floor

        rows.append({**notice, "type": "SYSTEM_MESSAGE"})
        session._observe_parent_activity(turn, rows)
        assert session.silence_floor_monotonic(turns) is None
    finally:
        await harness.stop()


def test_descendant_timeout_bound_requires_a_positive_number(tmp_path: Path) -> None:
    for bad in (True, False, 0, -1, float("inf"), float("nan")):
        with pytest.raises(ValueError, match="descendant_rpc_timeout_seconds"):
            _ = AntigravityConfig(cwd=tmp_path, descendant_rpc_timeout_seconds=bad)  # pyright: ignore[reportArgumentType]


async def test_truncated_trajectory_response_leaves_acp_usable(tmp_path: Path) -> None:
    async with trajectory_http_stub(truncated=True) as rpc:
        harness = await start(tmp_path, rpc_address=rpc.address)
        try:
            session = harness.session
            transport = session._transport
            assert transport is not None
            with pytest.raises(RuntimeError):
                await transport.trajectory()
            assert rpc.requests == 1
            assert transport.alive and not transport.stdout_ended
            await session.deliver([HarnessInput.of("prompt", "reactive")])
            reply = await harness.wait_for_type(AssistantText)
            assert "Parked until the tool completes" in reply.text
            assert session._transport is transport
            assert not any(isinstance(event, SessionFailed) for event in harness.events)
        finally:
            await harness.stop()


async def test_superseded_result_leaves_same_turn_and_tool_running(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.deliver([HarnessInput.of("original", "hold")])
        tool = await harness.wait_for(lambda e: isinstance(e, ToolUse))
        await harness.session.deliver(
            [HarnessInput.of("steer", "steer", [ImageBlock("image/png", "YQ==")])]
        )
        original_ack = await harness.wait_for(
            lambda e: isinstance(e, InputInContext) and e.key == "original"
        )
        async with asyncio.timeout(5):
            while len(harness.prompts()) < 2:
                await asyncio.sleep(0.005)
        [first, second] = harness.prompts()
        assert first["id"] != second["id"]
        assert second["params"]["prompt"][1]["type"] == "image"
        assert harness.session.active_turn_id == tool.turn_id == original_ack.turn_id
        assert not any(isinstance(e, TurnCompleted) for e in harness.events)
        harness.release()
        ack = await harness.wait_for(lambda e: isinstance(e, InputInContext) and e.key == "steer")
        done = await harness.wait_for(lambda e: isinstance(e, TurnCompleted))
        assert done.turn_id == tool.turn_id == ack.turn_id
        assert done.text == "ORIGINAL_DONE\nSTEER_DONE"
        assert done.usage == Usage(80, 6, 0, 60)
        assert isinstance(tool, ToolUse)
        expected = ToolResult(tool.turn_id, tool.tool_use_id, False, "WORK_DONE", block=tool.block)
        assert expected in harness.events
        assert harness.session.active_turn_id is None
    finally:
        await harness.stop()
