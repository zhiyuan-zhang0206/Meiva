from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import claude_agent_sdk
import pytest

from base.api_contracts.harness.arp.events import (
    ContextCompacted,
    ContextUsage,
    InputLost,
    RateLimitObserved,
    SessionFailed,
    TurnCompleted,
    TurnStarted,
    UnsolicitedOutput,
)
from base.api_contracts.harness.arp.jsonl import dump_event, parse_event
from base.api_contracts.host.status import subscription_account_key
from base.clock.tests.fakes import system_clock
from base.lm.harness.base_session import SessionBinding
from base.lm.harness.claude.config import BridgeConfig
from base.lm.harness.claude.context import context_usage_from, context_window_from
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.claude.tests.fake_sdk import (
    AssistantMessage,
    Block,
    Emit,
    EndStream,
    FakeSDK,
    Finish,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    SystemMessage,
    TaskNotificationMessage,
    TextBlock,
    UserMessage,
)
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.session.failure import (
    CompactWhileRunningError,
    HarnessCompactError,
)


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


async def _wait_for_query(client: Any, text: str) -> None:
    async with asyncio.timeout(2):
        while text not in client.queries:
            await asyncio.sleep(0.002)


async def _started_session(
    tmp_path: Path, sdk: FakeSDK, *, compact_boundary_seconds: float = 0.05
) -> tuple[ClaudeSession, list[Any], asyncio.Task[None]]:
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path, compact_boundary_seconds=compact_boundary_seconds),
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(),
        sdk=sdk,
        clock=system_clock(),
    )
    events, drain = await _events(session)
    await session.start()
    return session, events, drain


async def _close(session: ClaudeSession, drain: asyncio.Task[None]) -> None:
    await session.close()
    drain.cancel()
    await asyncio.gather(drain, return_exceptions=True)


async def test_rate_limit_window_carries_opaque_initialized_account(tmp_path: Path) -> None:
    email = "Person@Example.com"
    sdk = FakeSDK(server_info={"account": {"email": email}})
    session, events, drain = await _started_session(tmp_path, sdk)
    try:
        sdk.clients[-1].push(
            RateLimitEvent(RateLimitInfo("allowed", rate_limit_type="five_hour", utilization=0.5))
        )
        window = await _wait_for(events, RateLimitObserved)
        assert window.account_key == subscription_account_key(email, kind="email")
        assert email.encode() not in dump_event(window)
    finally:
        await _close(session, drain)


async def test_compact_sends_the_slash_command_and_waits_for_confirmation(
    tmp_path: Path,
) -> None:
    sdk = FakeSDK()
    session, events, drain = await _started_session(tmp_path, sdk)
    try:
        await session.compact()
        client = sdk.clients[-1]
        await _wait_for(events, ContextCompacted)
        assert client.sent == [
            {
                "type": "user",
                "message": {"role": "user", "content": "/compact"},
                "parent_tool_use_id": None,
            }
        ]
        assert not [event for event in events if isinstance(event, TurnStarted | TurnCompleted)]
        assert session.totals.turns == 0
        assert session.totals.input_tokens == 0
    finally:
        await _close(session, drain)


async def test_compact_cli_error_raises_harness_compact_error(tmp_path: Path) -> None:
    sdk = FakeSDK(
        compact_scripts=[
            [
                Finish(
                    ResultMessage(
                        subtype="error_during_execution",
                        is_error=True,
                        errors=["compaction refused"],
                        result="compaction refused",
                    )
                )
            ]
        ]
    )
    session, events, drain = await _started_session(tmp_path, sdk)
    try:
        with pytest.raises(HarnessCompactError, match="compaction refused"):
            await session.compact()
        assert not [event for event in events if isinstance(event, ContextCompacted)]
        assert session.totals.turns == 0
    finally:
        await _close(session, drain)


async def test_compact_without_a_compact_boundary_raises(tmp_path: Path) -> None:
    sdk = FakeSDK(compact_scripts=[[Finish(ResultMessage(subtype="success"))]])
    session, _events_list, drain = await _started_session(tmp_path, sdk)
    try:
        with pytest.raises(HarnessCompactError, match="compact_boundary"):
            await session.compact()
    finally:
        await _close(session, drain)


async def test_compact_refuses_while_a_turn_is_running(tmp_path: Path) -> None:
    sdk = FakeSDK(scripts=[[Block()]])
    session, events, drain = await _started_session(tmp_path, sdk)
    try:
        await session.deliver([HarnessInput.of(key="k1", text="hello")])
        await _wait_for(events, TurnStarted)
        with pytest.raises(CompactWhileRunningError):
            await session.compact()
        assert sdk.clients[-1].queries == ["hello"]
    finally:
        await _close(session, drain)


async def test_compact_refuses_after_deliver_before_the_echo(tmp_path: Path) -> None:
    sdk = FakeSDK(scripts=[[Block()]])
    session, _events_list, drain = await _started_session(tmp_path, sdk)
    try:
        await session.deliver([HarnessInput.of(key="k1", text="hello")])
        assert session._open is None
        with pytest.raises(CompactWhileRunningError):
            await session.compact()
    finally:
        await _close(session, drain)


async def test_compact_refuses_while_a_background_answer_is_pending(tmp_path: Path) -> None:
    sdk = FakeSDK()
    session, events, drain = await _started_session(tmp_path, sdk)
    try:
        sdk.clients[-1].push(
            TaskNotificationMessage(
                subtype="task_notification",
                data={},
                task_id="task-1",
                status="completed",
                summary="Background command completed",
            )
        )
        await _wait_for(events, UnsolicitedOutput)
        assert session.background_work().items
        with pytest.raises(CompactWhileRunningError):
            await session.compact()
    finally:
        await _close(session, drain)


async def test_compact_waits_for_a_boundary_that_follows_the_result(tmp_path: Path) -> None:
    sdk = FakeSDK()
    sdk.passive = True
    session, events, drain = await _started_session(tmp_path, sdk)
    try:
        task = asyncio.create_task(session.compact())
        client = sdk.clients[-1]
        await _wait_for_query(client, "/compact")
        client.push(ResultMessage(subtype="success"))
        await asyncio.sleep(0.01)
        assert not task.done()
        client.push(SystemMessage(subtype="compact_boundary", data={}))
        await asyncio.wait_for(task, 2)
        await _wait_for(events, ContextCompacted)
    finally:
        await _close(session, drain)


async def test_compact_ignores_a_resumed_background_result(tmp_path: Path) -> None:
    sdk = FakeSDK()
    sdk.passive = True
    session, events, drain = await _started_session(tmp_path, sdk)
    try:
        task = asyncio.create_task(session.compact())
        client = sdk.clients[-1]
        await _wait_for_query(client, "/compact")
        client.push(
            ResultMessage(
                subtype="success",
                num_turns=0,
                result="",
                origin={"kind": "task-notification"},
                usage={},
            )
        )
        completed = await _wait_for(events, TurnCompleted)
        assert not task.done()
        assert completed.text == ""
        client.push(ResultMessage(subtype="success"))
        client.push(SystemMessage(subtype="compact_boundary", data={}))
        await asyncio.wait_for(task, 2)
        await _wait_for(events, ContextCompacted)
    finally:
        await _close(session, drain)


async def test_compact_fails_and_clears_when_an_input_turn_opens(tmp_path: Path) -> None:
    sdk = FakeSDK()
    sdk.passive = True
    session, events, drain = await _started_session(tmp_path, sdk)
    try:
        task = asyncio.create_task(session.compact())
        client = sdk.clients[-1]
        await _wait_for_query(client, "/compact")
        await session.deliver([HarnessInput.of(key="k2", text="later")])
        wire_uuid = client.sent[-1]["uuid"]
        client.push(UserMessage(content="later", uuid=wire_uuid))
        with pytest.raises(HarnessCompactError, match="input turn opened"):
            await asyncio.wait_for(task, 2)
        await _wait_for(events, TurnStarted)
        client.push(ResultMessage(subtype="success", result="done"))
        completed = await _wait_for(events, TurnCompleted)
        assert completed.text == "done"
        assert parse_event(dump_event(completed)) == completed
    finally:
        await _close(session, drain)


async def test_close_during_compact_fails_the_pending_compaction(tmp_path: Path) -> None:
    sdk = FakeSDK()
    sdk.passive = True
    session, _events_list, drain = await _started_session(tmp_path, sdk)
    task = asyncio.create_task(session.compact())
    await _wait_for_query(sdk.clients[-1], "/compact")
    await session.close()
    drain.cancel()
    await asyncio.gather(drain, return_exceptions=True)
    with pytest.raises(HarnessCompactError, match="closed during compaction"):
        await asyncio.wait_for(task, 2)


async def test_compact_stream_end_before_result_raises(tmp_path: Path) -> None:
    sdk = FakeSDK(
        compact_scripts=[[Emit(SystemMessage(subtype="compact_boundary", data={})), EndStream()]]
    )
    session, events, drain = await _started_session(tmp_path, sdk)
    try:
        with pytest.raises(HarnessCompactError, match="ended during compaction"):
            await session.compact()
        await _wait_for(events, ContextCompacted)
    finally:
        await _close(session, drain)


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
    assert context_window_from(message) is None
    assert context_window_from(message, model="model-a") == 1000
    assert context_window_from(message, model="model-b") == 2000
    assert context_window_from(message, model="model-c") is None
    assert (
        context_window_from(
            ResultMessage(model_usage={"model-a": {"contextWindow": 0}}), model="model-a"
        )
        is None
    )


async def test_start_connect_result_error_raises_runtime_error_and_cleans_up(
    tmp_path: Path,
) -> None:
    sdk_err = claude_agent_sdk.ResultError(
        "No conversation found with session ID: missing-123", exit_code=1
    )
    sdk = FakeSDK(connect_error=sdk_err)
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path),
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(),
        sdk=sdk,
        clock=system_clock(),
    )
    with pytest.raises(
        RuntimeError, match="No conversation found with session ID: missing-123"
    ) as excinfo:
        await session.start(resume="missing-123")
    assert excinfo.value.__cause__ is sdk_err
    assert session._client is None
    assert session.cli_pid is None
    client = sdk.clients[-1]
    assert client.disconnected is True
    assert client.disconnect_calls == 1
    await session.close()
    assert client.disconnect_calls == 1


async def test_start_server_info_sdk_error_raises_runtime_error_and_cleans_up(
    tmp_path: Path,
) -> None:
    sdk_err = claude_agent_sdk.CLIConnectionError("server info failed")
    sdk = FakeSDK(server_info_error=sdk_err)
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path),
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(),
        sdk=sdk,
        clock=system_clock(),
    )
    with pytest.raises(RuntimeError, match="server info failed") as excinfo:
        await session.start()
    assert excinfo.value.__cause__ is sdk_err
    assert session._client is None
    assert session.cli_pid is None
    assert sdk.clients[-1].disconnected is True
    await session.close()


async def test_start_connect_sdk_error_not_masked_by_disconnect_error(tmp_path: Path) -> None:
    connect_err = claude_agent_sdk.ResultError("session missing", exit_code=1)
    cleanup_err = claude_agent_sdk.CLIConnectionError("cleanup failed")
    sdk = FakeSDK(connect_error=connect_err, disconnect_error=cleanup_err)
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path),
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(),
        sdk=sdk,
        clock=system_clock(),
    )
    with pytest.raises(RuntimeError, match="session missing") as excinfo:
        await session.start()
    assert excinfo.value.__cause__ is connect_err
    assert session._client is None
    assert sdk.clients[-1].disconnect_calls == 1


async def test_deliver_sdk_error_raises_runtime_error_and_marks_input_lost(
    tmp_path: Path,
) -> None:
    sdk = FakeSDK()
    session, events, drain = await _started_session(tmp_path, sdk)
    try:
        sdk_err = claude_agent_sdk.ClaudeSDKError("query transport broken")
        sdk.clients[-1].query_error = sdk_err
        with pytest.raises(RuntimeError, match="query transport broken") as excinfo:
            await session.deliver([HarnessInput.of(key="k1", text="hello")])
        assert excinfo.value.__cause__ is sdk_err
        lost = await _wait_for(events, InputLost)
        assert lost.key == "k1"
    finally:
        await _close(session, drain)


async def test_interrupt_sdk_error_raises_runtime_error(tmp_path: Path) -> None:
    sdk = FakeSDK(scripts=[[Block()]])
    session, events, drain = await _started_session(tmp_path, sdk)
    try:
        await session.deliver([HarnessInput.of(key="k1", text="hello")])
        await _wait_for(events, TurnStarted)
        sdk_err = claude_agent_sdk.ProcessError("interrupt failed", exit_code=1)
        sdk.clients[-1].interrupt_error = sdk_err
        with pytest.raises(RuntimeError, match="interrupt failed") as excinfo:
            await session.interrupt()
        assert excinfo.value.__cause__ is sdk_err
    finally:
        await _close(session, drain)


async def test_read_loop_sdk_error_emits_session_failed(tmp_path: Path) -> None:
    sdk = FakeSDK()
    session, events, drain = await _started_session(tmp_path, sdk)
    try:
        sdk_err = claude_agent_sdk.ResultError("stream crashed", exit_code=1)
        sdk.clients[-1].fail_stream(sdk_err)
        failed = await _wait_for(events, SessionFailed)
        assert "stream crashed" in failed.error
        assert session._reader is not None
        await asyncio.wait_for(session._reader, 2)
        assert session._reader.exception() is None
    finally:
        await _close(session, drain)


async def test_close_disconnect_sdk_error_raises_runtime_error_and_finishes_close(
    tmp_path: Path,
) -> None:
    sdk = FakeSDK()
    session, _events_list, drain = await _started_session(tmp_path, sdk)
    sdk_err = claude_agent_sdk.CLIConnectionError("disconnect failed")
    sdk.clients[-1].disconnect_error = sdk_err
    try:
        with pytest.raises(RuntimeError, match="disconnect failed") as excinfo:
            await session.close()
        assert excinfo.value.__cause__ is sdk_err
        assert session._closed is True
    finally:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)


async def test_compact_query_sdk_error_raises_harness_compact_error(tmp_path: Path) -> None:
    sdk = FakeSDK()
    session, _events_list, drain = await _started_session(tmp_path, sdk)
    try:
        sdk_err = claude_agent_sdk.ProcessError("compact failed", exit_code=1)
        sdk.clients[-1].query_error = sdk_err
        with pytest.raises(HarnessCompactError, match="compact failed") as excinfo:
            await session.compact()
        assert excinfo.value.__cause__ is sdk_err
    finally:
        await _close(session, drain)
