from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from base.clock.tests.fakes import system_clock
from base.lm.harness.base_session import SessionBinding
from base.lm.harness.claude.config import BridgeConfig
from base.lm.harness.claude.context import context_usage_from, context_window_from
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.claude.tests.fake_sdk import (
    AssistantMessage,
    Emit,
    FakeSDK,
    Finish,
    ResultMessage,
    TextBlock,
)
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.events import ContextUsage, TurnCompleted


async def _events(session: ClaudeSession) -> tuple[list[Any], asyncio.Task[None]]:
    collected: list[Any] = []

    async def collect() -> None:
        async for event in session.events():
            collected.append(event)

    task = asyncio.create_task(collect())
    await asyncio.sleep(0)
    return collected, task


async def _wait_for(events: list[Any], kind: type) -> Any:
    async with asyncio.timeout(2):
        while True:
            for event in events:
                if isinstance(event, kind):
                    return event
            await asyncio.sleep(0.002)


async def test_compact_sends_the_slash_command_as_a_user_message(tmp_path: Path) -> None:
    sdk = FakeSDK()
    sdk.passive = True
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path),
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(),
        sdk=sdk,
        clock=system_clock(),
    )
    await session.start()
    try:
        await session.compact()
        client = sdk.clients[-1]
        assert client.sent == [
            {
                "type": "user",
                "message": {"role": "user", "content": "/compact"},
                "parent_tool_use_id": None,
            }
        ]
    finally:
        await session.close()


async def test_context_usage_comes_from_message_usage_and_result_window(tmp_path: Path) -> None:
    sdk = FakeSDK(
        scripts=[
            [
                Emit(
                    AssistantMessage(
                        content=[TextBlock(text="hi")],
                        usage={
                            "input_tokens": 8,
                            "cache_read_input_tokens": 17391,
                            "cache_creation_input_tokens": 6621,
                            "output_tokens": 12,
                        },
                    )
                ),
                Finish(
                    ResultMessage(
                        model_usage={
                            "claude-sonnet-5-5": {
                                "contextWindow": 200000,
                                "inputTokens": 8,
                                "outputTokens": 12,
                                "cacheReadInputTokens": 17391,
                                "cacheCreationInputTokens": 6621,
                                "webSearchRequests": 0,
                                "costUSD": 0.0,
                                "maxOutputTokens": 32000,
                            }
                        }
                    )
                ),
            ]
        ]
    )
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path),
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(),
        sdk=sdk,
        clock=system_clock(),
    )
    events, drain = await _events(session)
    await session.start()
    try:
        await session.deliver([HarnessInput.of(key="k1", text="hello")])
        await _wait_for(events, TurnCompleted)
        usage = [event for event in events if isinstance(event, ContextUsage)]
        assert usage[0].used_tokens == 24020
        assert usage[0].window_tokens is None
        assert usage[-1].used_tokens == 24020
        assert usage[-1].window_tokens == 200000
        assert session.context_usage() == usage[-1]
    finally:
        await session.close()
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)


def test_context_usage_mapping_skips_messages_without_usage() -> None:
    assert context_usage_from(AssistantMessage(content=[]), turn_id="turn-1") is None
    usage = context_usage_from(
        AssistantMessage(
            content=[],
            usage={
                "input_tokens": 2,
                "cache_read_input_tokens": 3,
                "cache_creation_input_tokens": 4,
            },
        ),
        turn_id="turn-1",
        window_tokens=1000,
    )
    assert usage is not None
    assert (usage.used_tokens, usage.window_tokens, usage.turn_id) == (9, 1000, "turn-1")


def test_context_window_reads_the_result_model_usage() -> None:
    message = ResultMessage(
        model_usage={
            "model-a": {"contextWindow": 1000},
            "model-b": {"contextWindow": 2000},
        }
    )
    assert context_window_from(message) == 2000
    assert context_window_from(message, model="model-a") == 1000
    assert context_window_from(ResultMessage(model_usage={"model-a": {"contextWindow": 0}})) is None
