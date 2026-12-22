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
    BRIDGE_PULL,
    BridgeAck,
    BridgeArp,
    BridgeBinding,
    BridgeEvents,
    BridgeInboxItem,
    BridgePage,
    BridgePull,
    BridgeStatus,
)
from base.api_contracts.harness.arp.events import InputInContext, InputReceived
from base.lm.harness.codex.daemon_peer import DaemonPeer
from base.lm.harness.codex.daemon_transport import DaemonAppServer
from base.lm.harness.codex.desktop import DesktopSession
from base.lm.harness.codex.frames import JsonRpcError, TransportClosedError
from base.lm.harness.codex.tests.fake_daemon import THREAD, FakeDaemon, daemon_socket
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient, BridgeHost
from meiva_meta_harness.external_bridge.core.codex_driver import CodexDriver
from meiva_meta_harness.external_bridge.core.codex_sender import CodexSender
from meiva_meta_harness.external_bridge.core.codex_socket import (
    CodexServer,
    connect_codex_socket,
)
from meiva_meta_harness.external_bridge.core.codex_state import open_codex_state

_BINDING = BridgeBinding(
    agent_uuid=UUID("0190a000-0000-7000-8000-000000000020"),
    binding_id="e" * 32,
    generation=1,
    provider="codex",
    native_session_id=THREAD,
)


class _UnitHost:
    def __init__(self, items: list[BridgeInboxItem]) -> None:
        self.items = list(items)
        self.acks: list[BridgeAck] = []
        self.events: list[object] = []
        self.watermark = 0

    def statuses(self) -> list[str]:
        return [event.status for event in self.events if isinstance(event, BridgeStatus)]

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == BRIDGE_PULL:
            body = BridgePull.model_validate_json(request.content)
            rest = [item for item in self.items if item.inbox_id > body.cursor]
            items = rest[: body.limit]
            more = len(rest) > len(items)
            page = BridgePage(items=items, next_cursor=items[-1].inbox_id if more else None)
            return httpx.Response(200, json=page.model_dump(mode="json"))
        if request.url.path == BRIDGE_EVENTS:
            batch = BridgeEvents.model_validate_json(request.content)
            self.events.extend(ev.payload for ev in batch.events)
            self.watermark = batch.events[-1].seq
            return httpx.Response(200, json={"watermark": self.watermark})
        if request.url.path == BRIDGE_ACK:
            ack = BridgeAck.model_validate_json(request.content)
            self.acks.append(ack)
            self.items = [item for item in self.items if item.inbox_id != ack.inbox_id]
            return httpx.Response(200, json={"already_acked": False})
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


async def test_codex_sender_holds_in_context_until_item_completed(tmp_path: Path) -> None:
    fake = FakeDaemon(auto_finish=False)
    item = BridgeInboxItem(
        inbox_id=1,
        operation_id="op-hold",
        content="Hello hold",
        delivery_mode=InboxDelivery.QUEUE,
    )
    host = _UnitHost([item])
    async with (
        daemon_socket(fake) as sock,
        httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http,
    ):
        bridge = BridgeClient(
            BridgeHost("https://host.test/bridge/v1", lambda: "t", http), _BINDING
        )
        state = open_codex_state(tmp_path / "codex.db", _BINDING, darwin=False)
        sender = CodexSender(
            bridge, state, lambda: (CodexServer(sock, False),), _session, clock=lambda: 100.0
        )
        driver = CodexDriver(sender.session(sock, asyncio.Event()), state, clock=lambda: 100.0)
        await driver.attach()
        try:
            # Intercept item/completed so we confirm ACK emits InputReceived, NOT InputInContext.
            fake.omit_key = True
            await sender.cycle(driver)
            assert len(host.acks) == 1
            arp_after_ack = [e.event for e in host.events if isinstance(e, BridgeArp)]
            assert any(isinstance(e, InputReceived) and e.key == "op-hold" for e in arp_after_ack)
            assert not any(isinstance(e, InputInContext) for e in arp_after_ack)
        finally:
            await driver.session.close()


async def test_codex_sender_stale_steer_and_uncertain_recovery(tmp_path: Path) -> None:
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
        bridge = BridgeClient(
            BridgeHost("https://host.test/bridge/v1", lambda: "t", http), _BINDING
        )
        state = open_codex_state(tmp_path / "codex-stale.db", _BINDING, darwin=False)
        sender = CodexSender(bridge, state, lambda: (CodexServer(sock, False),), _session)
        driver = CodexDriver(sender.session(sock, asyncio.Event()), state)
        await driver.attach()
        try:
            _ = await fake.start("human")
            await sender.cycle(driver)
            assert host.acks == []
            recorded = state.native_input("op-stale")
            assert recorded is not None and recorded.rejected is True
        finally:
            await driver.session.close()

    # Uncertain send recovers cleanly once history echoes the exact native key.
    drop_fake = FakeDaemon(drop_reply=True)
    queued = BridgeInboxItem(
        inbox_id=2,
        operation_id="op-drop",
        content="Drop reply",
        delivery_mode=InboxDelivery.QUEUE,
    )
    drop_host = _UnitHost([queued])
    async with (
        daemon_socket(drop_fake) as sock,
        httpx.AsyncClient(transport=httpx.MockTransport(drop_host.handle)) as http,
    ):
        bridge = BridgeClient(
            BridgeHost("https://host.test/bridge/v1", lambda: "t", http), _BINDING
        )
        state = open_codex_state(tmp_path / "codex-drop.db", _BINDING, darwin=False)
        sender = CodexSender(bridge, state, lambda: (CodexServer(sock, False),), _session)
        driver = CodexDriver(sender.session(sock, asyncio.Event()), state)
        await driver.attach()
        try:
            with pytest.raises((TransportClosedError, JsonRpcError)):
                await sender.cycle(driver)
        finally:
            await driver.session.close()
        driver2 = CodexDriver(sender.session(sock, asyncio.Event()), state)
        await driver2.attach()
        try:
            await sender.cycle(driver2)
        finally:
            await driver2.session.close()
    assert len(drop_host.acks) == 1
    assert drop_host.acks[0].operation_id == "op-drop"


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
        driver = CodexDriver(sender.session(sock, asyncio.Event()), sender.state)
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
        driver = CodexDriver(sender.session(sock, asyncio.Event()), sender.state)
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
        driver = CodexDriver(sender.session(sock, asyncio.Event()), sender.state)
        await driver.attach()
        try:
            _ = await fake.start("human")
            for _ in range(3):
                await sender.cycle(driver)
        finally:
            await driver.session.close()
        assert (_sends(fake), host.acks) == (["turn/steer"], [])

        # A restarted Bridge still knows which turn refused, and sends once that turn is over.
        fake.refuse_steer = False
        restarted = _sender(http, tmp_path, lambda: servers)
        driver = CodexDriver(restarted.session(sock, asyncio.Event()), restarted.state)
        await driver.attach()
        try:
            await restarted.cycle(driver)
            assert _sends(fake) == ["turn/steer"]
            await fake.finish("done")
            for _ in range(2):
                await restarted.cycle(driver)
        finally:
            await driver.session.close()
    assert _sends(fake) == ["turn/steer", "turn/start", "turn/steer"]
    assert [ack.operation_id for ack in host.acks] == ["op-first", "op-second"]
    assert len(set(fake.requested_keys)) == 2
    first = restarted.state.native_input("op-first")
    assert first is not None and first.context_item is not None and not first.rejected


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
        driver = CodexDriver(sender.session(sock, asyncio.Event()), sender.state)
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
    bridge = BridgeClient(BridgeHost("https://host.test/bridge/v1", lambda: "t", http), _BINDING)
    state = open_codex_state(directory / "codex.db", _BINDING, darwin=False)
    return CodexSender(bridge, state, servers, _session)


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
