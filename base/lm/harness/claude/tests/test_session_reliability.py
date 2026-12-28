"""What a session does when the CLI drops a tool server, refuses a call, or does not answer."""

from __future__ import annotations

import asyncio
from datetime import UTC
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.events import SessionFailed, ToolResult, TurnCompleted
from base.clock.tests.fakes import system_clock
from base.lm.harness.base_session import SessionBinding
from base.lm.harness.claude.config import BridgeConfig
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.claude.tests.fake_transport import (
    Emit,
    FakeTransportFactory,
    Finish,
    ScriptStep,
    assistant_frame,
    result_frame,
    system_frame,
)
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.session.mcp_server import StdioMcpServer
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records

UNMOUNTED = "claude_mcp_server_unmounted"


def _session(factory: FakeTransportFactory, cwd: Path, *servers: str) -> ClaudeSession:
    return ClaudeSession(
        BridgeConfig(
            cwd=cwd,
            cron_timezone=UTC,
            mcp_servers=tuple(StdioMcpServer(name, Path("/bin/server")) for name in servers),
        ),
        environ={"HOME": str(cwd)},
        binding=SessionBinding(),
        transport_factory=factory,
        clock=system_clock(),
    )


async def _until[T](session: ClaudeSession, kind: type[T]) -> T:
    """The next event of `kind`; a session that failed instead fails the test."""
    async with asyncio.timeout(2):
        async for event in session.events():
            if isinstance(event, kind):
                return event
            assert not isinstance(event, SessionFailed), event.error
    raise AssertionError(f"the session ended before a {kind.__name__}")


async def _turn(session: ClaudeSession, key: str) -> TurnCompleted:
    await session.deliver([HarnessInput.of(key=key, text="hello")])
    return await _until(session, TurnCompleted)


def _reported(**statuses: str) -> list[dict[str, object]]:
    return [{"name": name, "status": status} for name, status in statuses.items()]


@pytest.mark.parametrize(
    ("reported", "warned"),
    [
        (_reported(chrome="connected", computer_use="connected", own="failed"), []),
        (_reported(chrome="connected"), [("computer_use", "missing")]),
        (_reported(chrome="failed", computer_use="connected"), [("chrome", "failed")]),
        (_reported(chrome="pending"), [("chrome", "pending"), ("computer_use", "missing")]),
        ([], [("chrome", "missing"), ("computer_use", "missing")]),
        (None, [("chrome", "missing"), ("computer_use", "missing")]),
    ],
)
async def test_a_configured_server_the_cli_did_not_mount_is_warned_about(
    tmp_path: Path,
    loguru_records: LogRecords,
    reported: list[dict[str, object]] | None,
    warned: list[tuple[str, str]],
) -> None:
    session = _session(
        FakeTransportFactory(mcp_servers=reported), tmp_path, "chrome", "computer_use"
    )
    await session.start()
    try:
        assert not (await _turn(session, "k1")).is_error
    finally:
        await session.close()
    found = loguru_records.extras(event=UNMOUNTED)
    assert [(extra["server"], extra["status"]) for extra in found] == warned


async def test_an_unmounted_server_is_warned_about_once_until_its_status_changes(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    factory = FakeTransportFactory(mcp_servers=_reported(chrome="failed"))
    session = _session(factory, tmp_path, "chrome")
    await session.start()
    try:
        # The CLI sends an init at the start of every turn.
        for key, status in enumerate(("failed", "connected", "connected", "failed", "failed")):
            factory.mcp_servers = _reported(chrome=status)
            factory.transports[-1].push_init()
            _ = await _turn(session, f"k{key}")
    finally:
        await session.close()
    assert len(loguru_records.extras(event=UNMOUNTED)) == 2


def _cost(total: float) -> list[ScriptStep]:
    return [Finish(result_frame(total_cost_usd=total))]


async def test_a_turn_costs_what_the_running_total_of_the_cli_grew_by(tmp_path: Path) -> None:
    # The last total is lower: `/clear` starts the count of the CLI again.
    factory = FakeTransportFactory(scripts=[_cost(0.25), _cost(0.75), _cost(1.0), _cost(0.125)])
    session = _session(factory, tmp_path)
    await session.start()
    try:
        turns = [await _turn(session, f"k{index}") for index in range(4)]
    finally:
        await session.close()
    assert [turn.cost_usd for turn in turns] == [0.25, 0.5, 0.25, 0.125]
    assert [turn.cumulative_cost_usd for turn in turns] == [0.25, 0.75, 1.0, 0.125]
    assert session.totals.cost_usd == 1.125
    assert session.totals.cost_known


async def test_the_first_turn_of_a_resumed_session_does_not_claim_earlier_cost(
    tmp_path: Path,
) -> None:
    factory = FakeTransportFactory(scripts=[_cost(5.0), _cost(5.25)])
    session = _session(factory, tmp_path)
    await session.start(resume="session-1")
    try:
        first, second = await _turn(session, "k1"), await _turn(session, "k2")
    finally:
        await session.close()
    assert (first.cost_usd, first.cumulative_cost_usd) == (None, 5.0)
    assert (second.cost_usd, second.cumulative_cost_usd) == (0.25, 5.25)
    assert session.totals.cost_usd == 0.25
    assert not session.totals.cost_known


async def test_a_compaction_is_not_charged_to_the_next_turn(tmp_path: Path) -> None:
    factory = FakeTransportFactory(
        scripts=[_cost(0.25), _cost(1.0)],
        compact_scripts=[
            [
                Emit(system_frame("compact_boundary")),
                Finish(result_frame(total_cost_usd=0.75)),
            ]
        ],
    )
    session = _session(factory, tmp_path)
    await session.start()
    try:
        _ = await _turn(session, "k1")
        await session.compact()
        assert (await _turn(session, "k2")).cost_usd == 0.25
    finally:
        await session.close()


async def test_a_refused_cron_for_a_date_that_never_comes_leaves_the_session_running(
    tmp_path: Path,
) -> None:
    factory = FakeTransportFactory(passive=True)
    session = _session(factory, tmp_path)
    await session.start()
    try:
        call: dict[str, object] = {"cron": "0 0 30 2 *", "prompt": "x", "recurring": False}
        factory.transports[-1].push(
            assistant_frame(
                content=[{"type": "tool_use", "id": "c1", "name": "CronCreate", "input": call}]
            )
        )
        refusal = {"type": "tool_result", "tool_use_id": "c1", "is_error": True, "content": "no"}
        factory.transports[-1].push(
            {"type": "user", "message": {"role": "user", "content": [refusal]}}
        )
        assert (await _until(session, ToolResult)).is_error
        factory.transports[-1].push(result_frame())
        _ = await _until(session, TurnCompleted)
        assert session.background_work().items == ()
    finally:
        await session.close()


async def test_a_cancelled_close_still_stops_the_cli(tmp_path: Path) -> None:
    factory = FakeTransportFactory(passive=True, unanswered="stop_task")
    session = _session(factory, tmp_path)
    await session.start()
    transport = factory.transports[-1]
    transport.push(system_frame("task_started", task_id="t1", description="sleep"))
    async with asyncio.timeout(2):
        while not session.background_work().items:
            await asyncio.sleep(0.002)
    closing = asyncio.create_task(session.close())
    async with asyncio.timeout(2):
        while ("stop_task", {"task_id": "t1"}) not in transport.requests:
            await asyncio.sleep(0.002)
    _ = closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert transport.closed
    assert session.exit_code == 0
