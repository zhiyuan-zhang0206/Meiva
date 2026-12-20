import asyncio
from pathlib import Path

import pytest
from websockets.asyncio.client import unix_connect

from base.lm.harness.codex.daemon_transport import DaemonAppServer, DaemonConnection
from base.lm.harness.codex.desktop import DesktopAttachError, DesktopSession
from base.lm.harness.codex.frames import JsonObject
from base.lm.harness.codex.tests.fake_daemon import THREAD, FakeDaemon, daemon_socket


def _session(path: Path) -> DesktopSession:
    async def connect() -> DaemonConnection:
        return DaemonConnection(await unix_connect(str(path)), 1)

    return DesktopSession(THREAD, DaemonAppServer(connect), asyncio.Event())


async def test_disk_only_thread_never_resumes() -> None:
    daemon = FakeDaemon(loaded=False)
    async with daemon_socket(daemon) as path:
        session = _session(path)
        try:
            with pytest.raises(DesktopAttachError, match="notLoaded"):
                _ = await session.attach()
            assert [method for method, _ in daemon.calls] == [
                "initialize",
                "initialized",
                "thread/read",
            ]
        finally:
            await session.close()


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
