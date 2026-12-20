from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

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
from base.lm.harness.claude.frames import ControlRequestError, TransportClosedError
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.claude.tests.fake_transport import (
    Block,
    Emit,
    EndStream,
    FakeTransportFactory,
    Finish,
    assistant_frame,
    rate_limit_frame,
    result_frame,
    system_frame,
    user_echo_frame,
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


async def _wait_for_query(transport: Any, text: str) -> None:
    async with asyncio.timeout(2):
        while text not in transport.queries:
            await asyncio.sleep(0.002)


async def _started_session(
    tmp_path: Path, factory: FakeTransportFactory, *, compact_boundary_seconds: float = 0.05
) -> tuple[ClaudeSession, list[Any], asyncio.Task[None]]:
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path, compact_boundary_seconds=compact_boundary_seconds),
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(),
        transport_factory=factory,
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
    factory = FakeTransportFactory(server_info={"account": {"email": email}})
    session, events, drain = await _started_session(tmp_path, factory)
    try:
        factory.transports[-1].push(
            rate_limit_frame(status="allowed", rate_limit_type="five_hour", utilization=0.5)
        )
        window = await _wait_for(events, RateLimitObserved)
        assert window.account_key == subscription_account_key(email, kind="email")
        assert email.encode() not in dump_event(window)
    finally:
        await _close(session, drain)


async def test_compact_sends_the_slash_command_and_waits_for_confirmation(
    tmp_path: Path,
) -> None:
    factory = FakeTransportFactory()
    session, events, drain = await _started_session(tmp_path, factory)
    try:
        await session.compact()
        transport = factory.transports[-1]
        await _wait_for(events, ContextCompacted)
        assert transport.sent == [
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
    factory = FakeTransportFactory(
        compact_scripts=[
            [
                Finish(
                    result_frame(
                        subtype="error_during_execution",
                        is_error=True,
                        errors=["compaction refused"],
                        result="compaction refused",
                    )
                )
            ]
        ]
    )
    session, events, drain = await _started_session(tmp_path, factory)
    try:
        with pytest.raises(HarnessCompactError, match="compaction refused"):
            await session.compact()
        assert not [event for event in events if isinstance(event, ContextCompacted)]
        assert session.totals.turns == 0
    finally:
        await _close(session, drain)


async def test_compact_without_a_compact_boundary_raises(tmp_path: Path) -> None:
    factory = FakeTransportFactory(compact_scripts=[[Finish(result_frame(subtype="success"))]])
    session, _events_list, drain = await _started_session(tmp_path, factory)
    try:
        with pytest.raises(HarnessCompactError, match="compact_boundary"):
            await session.compact()
    finally:
        await _close(session, drain)


async def test_compact_refuses_while_a_turn_is_running(tmp_path: Path) -> None:
    factory = FakeTransportFactory(scripts=[[Block()]])
    session, events, drain = await _started_session(tmp_path, factory)
    try:
        await session.deliver([HarnessInput.of(key="k1", text="hello")])
        await _wait_for(events, TurnStarted)
        with pytest.raises(CompactWhileRunningError):
            await session.compact()
        assert factory.transports[-1].queries == ["hello"]
    finally:
        await _close(session, drain)


async def test_compact_refuses_after_deliver_before_the_echo(tmp_path: Path) -> None:
    factory = FakeTransportFactory(scripts=[[Block()]])
    session, _events_list, drain = await _started_session(tmp_path, factory)
    try:
        await session.deliver([HarnessInput.of(key="k1", text="hello")])
        assert session._open is None
        with pytest.raises(CompactWhileRunningError):
            await session.compact()
    finally:
        await _close(session, drain)


async def test_compact_refuses_while_a_background_answer_is_pending(tmp_path: Path) -> None:
    factory = FakeTransportFactory()
    session, events, drain = await _started_session(tmp_path, factory)
    try:
        factory.transports[-1].push(
            system_frame(
                "task_notification",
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
    factory = FakeTransportFactory(passive=True)
    session, events, drain = await _started_session(tmp_path, factory)
    try:
        task = asyncio.create_task(session.compact())
        transport = factory.transports[-1]
        await _wait_for_query(transport, "/compact")
        transport.push(result_frame(subtype="success"))
        await asyncio.sleep(0.01)
        assert not task.done()
        transport.push(system_frame("compact_boundary"))
        await asyncio.wait_for(task, 2)
        await _wait_for(events, ContextCompacted)
    finally:
        await _close(session, drain)


async def test_compact_ignores_a_resumed_background_result(tmp_path: Path) -> None:
    factory = FakeTransportFactory(passive=True)
    session, events, drain = await _started_session(tmp_path, factory)
    try:
        task = asyncio.create_task(session.compact())
        transport = factory.transports[-1]
        await _wait_for_query(transport, "/compact")
        transport.push(
            result_frame(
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
        transport.push(result_frame(subtype="success"))
        transport.push(system_frame("compact_boundary"))
        await asyncio.wait_for(task, 2)
        await _wait_for(events, ContextCompacted)
    finally:
        await _close(session, drain)


async def test_compact_fails_and_clears_when_an_input_turn_opens(tmp_path: Path) -> None:
    factory = FakeTransportFactory(passive=True)
    session, events, drain = await _started_session(tmp_path, factory)
    try:
        task = asyncio.create_task(session.compact())
        transport = factory.transports[-1]
        await _wait_for_query(transport, "/compact")
        await session.deliver([HarnessInput.of(key="k2", text="later")])
        wire_uuid = transport.sent[-1]["uuid"]
        assert isinstance(wire_uuid, str)
        transport.push(user_echo_frame("later", uuid=wire_uuid))
        with pytest.raises(HarnessCompactError, match="input turn opened"):
            await asyncio.wait_for(task, 2)
        await _wait_for(events, TurnStarted)
        transport.push(result_frame(subtype="success", result="done"))
        completed = await _wait_for(events, TurnCompleted)
        assert completed.text == "done"
        assert parse_event(dump_event(completed)) == completed
    finally:
        await _close(session, drain)


async def test_close_during_compact_fails_the_pending_compaction(tmp_path: Path) -> None:
    factory = FakeTransportFactory(passive=True)
    session, _events_list, drain = await _started_session(tmp_path, factory)
    task = asyncio.create_task(session.compact())
    await _wait_for_query(factory.transports[-1], "/compact")
    await session.close()
    drain.cancel()
    await asyncio.gather(drain, return_exceptions=True)
    with pytest.raises(HarnessCompactError, match="closed during compaction"):
        await asyncio.wait_for(task, 2)


async def test_compact_stream_end_before_result_raises(tmp_path: Path) -> None:
    factory = FakeTransportFactory(
        compact_scripts=[[Emit(system_frame("compact_boundary")), EndStream()]]
    )
    session, events, drain = await _started_session(tmp_path, factory)
    try:
        with pytest.raises(HarnessCompactError, match="ended during compaction"):
            await session.compact()
        await _wait_for(events, ContextCompacted)
    finally:
        await _close(session, drain)


async def test_context_usage_comes_from_message_usage_and_result_window(tmp_path: Path) -> None:
    factory = FakeTransportFactory(
        scripts=[
            [
                Emit(
                    assistant_frame(
                        content=[{"type": "text", "text": "hi"}],
                        usage={
                            "input_tokens": 8,
                            "cache_read_input_tokens": 17391,
                            "cache_creation_input_tokens": 6621,
                            "output_tokens": 12,
                        },
                    )
                ),
                Finish(
                    result_frame(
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
        transport_factory=factory,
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
    assert context_usage_from(assistant_frame(content=[]), turn_id="turn-1") is None
    usage = context_usage_from(
        assistant_frame(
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
    message = result_frame(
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
            result_frame(model_usage={"model-a": {"contextWindow": 0}}), model="model-a"
        )
        is None
    )


async def test_start_transport_error_raises_runtime_error_and_cleans_up(tmp_path: Path) -> None:
    err = TransportClosedError("No conversation found with session ID: missing-123")
    factory = FakeTransportFactory(start_error=err)
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path),
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(),
        transport_factory=factory,
        clock=system_clock(),
    )
    with pytest.raises(
        RuntimeError, match="No conversation found with session ID: missing-123"
    ) as excinfo:
        await session.start(resume="missing-123")
    assert excinfo.value is err
    assert session._transport is None
    assert session.cli_pid is None
    transport = factory.transports[-1]
    assert transport.closed is True
    assert transport.close_calls == 1
    await session.close()
    assert transport.close_calls == 1


async def test_start_initialize_error_raises_runtime_error_and_cleans_up(tmp_path: Path) -> None:
    err = ControlRequestError("req_1", "initialize failed")
    factory = FakeTransportFactory(init_error=err)
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path),
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(),
        transport_factory=factory,
        clock=system_clock(),
    )
    with pytest.raises(RuntimeError, match="initialize failed") as excinfo:
        await session.start()
    assert excinfo.value is err
    assert session._transport is None
    assert session.cli_pid is None
    assert factory.transports[-1].closed is True
    await session.close()


async def test_start_error_not_masked_by_close_error(tmp_path: Path) -> None:
    init_err = TransportClosedError("session missing")
    cleanup_err = OSError("cleanup failed")
    factory = FakeTransportFactory(init_error=init_err, close_error=cleanup_err)
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path),
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(),
        transport_factory=factory,
        clock=system_clock(),
    )
    with pytest.raises(RuntimeError, match="session missing") as excinfo:
        await session.start()
    assert excinfo.value is init_err
    assert session._transport is None
    assert factory.transports[-1].close_calls == 1


async def test_deliver_transport_error_raises_and_marks_input_lost(tmp_path: Path) -> None:
    factory = FakeTransportFactory()
    session, events, drain = await _started_session(tmp_path, factory)
    try:
        err = TransportClosedError("write transport broken")
        factory.transports[-1].write_error = err
        with pytest.raises(RuntimeError, match="write transport broken") as excinfo:
            await session.deliver([HarnessInput.of(key="k1", text="hello")])
        assert excinfo.value is err
        lost = await _wait_for(events, InputLost)
        assert lost.key == "k1"
    finally:
        await _close(session, drain)


async def test_interrupt_transport_error_raises_runtime_error(tmp_path: Path) -> None:
    factory = FakeTransportFactory(scripts=[[Block()]])
    session, events, drain = await _started_session(tmp_path, factory)
    try:
        await session.deliver([HarnessInput.of(key="k1", text="hello")])
        await _wait_for(events, TurnStarted)
        err = ControlRequestError("req_2", "interrupt failed")
        factory.transports[-1].interrupt_error = err
        with pytest.raises(RuntimeError, match="interrupt failed") as excinfo:
            await session.interrupt()
        assert excinfo.value is err
    finally:
        await _close(session, drain)


async def test_read_loop_transport_error_emits_session_failed(tmp_path: Path) -> None:
    factory = FakeTransportFactory()
    session, events, drain = await _started_session(tmp_path, factory)
    try:
        factory.transports[-1].fail_stream(RuntimeError("stream crashed"))
        failed = await _wait_for(events, SessionFailed)
        assert "stream crashed" in failed.error
        assert session._reader is not None
        await asyncio.wait_for(session._reader, 2)
        assert session._reader.exception() is None
    finally:
        await _close(session, drain)


async def test_close_transport_error_propagates_and_finishes_close(tmp_path: Path) -> None:
    err = RuntimeError("disconnect failed")
    factory = FakeTransportFactory(close_error=err)
    session, _events_list, drain = await _started_session(tmp_path, factory)
    try:
        with pytest.raises(RuntimeError, match="disconnect failed") as excinfo:
            await session.close()
        assert excinfo.value is err
        assert session._closed is True
    finally:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)


async def test_compact_write_error_raises_harness_compact_error(tmp_path: Path) -> None:
    factory = FakeTransportFactory()
    session, _events_list, drain = await _started_session(tmp_path, factory)
    try:
        err = TransportClosedError("compact failed")
        factory.transports[-1].write_error = err
        with pytest.raises(HarnessCompactError, match="compact failed") as excinfo:
            await session.compact()
        assert excinfo.value.__cause__ is err
    finally:
        await _close(session, drain)
