from __future__ import annotations

import asyncio
import os
import socket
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
from meiva_meta_harness.external_bridge.core.codex_socket import connect_codex_socket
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

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == BRIDGE_PULL:
            page = BridgePage(items=self.items[:1], next_cursor=None)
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
        sender = CodexSender(bridge, state, lambda wake: _session(sock, wake), clock=lambda: 100.0)
        driver = CodexDriver(sender.session(asyncio.Event()), state, clock=lambda: 100.0)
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
        sender = CodexSender(bridge, state, lambda wake: _session(sock, wake))
        driver = CodexDriver(sender.session(asyncio.Event()), state)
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
        sender = CodexSender(bridge, state, lambda wake: _session(sock, wake))
        driver = CodexDriver(sender.session(asyncio.Event()), state)
        await driver.attach()
        try:
            with pytest.raises((TransportClosedError, JsonRpcError)):
                await sender.cycle(driver)
        finally:
            await driver.session.close()
        driver2 = CodexDriver(sender.session(asyncio.Event()), state)
        await driver2.attach()
        try:
            await sender.cycle(driver2)
        finally:
            await driver2.session.close()
    assert len(drop_host.acks) == 1
    assert drop_host.acks[0].operation_id == "op-drop"
