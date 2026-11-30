from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path
from typing import Literal

import psycopg
import pytest
from langgraph.runtime import Runtime
from langgraph.types import Command

from agent.graph.claim.harness_turn import harness_turn_node
from agent.graph.claim.tests.harness_support import (
    ProbeTimers,
    RuntimeFixture,
    config,
    input_key,
    insert_row,
    row_status,
    wait_until,
)
from agent.graph.claim.tests.harness_support import harness_runtime as harness_runtime
from agent.graph.claim.tests.harness_support import hosted_resources as hosted_resources
from agent.llm.errors import FatalLLMStreamError, HarnessTurnHaltedError
from agent.ownership.tests.ownership_support import agent_row
from agent.state import AgentState
from agent.turn.runloop import handle_fatal_llm_error
from base.agents.context import MeivaContext
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import clock_over
from base.config.tests.configuration import defaults
from base.host.env.agent_slices import AgentSlices
from base.lm.harness import (
    HarnessBridge,
    HarnessClosedError,
    HarnessTurnStalledError,
    StreamEndReason,
    ToolUse,
)
from base.lm.harness.antigravity.session import AgySession
from base.lm.harness.antigravity.tests.support import (
    make_session,
    trajectory_http_stub,
    write_live_child,
    write_trajectory,
)
from base.lm.harness.tests.roots import bridge_root_values
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records


class TurnTimers(ProbeTimers):
    async def asleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


@asynccontextmanager
async def _reactive_turn(
    cwd: Path,
    runtime: RuntimeFixture,
    agent_id: int,
    timers: ProbeTimers,
    *flags: str,
    rpc_address: str | None = None,
) -> AsyncGenerator[
    tuple[AgySession, HarnessBridge, MeivaContext, asyncio.Task[Command[Literal["claim"]]]]
]:
    clock = clock_over(timers)
    roots = bridge_root_values()
    session = make_session(
        cwd, clock=clock, extra_args=("--test-force-reactive", *flags), rpc_address=rpc_address
    )
    bridge = HarnessBridge(
        Harness.ANTIGRAVITY,
        agent_id,
        lambda _: session,
        timestamp_prefix=roots.timestamp_prefix,
        registration_ttl_seconds=30,
        clock=clock,
        handle_rng=roots.handle_rng,
        controller_pid=roots.controller_pid,
    )
    base = runtime(None, agent_id=agent_id)
    agent = AgentSlices.resolve(
        {"harness_turn_stall_seconds": 900.0},
        default_reader=defaults(general__message_timestamps=False),
    )
    ctx = replace(
        base.context,
        harness=Harness.ANTIGRAVITY,
        harness_bridge=bridge,
        agent=agent,
        clock_factory=lambda: clock,
    )
    rt = Runtime(context=ctx)
    turn = asyncio.create_task(harness_turn_node(AgentState(), rt, config(agent_id)))
    try:
        yield session, bridge, rt.context, turn
    finally:
        _ = turn.cancel()
        with suppress(asyncio.CancelledError, FatalLLMStreamError):
            _ = await turn
        await bridge.close()


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("clean", StreamEndReason.CLEAN_EOF),
        ("delayed_eof", StreamEndReason.CLEAN_EOF),
        ("usage", StreamEndReason.CLEAN_EOF),
        ("schedule", StreamEndReason.CLEAN_EOF),
        ("interrupt", StreamEndReason.CLEAN_EOF),
        ("expired", StreamEndReason.CLEAN_EOF),
        ("protocol", StreamEndReason.PROTOCOL_ERROR),
        ("invalid_envelope", StreamEndReason.PROTOCOL_ERROR),
        ("nonzero", StreamEndReason.PROCESS_ERROR),
        ("unknown", StreamEndReason.PROCESS_ERROR),
    ],
)
async def test_open_antigravity_turn_exit_uses_current_evidence_and_exit_reason(
    mode: str,
    reason: StreamEndReason,
    tmp_path: Path,
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
    loguru_records: LogRecords,
) -> None:
    agent_id = agent_row(db_conn)
    prompt = "run the background job"
    inbound = insert_row(db_conn, agent_id, "chat", "user", prompt)
    timers = TurnTimers()
    write_live_child(tmp_path)
    async with (
        asyncio.timeout(10),
        _reactive_turn(
            tmp_path,
            harness_runtime,
            agent_id,
            timers,
            f"--test-reactive-exit={mode}",
            f"--test-receipt={prompt}:{input_key(inbound)}",
        ) as (session, bridge, ctx, turn),
    ):
        await wait_until(lambda: row_status(db_conn, inbound) == "done", "input in context")
        turn_id = session.active_turn_id
        assert turn_id is not None
        assert await bridge.waiting_on_background([turn_id])
        if mode in {"usage", "schedule", "interrupt", "expired"}:
            write_trajectory(tmp_path / "trajectory-child.json")
        if mode == "expired":
            timers.advance(2)
        if mode == "interrupt":
            _ = await bridge.interrupt()
        else:
            (tmp_path / "release-exit").touch()
        if mode == "delayed_eof":
            await _expire_evidence_after_eof(session, tmp_path, timers)
        if mode in {"clean", "delayed_eof"}:
            assert (await turn).goto == "claim"
            assert bridge.exit_code == 0
            assert loguru_records.events("llm_turn_aborted") == []
            return
        await _assert_aborted_exit(turn, ctx, agent_id, reason, loguru_records)
        assert not bridge.session_active


async def _expire_evidence_after_eof(session: AgySession, cwd: Path, timers: TurnTimers) -> None:
    transport = session._transport
    assert transport is not None
    try:
        _ = await transport._stdout_ended.wait()
        assert transport.confirmed_background_wait()
        timers.advance(2)
    finally:
        (cwd / "allow-natural-exit").touch()


async def _assert_aborted_exit(
    turn: asyncio.Task[Command[Literal["claim"]]],
    ctx: MeivaContext,
    agent_id: int,
    reason: StreamEndReason,
    loguru_records: LogRecords,
) -> None:
    with pytest.raises(FatalLLMStreamError) as aborted:
        _ = await turn
    cause = aborted.value.__cause__
    assert isinstance(cause, HarnessClosedError)
    assert cause.stream_end is not None and cause.stream_end.reason is reason
    assert cause.stream_end.parked_turn_id is None
    if reason is StreamEndReason.PROTOCOL_ERROR:
        assert "invalid ACP frame" in str(aborted.value)
    _ = await handle_fatal_llm_error(aborted.value, ctx, agent_id, planned_stop=False, circuit=None)
    assert len(loguru_records.events("llm_turn_aborted")) == 1


async def _release_tool_and_wait_for_graph(bridge: HarnessBridge, cwd: Path) -> None:
    observer = await bridge.subscribe()
    try:
        (cwd / "release-reactive-tool").touch()
        while (event := await observer.get()) is not None:
            if isinstance(event, ToolUse) and event.tool_use_id == "reactive-work":
                break
        else:
            pytest.fail("the fake ACP peer did not publish its foreground tool")
    finally:
        observer.close()
    pump = bridge._pump
    assert pump is not None
    await wait_until(
        lambda: not any(sub.unread for sub in pump._subscriptions), "graph read the foreground tool"
    )


async def test_empty_wakes_cannot_extend_stall_or_duplicate_a_blocked_parent_rpc(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    harness_runtime: RuntimeFixture,
) -> None:
    agent_id = agent_row(db_conn)
    prompt = "check the planner"
    inbound = insert_row(db_conn, agent_id, "chat", "user", prompt)
    timers = TurnTimers()
    async with (
        asyncio.timeout(15),
        trajectory_http_stub() as rpc,
        asyncio.TaskGroup() as callers,
        _reactive_turn(
            tmp_path,
            harness_runtime,
            agent_id,
            timers,
            "--test-reactive-tool-boundary",
            "--test-hold-reactive-tool",
            f"--test-receipt={prompt}:{input_key(inbound)}",
            rpc_address=rpc.address,
        ) as (session, bridge, _, turn),
    ):
        await wait_until(lambda: row_status(db_conn, inbound) == "done", "input in context")
        await _release_tool_and_wait_for_graph(bridge, tmp_path)
        transport, turn_id = session._transport, session.active_turn_id
        assert transport is not None and turn_id is not None
        first = callers.create_task(bridge.foreground_idle([turn_id]))
        await wait_until(lambda: transport._wait_probe is not None, "watchdog admitted")
        _ = await rpc.started.wait()
        probe = transport._wait_probe
        assert probe is not None and not probe.done()
        second = callers.create_task(bridge.foreground_idle([turn_id]))
        timers.advance(897.5)
        for _ in range(4):
            await timers.advance_and_probe(bridge, 0.5)
            assert bridge.session_active and not turn.done()
            assert transport._wait_probe is probe and not probe.done()
        timers.advance(0.5)
        bridge.notify_inbound()
        async with asyncio.timeout(5):
            with pytest.raises(HarnessTurnHaltedError) as halted:
                _ = await turn
            _ = await rpc.disconnected.wait()
        assert probe.cancelled()
        assert not (await first) and not (await second)
        cause = halted.value.__cause__
        assert isinstance(cause, HarnessTurnStalledError) and cause.silent_seconds == 900
