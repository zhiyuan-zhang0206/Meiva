from __future__ import annotations

import asyncio
import os
import socket
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from functools import partial
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BRIDGE_EVENTS,
    BRIDGE_HINTS,
    BRIDGE_PULL,
    BridgeAck,
    BridgeBinding,
    BridgeEvents,
    BridgeInboxItem,
    BridgePage,
    BridgeProjection,
    BridgePull,
    BridgeStatus,
)
from base.lm.harness.codex.daemon_peer import DaemonPeer
from base.lm.harness.codex.daemon_transport import DaemonAppServer
from base.lm.harness.codex.desktop import DesktopSession
from base.lm.harness.codex.frames import JsonRpcError, TransportClosedError
from base.lm.harness.codex.tests.fake_daemon import THREAD, FakeDaemon, daemon_socket
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient, BridgeHost
from meiva_meta_harness.external_bridge.core.codex_driver import CodexDriver
from meiva_meta_harness.external_bridge.core.codex_reading import CodexReading
from meiva_meta_harness.external_bridge.core.codex_sender import CodexSender
from meiva_meta_harness.external_bridge.core.codex_socket import (
    CodexServer,
    connect_codex_socket,
)
from meiva_meta_harness.external_bridge.core.follow import follow_bindings

_BINDING = BridgeBinding(
    agent_uuid=UUID("0190a000-0000-7000-8000-000000000020"),
    binding_id="e" * 32,
    provider="codex",
    native_session_id=THREAD,
)


class _UnitHost:
    def __init__(self, items: list[BridgeInboxItem]) -> None:
        self.items = list(items)
        self.acks: list[BridgeAck] = []
        self.events: list[object] = []
        self.read_from_turn_id: str | None = None
        self.refused = 0
        # Pages and events of a Host that runs another release than the Bridge.
        self.other_release = False

    def statuses(self) -> list[str]:
        return [event.status for event in self.events if isinstance(event, BridgeStatus)]

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.other_release:
            self.refused += 1
            if request.url.path == BRIDGE_PULL:
                page = BridgePage(items=[], next_cursor=None).model_dump(mode="json")
                return httpx.Response(200, json={**page, "a_new_field": None})
            return httpx.Response(400)
        if request.url.path == BRIDGE_PULL:
            body = BridgePull.model_validate_json(request.content)
            rest = [item for item in self.items if item.inbox_id > body.cursor]
            items = rest[: body.limit]
            more = len(rest) > len(items)
            page = BridgePage(
                items=items,
                next_cursor=items[-1].inbox_id if more else None,
                read_from_turn_id=self.read_from_turn_id,
            )
            return httpx.Response(200, json=page.model_dump(mode="json"))
        if request.url.path == BRIDGE_EVENTS:
            batch = BridgeEvents.model_validate_json(request.content)
            self.events.extend(batch.events)
            return httpx.Response(204)
        if request.url.path == BRIDGE_ACK:
            ack = BridgeAck.model_validate_json(request.content)
            self.acks.append(ack)
            self.items = [item for item in self.items if item.inbox_id != ack.inbox_id]
            return httpx.Response(200, json={"already_acked": False})
        if request.url.path == BRIDGE_HINTS:
            return httpx.Response(200, headers={"content-type": "text/event-stream"})
        raise AssertionError(f"Unexpected path {request.url.path}")


def _session(path: Path, wake: asyncio.Event) -> DesktopSession:
    connect = partial(
        connect_codex_socket,
        path,
        uid=os.geteuid(),
        peer=lambda _s: DaemonPeer(uid=os.geteuid(), pid=os.getpid()),
        make_socket=partial(socket.socket, socket.AF_UNIX, socket.SOCK_STREAM),
    )
    return DesktopSession(THREAD, DaemonAppServer(connect), wake)


async def test_stale_steer_is_sent_again_into_the_next_turn(tmp_path: Path) -> None:
    fake = FakeDaemon(steer_race="ended")
    steer = BridgeInboxItem(
        inbox_id=1,
        operation_id="op-stale",
        content="Steer late",
        delivery_mode=InboxDelivery.STEER,
    )
    host = _UnitHost([steer])
    async with (
        daemon_socket(fake) as sock,
        httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http,
    ):
        sender = _sender(http, tmp_path, lambda: (CodexServer(sock, False),))
        driver = CodexDriver(sender.session(sock, asyncio.Event()), sender.reading)
        await driver.attach()
        try:
            _ = await fake.start("human")
            await sender.cycle(driver)
            assert (_sends(fake), host.acks) == (["turn/steer"], [])
            fake.steer_race = "none"
            await sender.cycle(driver)
        finally:
            await driver.session.close()
    assert _sends(fake) == ["turn/steer", "turn/start"]
    assert [ack.operation_id for ack in host.acks] == ["op-stale"]


async def test_restart_after_a_lost_reply_finds_the_message_in_history_and_does_not_resend(
    tmp_path: Path,
) -> None:
    fake = FakeDaemon(drop_reply=True)
    queued = BridgeInboxItem(
        inbox_id=2,
        operation_id="op-drop",
        content="Drop reply",
        delivery_mode=InboxDelivery.QUEUE,
    )
    host = _UnitHost([queued])
    async with (
        daemon_socket(fake) as sock,
        httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http,
    ):
        servers = (CodexServer(sock, False),)
        sender = _sender(http, tmp_path, lambda: servers)
        driver = CodexDriver(sender.session(sock, asyncio.Event()), sender.reading)
        await driver.attach()
        try:
            with pytest.raises((TransportClosedError, JsonRpcError)):
                await sender.cycle(driver)
        finally:
            await driver.session.close()
        restarted = _sender(http, tmp_path, lambda: servers)
        driver = CodexDriver(restarted.session(sock, asyncio.Event()), restarted.reading)
        await driver.attach()
        try:
            await restarted.cycle(driver)
        finally:
            await driver.session.close()
    assert len(_sends(fake)) == 1
    assert [ack.operation_id for ack in host.acks] == ["op-drop"]


@pytest.mark.parametrize(
    ("held", "read"), [("turn-1", ["turn-1", "turn-2", "turn-3"]), (None, ["turn-3"])]
)
async def test_restart_reads_history_back_to_the_newest_turn_the_host_holds(
    tmp_path: Path, held: str | None, read: list[str]
) -> None:
    fake = FakeDaemon(auto_finish=False)
    host = _UnitHost([])
    host.read_from_turn_id = held
    for number in range(1, 4):
        _ = await fake.start(f"message {number}")
        await fake.finish(f"reply {number}")

    def turns() -> list[str]:
        projections = [event for event in host.events if isinstance(event, BridgeProjection)]
        return list(dict.fromkeys(event.provider_turn_id for event in projections))

    async with (
        daemon_socket(fake) as sock,
        httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http,
    ):
        sender = _sender(http, tmp_path, lambda: (CodexServer(sock, False),))
        async with _serving(sender, asyncio.Event()):
            await _until(lambda: "turn-3" in turns())
    assert turns() == read


_EARLIER_QUEUE_THEN_STEER = [
    BridgeInboxItem(
        inbox_id=1, operation_id="op-queue", content="First", delivery_mode=InboxDelivery.QUEUE
    ),
    BridgeInboxItem(
        inbox_id=2, operation_id="op-steer", content="Second", delivery_mode=InboxDelivery.STEER
    ),
]


async def test_steer_takes_earlier_queue_rows_into_the_running_turn_in_order(
    tmp_path: Path,
) -> None:
    fake = FakeDaemon(auto_finish=False)
    host = _UnitHost(_EARLIER_QUEUE_THEN_STEER)
    async with (
        daemon_socket(fake) as sock,
        httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http,
    ):
        sender = _sender(http, tmp_path, lambda: (CodexServer(sock, False),))
        driver = CodexDriver(sender.session(sock, asyncio.Event()), sender.reading)
        await driver.attach()
        try:
            _ = await fake.start("human")
            await sender.cycle(driver)
        finally:
            await driver.session.close()
    assert [ack.operation_id for ack in host.acks] == ["op-queue", "op-steer"]
    assert [method for method, _ in fake.calls if method.startswith("turn/s")] == [
        "turn/steer",
        "turn/steer",
    ]


async def test_running_thread_without_a_known_turn_lets_no_later_row_pass(tmp_path: Path) -> None:
    fake = FakeDaemon(auto_finish=False)
    host = _UnitHost(_EARLIER_QUEUE_THEN_STEER)

    def handle(request: httpx.Request) -> httpx.Response:
        response = host.handle(request)
        # The turn ends while the sweep is between its first and second row.
        if (
            request.url.path == BRIDGE_PULL
            and BridgePull.model_validate_json(request.content).cursor
        ):
            fake.active = None
        return response

    async with (
        daemon_socket(fake) as sock,
        httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http,
    ):
        sender = _sender(http, tmp_path, lambda: (CodexServer(sock, False),))
        driver = CodexDriver(sender.session(sock, asyncio.Event()), sender.reading)
        await driver.attach()
        try:
            # The thread reports a running turn before any frame has named it.
            fake.active = "turn-unannounced"
            await sender.cycle(driver)
            assert (host.acks, _started(fake)) == ([], False)
            fake.active = None
            await sender.cycle(driver)
        finally:
            await driver.session.close()
    assert [ack.operation_id for ack in host.acks][:1] == ["op-queue"]


_TWO_STEERS = [
    BridgeInboxItem(
        inbox_id=1, operation_id="op-first", content="First", delivery_mode=InboxDelivery.STEER
    ),
    BridgeInboxItem(
        inbox_id=2, operation_id="op-second", content="Second", delivery_mode=InboxDelivery.STEER
    ),
]


def _sends(fake: FakeDaemon) -> list[str]:
    return [method for method, _ in fake.calls if method in {"turn/start", "turn/steer"}]


async def test_refused_steer_stays_first_and_is_sent_once_after_its_turn_ends(
    tmp_path: Path,
) -> None:
    fake = FakeDaemon(auto_finish=False, refuse_steer=True)
    host = _UnitHost(_TWO_STEERS)
    async with (
        daemon_socket(fake) as sock,
        httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http,
    ):
        servers = (CodexServer(sock, False),)
        sender = _sender(http, tmp_path, lambda: servers)
        driver = CodexDriver(sender.session(sock, asyncio.Event()), sender.reading)
        await driver.attach()
        try:
            _ = await fake.start("human")
            for _ in range(3):
                await sender.cycle(driver)
            assert (_sends(fake), host.acks) == (["turn/steer"], [])

            # The refusing turn is not steered again; the message goes out once it is over.
            fake.refuse_steer = False
            await sender.cycle(driver)
            assert _sends(fake) == ["turn/steer"]
            await fake.finish("done")
            for _ in range(2):
                await sender.cycle(driver)
        finally:
            await driver.session.close()
    assert _sends(fake) == ["turn/steer", "turn/start", "turn/steer"]
    assert [ack.operation_id for ack in host.acks] == ["op-first", "op-second"]
    assert len(set(fake.requested_keys)) == 2


async def test_refused_steer_goes_into_the_turn_that_replaced_the_refusing_one(
    tmp_path: Path,
) -> None:
    fake = FakeDaemon(auto_finish=False, steer_race="replaced")
    host = _UnitHost(_TWO_STEERS)
    async with (
        daemon_socket(fake) as sock,
        httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http,
    ):
        sender = _sender(http, tmp_path, lambda: (CodexServer(sock, False),))
        driver = CodexDriver(sender.session(sock, asyncio.Event()), sender.reading)
        await driver.attach()
        try:
            _ = await fake.start("human")
            await sender.cycle(driver)
            assert host.acks == []
            fake.steer_race = "none"
            await sender.cycle(driver)
        finally:
            await driver.session.close()
    assert _sends(fake) == ["turn/steer"] * 3
    assert [ack.operation_id for ack in host.acks] == ["op-first", "op-second"]


_HELLO = BridgeInboxItem(
    inbox_id=1, operation_id="op", content="Hello", delivery_mode=InboxDelivery.QUEUE
)


def _sender(
    http: httpx.AsyncClient, directory: Path, servers: Callable[[], tuple[CodexServer, ...]]
) -> CodexSender:
    bridge = BridgeClient(
        BridgeHost("https://host.test/bridge/v1", lambda: "t", http),
        _BINDING,
        Path("/fixture-home"),
    )
    return CodexSender(bridge, directory / "uploads", CodexReading(THREAD), servers, _session)


@asynccontextmanager
async def _serving(
    sender: CodexSender, wake: asyncio.Event
) -> AsyncGenerator[asyncio.Task[str | None]]:
    serving = asyncio.create_task(sender.serve(wake))
    try:
        yield serving
    finally:
        _ = serving.cancel()
        with suppress(asyncio.CancelledError):
            _ = await serving


def _started(fake: FakeDaemon) -> bool:
    return any(method == "turn/start" for method, _ in fake.calls)


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("source", "in_the_app", "in_the_daemon", "receives"),
    [
        ("cli", True, False, "app"),
        ("vscode", False, True, "daemon"),
        ("vscode", False, False, "app"),
        ("cli", False, False, "daemon"),
    ],
)
async def test_message_goes_where_the_thread_is_open_and_else_to_its_own_client(
    tmp_path: Path, source: str, in_the_app: bool, in_the_daemon: bool, receives: str
) -> None:
    fakes = {
        "app": FakeDaemon(loaded=in_the_app, source=source),
        "daemon": FakeDaemon(loaded=in_the_daemon, source=source),
    }
    host = _UnitHost([_HELLO])
    async with (
        daemon_socket(fakes["app"]) as app,
        daemon_socket(fakes["daemon"]) as daemon,
        httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http,
    ):
        servers = (
            CodexServer(tmp_path / "quit.sock", False),
            CodexServer(app, False),
            CodexServer(daemon, True),
        )
        sender = _sender(http, tmp_path, lambda: servers)
        async with _serving(sender, asyncio.Event()):
            await _until(lambda: len(host.acks) == 1)
    assert [name for name, fake in fakes.items() if _started(fake)] == [receives]


async def test_message_for_a_closed_app_thread_waits_until_the_app_runs(tmp_path: Path) -> None:
    daemon_only = FakeDaemon(loaded=False)
    host = _UnitHost([_HELLO])
    async with (
        daemon_socket(daemon_only) as daemon,
        daemon_socket(FakeDaemon(loaded=False)) as app,
        httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http,
    ):
        servers = [CodexServer(daemon, True)]
        sender = _sender(http, tmp_path, lambda: tuple(servers))
        wake = asyncio.Event()
        async with _serving(sender, wake) as serving:
            await _until(lambda: bool(host.statuses()))
            servers.insert(0, CodexServer(app, False))
            wake.set()
            async with asyncio.timeout(5):
                assert await serving is None
        assert (host.statuses(), host.acks, _started(daemon_only)) == (["unavailable"], [], False)
        async with _serving(sender, wake):
            await _until(lambda: len(host.acks) == 1)
    assert not _started(daemon_only)


async def test_a_host_that_fails_a_request_does_not_end_the_session(tmp_path: Path) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200 if request.url.path == BRIDGE_HINTS else 500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as http:
        run = asyncio.create_task(_sender(http, tmp_path, tuple).run())
        ended, _ = await asyncio.wait({run}, timeout=0.2)
        assert not ended
        _ = run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run


async def test_a_message_waits_while_the_host_runs_another_release(tmp_path: Path) -> None:
    """A release replaces the Host first and restarts the Bridge after it. In between the two do not
    understand each other: the Bridge only tries again, and the message arrives once."""
    fake, host = FakeDaemon(), _UnitHost([_HELLO])
    host.other_release = True

    async def bindings() -> list[BridgeBinding]:
        return [_BINDING]

    async def soon(_seconds: float) -> None:
        await asyncio.sleep(0.01)

    async with (
        daemon_socket(fake) as sock,
        httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http,
    ):

        async def serve(_binding: BridgeBinding) -> None:
            await _sender(http, tmp_path, lambda: (CodexServer(sock, False),)).run()

        following = asyncio.create_task(follow_bindings(bindings, serve, sleep=soon))
        try:
            await _until(lambda: host.refused > 1)
            assert (_sends(fake), host.acks, host.items) == ([], [], [_HELLO])
            host.other_release = False
            await _until(lambda: bool(host.acks))
        finally:
            _ = following.cancel()
            with suppress(asyncio.CancelledError):
                await following
    assert _sends(fake) == ["turn/start"]
    assert [ack.operation_id for ack in host.acks] == ["op"]


async def test_app_that_was_quit_is_reported_once_and_found_when_it_opens(tmp_path: Path) -> None:
    host = _UnitHost([])
    async with (
        daemon_socket(FakeDaemon()) as app,
        httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http,
    ):
        servers = [CodexServer(tmp_path / "quit.sock", False)]
        sender = _sender(http, tmp_path, lambda: tuple(servers))
        wake = asyncio.Event()
        for _ in range(2):
            assert "No Codex App Server answers" in str(await sender.serve(wake))
        assert host.statuses() == ["unavailable"]
        servers[:] = [CodexServer(app, False)]
        async with _serving(sender, wake):
            await _until(lambda: host.statuses() == ["unavailable", "idle"])
