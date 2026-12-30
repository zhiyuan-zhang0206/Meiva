from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Event

import pytest

from base.api_contracts.harness.arp.events import (
    ContextCompacted,
    ContextUsage,
    InputInContext,
    InputLost,
    InputReceived,
    RateLimitObserved,
    SessionFailed,
    SessionStarted,
    TurnCompleted,
    TurnStarted,
)
from base.api_contracts.harness.arp.jsonl import dump_event, parse_event
from base.api_contracts.host.transport.status import subscription_account_key
from base.clock.tests.fakes import clock_over, system_clock
from base.clock.tests.manual_timers import ManualTimers
from base.lm.harness.base_session import SessionBinding, SessionClock
from base.lm.harness.claude.config import BridgeConfig
from base.lm.harness.claude.context import context_window_from
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.frames import TransportClosedError
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.claude.tests.fake_transport import (
    Block,
    Emit,
    EndStream,
    FakeClaudeTransport,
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


async def _events(session: ClaudeSession) -> tuple[list[object], asyncio.Task[None]]:
    collected: list[object] = []

    async def collect() -> None:
        async for event in session.events():
            collected.append(event)

    task = asyncio.create_task(collect())
    await asyncio.sleep(0)
    return collected, task


async def _wait_for[T](events: list[object], kind: type[T]) -> T:
    async with asyncio.timeout(2):
        while True:
            for event in events:
                if isinstance(event, kind):
                    return event
            await asyncio.sleep(0.002)


async def _wait_for_query(transport: FakeClaudeTransport, text: str) -> None:
    async with asyncio.timeout(2):
        while text not in transport.queries:
            await asyncio.sleep(0.002)


async def _started_session(
    tmp_path: Path,
    factory: FakeTransportFactory,
    *,
    compact_boundary_seconds: float = 0.05,
    clock: SessionClock | None = None,
) -> tuple[ClaudeSession, list[object], asyncio.Task[None]]:
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path, compact_boundary_seconds=compact_boundary_seconds),
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(),
        transport_factory=factory,
        clock=clock if clock is not None else system_clock(),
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
    sleeping = asyncio.Event()
    expire = asyncio.Event()

    class AnswerTimers(ManualTimers):
        async def asleep(self, seconds: float) -> None:
            self.sleeps.append(seconds)
            sleeping.set()
            _ = await expire.wait()

    timers = AnswerTimers()
    factory = FakeTransportFactory()
    session, _, drain = await _started_session(tmp_path, factory, clock=clock_over(timers))
    try:
        assert not session.background_work().items
        factory.transports[-1].push(
            system_frame(
                "task_notification",
                task_id="task-1",
                status="completed",
                summary="Background command completed",
            )
        )
        _ = await asyncio.wait_for(sleeping.wait(), 2)
        assert timers.sleeps == [120]
        timers.advance(119)
        work = session.background_work()
        assert work and work.unverified and work.items == ()
        with pytest.raises(CompactWhileRunningError):
            await session.compact()
        timers.advance(1)
        changed = asyncio.Event()
        session.on_change = changed.set
        expire.set()
        _ = await asyncio.wait_for(changed.wait(), 2)
        assert not session.background_work()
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


async def test_background_work_reports_recurring_cron_next_fire_and_timezone(
    tmp_path: Path,
) -> None:
    timers = ManualTimers(wall_start=datetime(2026, 12, 21, 19, 30, tzinfo=UTC))
    factory = FakeTransportFactory(passive=True)
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path, cron_timezone=UTC),
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(),
        transport_factory=factory,
        clock=clock_over(timers),
    )
    _events_list, drain = await _events(session)
    await session.start()
    try:
        transport = factory.transports[-1]
        transport.push(
            assistant_frame(
                content=[
                    {
                        "type": "tool_use",
                        "id": "call-cron",
                        "name": "CronCreate",
                        "input": {"cron": "7 * * * *", "prompt": "check"},
                    }
                ]
            )
        )
        transport.push(
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "call-cron",
                            "content": "Scheduled recurring job job1. Auto-expires after 30 days.",
                        }
                    ],
                },
                "tool_use_result": {"id": "job1", "recurring": True},
            }
        )
        transport.push(
            assistant_frame(
                content=[
                    {
                        "type": "tool_use",
                        "id": "call-once",
                        "name": "CronCreate",
                        "input": {
                            "cron": "30 20 21 12 *",
                            "prompt": "once",
                            "recurring": False,
                        },
                    }
                ]
            )
        )
        transport.push(
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "call-once",
                            "content": "Scheduled one-shot task job2.",
                        }
                    ],
                },
                "tool_use_result": {"id": "job2", "recurring": False},
            }
        )
        async with asyncio.timeout(2):
            while len(session.background_work().items) < 2:
                await asyncio.sleep(0.002)
        by_id = {item.item_id: item for item in session.background_work().items}
        recurring = by_id["job1"]
        assert recurring.cron_expr == "7 * * * *"
        assert recurring.timezone == "UTC"
        assert recurring.scheduled_at == datetime(2026, 12, 21, 20, 7, tzinfo=UTC).timestamp()
        assert recurring.started_at == datetime(2026, 12, 21, 19, 30, tzinfo=UTC).timestamp()
        one_shot = by_id["job2"]
        assert one_shot.cron_expr is None
        assert one_shot.timezone is None
        assert one_shot.scheduled_at == datetime(2026, 12, 21, 20, 30, tzinfo=UTC).timestamp()
    finally:
        await _close(session, drain)


@pytest.mark.parametrize("replayed", [False, True])
async def test_resumed_opening_pickup_uses_the_record_boundary_before_the_write(
    tmp_path: Path,
    replayed: bool,
) -> None:
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    factory = FakeTransportFactory(passive=True)
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path),
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(),
        transport_factory=factory,
        clock=system_clock(),
    )
    native = factory.session_id
    record = tmp_path / ".claude" / "projects" / "original-project" / f"{native}.jsonl"
    record.parent.mkdir(parents=True)
    key = "record-opening"
    row = (
        json.dumps(
            {
                "type": "user",
                "sessionId": native,
                "uuid": key_uuid(key),
                "message": {"role": "user", "content": "open this turn"},
            }
        )
        + "\n"
    )
    _ = record.write_text(row if replayed else "{}\n")
    events, drain = await _events(session)
    try:
        await session.start(resume=native)
        _ = await _wait_for(events, SessionStarted)
        transport = factory.transports[-1]
        release = Event()
        occupied = loop.run_in_executor(None, release.wait)
        try:
            await asyncio.wait_for(session.deliver((HarnessInput.of(key, "open this turn"),)), 2)
        finally:
            release.set()
            _ = await occupied
        _ = await _wait_for(events, InputReceived)
        assert transport.queries == ["open this turn"]

        if replayed:
            # Even a byte-for-byte matching row before the write is not this pickup.
            with record.open("a") as handle:
                _ = handle.write("{}\n")
            await asyncio.sleep(0.07)
            assert not any(isinstance(event, InputInContext) for event in events)
        else:
            with record.open("a") as handle:
                _ = handle.write(row)
            assert (await _wait_for(events, InputInContext)).key == key

        transport.push(user_echo_frame("open this turn", uuid=key_uuid(key)))
        transport.push(result_frame(session_id=native, result="done"))
        assert (await _wait_for(events, TurnCompleted)).text == "done"
        assert sum(isinstance(event, InputInContext) for event in events) == 1
    finally:
        await _close(session, drain)
