from __future__ import annotations

import asyncio
from pathlib import Path

import psutil
import pytest

from base.api_contracts.harness.arp.events import SessionClosed
from base.lm.harness.antigravity.tests.support import (
    make_session,
)
from base.lm.harness.session import SessionClosedError
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from base.native_process.tests.fake_process_control import FakeProcessControl

SESSION_ID = "conv-acp"
# Bounds every wait for something that must happen; no test waits for it to run out.
TIMEOUT_S = 60


async def test_close_joins_the_opening_process_before_returning(tmp_path: Path) -> None:
    entered, unwinding, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    opened: list[psutil.Process] = []

    async def on_process(pid: int) -> None:
        opened.append(psutil.Process(pid))
        entered.set()
        try:
            await asyncio.Future[None]()
        finally:
            unwinding.set()
            await release.wait()

    session = make_session(tmp_path, on_process=on_process)
    opening = asyncio.create_task(session.start())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        closing = asyncio.create_task(session.close())
        try:
            await asyncio.wait_for(unwinding.wait(), 5)
            assert not closing.done() and opened[0].is_running()
        finally:
            release.set()
            await closing
        with pytest.raises(SessionClosedError):
            await opening
        assert not opened[0].is_running() and session.cli_pid is None
    finally:
        await session.close()


@pytest.mark.parametrize("retired", [False, True])
async def test_a_close_after_a_failed_one_stops_the_process(tmp_path: Path, retired: bool) -> None:
    control = FakeProcessControl(forward_to=SYSTEM_PROCESS_CONTROL)
    session = make_session(tmp_path, process_control=control)
    await session.start()
    peer = session._transport
    assert peer is not None and peer.pid is not None
    process = psutil.Process(peer.pid)
    control.session_error = RuntimeError("the process table could not be read")
    if retired:
        session._retire_transport(peer, RuntimeError("the stream broke"))
        assert session._retirement is not None
        await session._retirement
    for _attempt in range(2):
        with pytest.raises(RuntimeError, match="process table"):
            await session.close()
    control.session_error = None
    await session.close()
    await session.close()
    assert not process.is_running() and session.close_isolated
    ended = [event async for event in session.events() if isinstance(event, SessionClosed)]
    assert len(ended) == 1


async def test_a_message_waits_until_the_retired_process_is_gone(tmp_path: Path) -> None:
    control = FakeProcessControl(forward_to=SYSTEM_PROCESS_CONTROL)
    session = make_session(tmp_path, process_control=control)
    await session.start()
    peer = session._transport
    assert peer is not None
    control.session_error = RuntimeError("the process table could not be read")
    session._retire_transport(peer, RuntimeError("the stream broke"))
    with pytest.raises(RuntimeError, match="process table"):
        await session._await_retirement()
    control.session_error = None
    await session._await_retirement()
    assert session._unclosed is None
    await session.close()
