from __future__ import annotations

from pathlib import Path

import pytest

from base.api_contracts.harness.arp.events import (
    InputInContext,
    SessionFailed,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnCompleted,
    Usage,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.antigravity.tests.support import (
    start,
    trajectory_http_stub,
)
from base.lm.harness.delivery import HarnessInput, ImageBlock


async def test_truncated_trajectory_response_leaves_acp_usable(tmp_path: Path) -> None:
    async with trajectory_http_stub(truncated=True) as rpc:
        harness = await start(tmp_path, rpc_address=rpc.address)
        try:
            session = harness.session
            transport = session._transport
            assert transport is not None
            with pytest.raises(RuntimeError):
                await transport.trajectory()
            assert rpc.requests >= 1
            work = session.background_work()
            assert work.unverified and work and not work.items
            assert transport.alive and not transport.stdout_ended
            await session.deliver([HarnessInput.of("prompt", "reactive")])
            reply = await harness.wait_for_type(TextDelta)
            assert "Parked until the tool completes" in reply.text
            assert session._transport is transport
            assert not any(isinstance(event, SessionFailed) for event in harness.events)
        finally:
            await harness.stop()


async def test_superseded_result_leaves_same_turn_and_tool_running(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.deliver([HarnessInput.of("original", "hold")])
        tool = await harness.wait_for_type(ToolUse)
        await harness.session.deliver(
            [HarnessInput.of("steer", "steer", [ImageBlock("image/png", "YQ==")])]
        )
        original_ack = await harness.wait_for_type(InputInContext, lambda e: e.key == "original")
        [first, second] = await harness.wait_for_prompts(2)
        assert first["id"] != second["id"]
        second_params = second["params"]
        assert is_object_dict(second_params)
        second_prompt = second_params["prompt"]
        assert is_object_list(second_prompt)
        second_block = second_prompt[1]
        assert is_object_dict(second_block)
        assert second_block["type"] == "image"
        assert harness.session.active_turn_id == tool.turn_id == original_ack.turn_id
        assert not any(isinstance(e, TurnCompleted) for e in harness.events)
        harness.release()
        ack = await harness.wait_for_type(InputInContext, lambda e: e.key == "steer")
        done = await harness.wait_for_type(TurnCompleted)
        assert done.turn_id == tool.turn_id == ack.turn_id
        assert done.text == "ORIGINAL_DONE\nSTEER_DONE"
        assert done.usage_uncertain and done.usage == Usage()
        expected = ToolResult(tool.turn_id, tool.tool_use_id, False, "WORK_DONE", block=tool.block)
        assert expected in harness.events
        assert harness.session.active_turn_id is None
    finally:
        await harness.stop()
