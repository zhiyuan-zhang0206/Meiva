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
    insert_row,
    row_status,
    wait_until,
    with_virtual_clock,
)
from agent.graph.claim.tests.harness_support import harness_runtime as harness_runtime
from agent.graph.claim.tests.harness_support import hosted_resources as hosted_resources
from agent.graph.llm_errors import FatalLLMStreamError, HarnessTurnHaltedError
from agent.ownership.tests.ownership_support import agent_row
from agent.state import AgentState
from agent.turn.runloop import handle_fatal_llm_error
from base.agents.context import MeivaContext
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import clock_over
from base.lm.harness import (
    HarnessBridge,
    HarnessClosedError,
    HarnessTurnStalledError,
    StreamEndReason,
)
from base.lm.harness.antigravity.session import AgySession
from base.lm.harness.antigravity.tests.support import (
    make_session,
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
    cwd: Path, runtime: RuntimeFixture, agent_id: int, timers: ProbeTimers, *flags: str
) -> AsyncGenerator[
    tuple[AgySession, HarnessBridge, MeivaContext, asyncio.Task[Command[Literal["claim"]]]]
]:
    clock = clock_over(timers)
    roots = bridge_root_values()
    session = make_session(cwd, clock=clock, extra_args=("--test-force-reactive", *flags))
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
    ctx = replace(base.context, harness=Harness.ANTIGRAVITY, harness_bridge=bridge)
    rt = with_virtual_clock(Runtime(context=ctx), timers)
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
        ("usage", StreamEndReason.CLEAN_EOF),
        ("schedule", StreamEndReason.CLEAN_EOF),
        ("interrupt", StreamEndReason.CLEAN_EOF),
        ("expired", StreamEndReason.CLEAN_EOF),
        ("protocol", StreamEndReason.PROTOCOL_ERROR),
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
    inbound = insert_row(db_conn, agent_id, "chat", "user", "run the background job")
    timers = TurnTimers()
    write_live_child(tmp_path)
    async with (
        asyncio.timeout(10),
        _reactive_turn(
            tmp_path, harness_runtime, agent_id, timers, f"--test-reactive-exit={mode}"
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
        if mode == "clean":
            assert (await turn).goto == "claim"
            assert bridge.exit_code == 0
            assert loguru_records.events("llm_turn_aborted") == []
            return
        await _assert_aborted_exit(turn, ctx, agent_id, reason, loguru_records)
        if mode == "protocol":
            assert bridge.exit_code == 0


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


async def test_empty_wakes_cannot_extend_stall_or_duplicate_a_blocked_parent_rpc(
    tmp_path: Path, db_conn: psycopg.Connection, harness_runtime: RuntimeFixture
) -> None:
    agent_id = agent_row(db_conn)
    _ = insert_row(db_conn, agent_id, "chat", "user", "check the planner")
    timers = TurnTimers()
    write_trajectory(tmp_path / "trajectory.json", running=True)
    control = tmp_path / "rpc-control"
    control.mkdir()
    (control / "block-conv-acp").touch()
    (control / "count-requests").touch()
    requests = control / "requests-conv-acp"
    async with (
        asyncio.timeout(10),
        _reactive_turn(
            tmp_path, harness_runtime, agent_id, timers, "--test-reactive-tool-boundary"
        ) as (_, bridge, _, turn),
    ):
        await wait_until(requests.exists, "the real parent RPC is blocked")
        timers.advance(897.5)
        for _ in range(4):
            await asyncio.sleep(0.5)
            timers.advance(0.5)
            bridge.notify_inbound()
            assert bridge.session_active and not turn.done()
        assert timers.monotonic() == 899.5
        await asyncio.sleep(0.5)
        timers.advance(0.5)
        bridge.notify_inbound()
        async with asyncio.timeout(1):
            await wait_until(lambda: not bridge.session_active, "the watchdog retired the session")
        assert requests.read_text().splitlines() == ["started"]
        (control / "release-conv-acp").touch()
        with pytest.raises(HarnessTurnHaltedError) as halted:
            _ = await turn
        cause = halted.value.__cause__
        assert isinstance(cause, HarnessTurnStalledError) and cause.silent_seconds == 900
