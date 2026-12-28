import asyncio
from pathlib import Path

import pytest
from websockets.asyncio.client import unix_connect

from base.lm.harness.codex.daemon_transport import DaemonAppServer, DaemonConnection
from base.lm.harness.codex.desktop import DesktopAttachError, DesktopSession, thread_status
from base.lm.harness.codex.frames import JsonObject
from base.lm.harness.codex.tests.fake_daemon import THREAD, FakeDaemon, daemon_socket


def _session(path: Path) -> DesktopSession:
    async def connect() -> DaemonConnection:
        return DaemonConnection(await unix_connect(str(path)), 1)

    return DesktopSession(THREAD, DaemonAppServer(connect), asyncio.Event())


async def test_attaching_leaves_a_closed_thread_closed_until_it_is_subscribed() -> None:
    daemon = FakeDaemon(loaded=False)
    async with daemon_socket(daemon) as path:
        session = _session(path)
        try:
            assert await session.attach() == "notLoaded"
            assert [method for method, _ in daemon.calls] == [
                "initialize",
                "initialized",
                "thread/read",
            ]
            assert await session.subscribe() == "idle"
        finally:
            await session.close()
        assert daemon.calls[-1] == ("thread/unsubscribe", {"threadId": THREAD})


@pytest.mark.parametrize(("effort", "known"), [("high", "high"), ("hyper", None)])
async def test_a_reasoning_effort_of_a_newer_model_does_not_stop_the_attach(
    effort: str, known: str | None
) -> None:
    daemon = FakeDaemon(effort=effort)
    async with daemon_socket(daemon) as path:
        session = _session(path)
        try:
            assert await session.attach() == "idle"
            assert session.reasoning_effort == known
        finally:
            await session.close()


def test_a_failed_thread_refuses_to_attach() -> None:
    with pytest.raises(DesktopAttachError, match="systemError"):
        _ = thread_status({"type": "systemError"})


async def test_notification_scope_and_unsubscribe() -> None:
    daemon = FakeDaemon()
    async with daemon_socket(daemon) as path:
        session = _session(path)
        try:
            assert await session.attach() == "idle"
            notice: JsonObject = {"turn": {"id": "different", "items": [], "status": "inProgress"}}
            await daemon.notify("turn/started", notice, thread="another-thread")
            _ = await daemon.start("Desktop")
            _ = await session.read_status()
            assert [method for method, _ in session.drain()] == ["turn/started", "item/completed"]
        finally:
            await session.close()
        assert daemon.calls[-1] == ("thread/unsubscribe", {"threadId": THREAD})
        await daemon.finish("Desktop stayed open")
        assert not daemon.subscribers
