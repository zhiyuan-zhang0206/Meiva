import asyncio
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import httpx
import pytest

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.timeline_v4 import TimelineItemStatus
from base.api_contracts.external_bridge.wire import BridgeArp, BridgeBinding, BridgeProjection
from base.api_contracts.harness.arp.events import (
    InputInContext,
    InputReceived,
    TextDelta,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.codex.desktop import DesktopAttachError
from base.lm.harness.codex.frames import TransportClosedError, as_object
from base.lm.harness.codex.tests.fake_daemon import THREAD, FakeDaemon, daemon_socket
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    ROOT,
)
from meiva_meta_harness.external_bridge.core.codex_driver import CodexDriver
from meiva_meta_harness.external_bridge.core.codex_sender import CodexSender
from tests.integration.browser_http.codex_bridge_fixture import HostFixture, host_fixture


@asynccontextmanager
async def _driver(sender: CodexSender) -> AsyncGenerator[CodexDriver]:
    (server,) = sender.servers()
    driver = CodexDriver(sender.session(server.path, asyncio.Event()), sender.state)
    try:
        _ = await sender.bridge.pull(0)
        await driver.attach()
        yield driver
    finally:
        await driver.session.close()


def _arp(host: HostFixture) -> list[object]:
    return [row.payload.event for row in host.wire.events if isinstance(row.payload, BridgeArp)]


def _wire_user_sources(host: HostFixture) -> list[tuple[str, str | None]]:
    return [
        (row.payload.provider_turn_id, row.payload.item.source)
        for row in host.wire.events
        if isinstance(row.payload, BridgeProjection) and row.payload.item.kind == "user_message"
    ]


def _assert_reconciled_user(
    host: HostFixture, binding: BridgeBinding, inbox_id: int, turn_id: str, item_id: str
) -> str:
    item, source_key = host.inbox_item(inbox_id)
    assert (
        item.item_id,
        item.status,
        item.source,
        item.meta.provider_turn_id,
        source_key,
    ) == (
        f"inbox:{inbox_id}",
        TimelineItemStatus.COMPLETED,
        "user",
        turn_id,
        f"br:{binding.binding_id}:{turn_id}:{item_id}",
    )
    return item.payload


async def test_explicit_claim_and_peer_ownership_precede_subscription(tmp_path: Path) -> None:
    host, fake = host_fixture(tmp_path), FakeDaemon()
    async with host.client, daemon_socket(fake) as socket:
        bogus = BridgeBinding(
            agent_uuid=ROOT,
            binding_id="a" * 32,
            generation=1,
            provider="codex",
            native_session_id=THREAD,
        )
        await host.sender(bogus, socket).run()
        assert not fake.calls and not host.peers
        assert host.identity.active_binding(ROOT) is None
        assert not host.projections(bogus)
        binding = host.bind()
        wrong_user = host.sender(binding, socket, correct_uid=False)
        with pytest.raises(DesktopAttachError, match="peer does not match"):
            async with _driver(wrong_user):
                pytest.fail("Wrong peer must never attach")
        assert not fake.calls
        sender = host.sender(binding, socket)
        async with _driver(sender):
            assert [method for method, _ in fake.calls] == [
                "initialize",
                "initialized",
                "thread/read",
                "thread/resume",
                "thread/turns/list",
            ]
            assert all(peer.uid == os.geteuid() and peer.pid == os.getpid() for peer in host.peers)
            assert host.identity.active_binding(ROOT) is not None


async def test_idle_start_streams_and_acks_one_bridge_turn(tmp_path: Path) -> None:
    host, fake = host_fixture(tmp_path), FakeDaemon()
    async with host.client, daemon_socket(fake) as socket:
        binding = host.bind()
        inbox = host.inbox("BRIDGE-START-1")
        sender = host.sender(binding, socket)
        async with _driver(sender) as driver:
            await sender.cycle(driver)
            await sender.cycle(driver)
        (key,) = fake.requested_keys
        assert host.acks() == [(inbox, "codex", key)]
        assert host.wire.ack_calls == 1
        rows = host.projections(binding)
        assert [(row.provider_turn_id, row.item.kind) for row in rows] == [
            ("turn-1", "assistant_message")
        ]
        assert "BRIDGE-START-1" in _assert_reconciled_user(host, binding, inbox, "turn-1", "item-1")
        assert _wire_user_sources(host) == [("turn-1", "bridge")]
        arp = _arp(host)
        assert [type(event) for event in arp] == [
            InputReceived,
            TurnStarted,
            InputInContext,
            TextDelta,
            TextDelta,
            TurnCompleted,
        ]
        assert any(
            isinstance(event, TurnStarted) and event.origin == TurnOrigin.INPUT for event in arp
        )
        assert any(
            isinstance(event, TurnCompleted) and "BRIDGE-START-1" in event.text for event in arp
        )


async def test_a_message_opens_a_closed_thread_and_an_empty_inbox_does_not(
    tmp_path: Path,
) -> None:
    host, fake = host_fixture(tmp_path), FakeDaemon(loaded=False)
    async with host.client, daemon_socket(fake) as socket:
        _ = await fake.start("Asked before closing")
        await fake.finish("Answered before closing")
        binding = host.bind()
        sender = host.sender(binding, socket)
        async with _driver(sender) as driver:
            await sender.cycle(driver)
            assert not fake.loaded
            assert driver.status == "idle"
            assert [row.item.payload for row in host.projections(binding)] == [
                "Asked before closing",
                "Answered before closing",
            ]
            inbox = host.inbox("WAKE-1")
            await sender.cycle(driver)
        assert fake.loaded
        (key,) = fake.requested_keys
        assert host.acks() == [(inbox, "codex", key)]


async def test_a_closed_thread_is_followed_once_the_user_opens_it(tmp_path: Path) -> None:
    host, fake = host_fixture(tmp_path), FakeDaemon(loaded=False)
    async with host.client, daemon_socket(fake) as socket:
        binding = host.bind()
        sender = host.sender(binding, socket)
        async with _driver(sender) as driver:
            await sender.cycle(driver)
            fake.loaded = True
            await sender.cycle(driver)
            _ = await fake.start("Typed in the app")
            _ = await driver.session.read_status()
            await sender.cycle(driver)
        assert [row.item.payload for row in host.projections(binding)] == ["Typed in the app"]


async def test_busy_steer_takes_the_earlier_queued_message_and_preserves_native_origin(
    tmp_path: Path,
) -> None:
    host, fake = host_fixture(tmp_path), FakeDaemon(auto_finish=False)
    async with host.client, daemon_socket(fake) as socket:
        binding = host.bind()
        sender = host.sender(binding, socket)
        async with _driver(sender) as driver:
            turn = await fake.start("DESKTOP-HUMAN-1")
            _ = await driver.session.read_status()
            queued = host.inbox("QUEUED-1")
            await sender.cycle(driver)
            assert not fake.requested_keys
            steer = host.inbox("BRIDGE-STEER-1", InboxDelivery.STEER)
            await sender.cycle(driver)
            assert fake.active == turn
            queued_key, steer_key = fake.requested_keys
            assert host.acks() == [(queued, "codex", queued_key), (steer, "codex", steer_key)]
            assert [
                (method, params.get("expectedTurnId"))
                for method, params in fake.calls
                if method in {"turn/start", "turn/steer"}
            ] == [("turn/steer", turn), ("turn/steer", turn)]
            assert [
                (row.provider_turn_id, row.item.source) for row in host.projections(binding)
            ] == [(turn, "native")]
            assert "QUEUED-1" in _assert_reconciled_user(host, binding, queued, turn, "item-2")
            assert "BRIDGE-STEER-1" in _assert_reconciled_user(host, binding, steer, turn, "item-3")
            assert _wire_user_sources(host) == [
                (turn, "native"),
                (turn, "bridge"),
                (turn, "bridge"),
            ]
            await fake.finish("Desktop turn completed")
            _ = await fake.start()
            await fake.finish("Unknown native origin")
            _ = await driver.session.read_status()
            await sender.cycle(driver)
        starts = [event for event in _arp(host) if isinstance(event, TurnStarted)]
        assert [(event.turn_id, event.origin, event.detail) for event in starts[:2]] == [
            (turn, TurnOrigin.HARNESS, "native"),
            ("turn-2", TurnOrigin.HARNESS, "unknown"),
        ]
        # The later cycle, with the turn over, sends neither message again.
        assert fake.requested_keys == [queued_key, steer_key]
        assert host.wire.ack_calls == 2


@pytest.mark.parametrize("steer_race", ["ended", "replaced"])
async def test_refused_steer_is_sent_once_after_its_turn_ends_or_changes(
    tmp_path: Path, steer_race: Literal["ended", "replaced"]
) -> None:
    host, fake = host_fixture(tmp_path), FakeDaemon(steer_race=steer_race)
    async with host.client, daemon_socket(fake) as socket:
        binding = host.bind()
        _ = await fake.start("DESKTOP-HUMAN-1")
        inbox = host.inbox("BRIDGE-STEER-1", InboxDelivery.STEER)
        sender = host.sender(binding, socket)
        async with _driver(sender) as driver:
            await sender.cycle(driver)
            assert [
                (item.inbox_id, item.delivery_mode) for item in (await sender.bridge.pull(0)).items
            ] == [(inbox, InboxDelivery.STEER)]
            assert not fake.requested_keys and not host.acks()
            # The turn changes under only the first attempt.
            fake.steer_race = "none"
            await sender.cycle(driver)
            await sender.cycle(driver)
            assert not (await sender.bridge.pull(0)).items
        (key,) = fake.requested_keys
        assert host.acks() == [(inbox, "codex", key)]
        assert host.wire.ack_calls == 1
        retry = ("turn/start", None) if steer_race == "ended" else ("turn/steer", "turn-2")
        assert [
            (method, params.get("expectedTurnId"))
            for method, params in fake.calls
            if method in {"turn/start", "turn/steer"}
        ] == [("turn/steer", "turn-1"), retry]
        item_id = "item-1" if steer_race == "ended" else "item-2"
        assert "BRIDGE-STEER-1" in _assert_reconciled_user(host, binding, inbox, "turn-2", item_id)


async def test_disconnect_replays_only_tail_and_dropped_host_ack_is_idempotent(
    tmp_path: Path,
) -> None:
    host, fake = host_fixture(tmp_path), FakeDaemon(auto_finish=False)
    async with host.client, daemon_socket(fake) as socket:
        _ = await fake.start("Before consent")
        await fake.finish("Before consent reply")
        _ = await fake.start("Tail anchor")
        await fake.finish("Tail anchor reply")
        binding = host.bind()
        sender = host.sender(binding, socket)
        inbox = host.inbox("BRIDGE-START-1")
        async with _driver(sender) as driver:
            host.wire.drop_ack = True
            with pytest.raises(httpx.ReadError, match="Dropped committed ACK"):
                await sender.cycle(driver)
            _ = await asyncio.gather(*(client.close() for client in fake.subscribers))
        # Simulate a persisted history item that lost its key after its live echo.
        as_object(fake.items()[0])["clientId"] = None
        await fake.finish("Bridge completed offline")
        _ = await fake.start("DESKTOP-OFFLINE-1")
        await fake.finish("Desktop completed offline")
        sender = host.sender(binding, socket)
        async with _driver(sender) as driver:
            await sender.cycle(driver)
        rows = host.projections(binding)
        assert len(rows) == 5 and {row.provider_turn_id for row in rows} == {
            "turn-2",
            "turn-3",
            "turn-4",
        }
        assert any(row.item.payload == "DESKTOP-OFFLINE-1" for row in rows)
        assert all(
            (row.provider_turn_id, row.item.kind) != ("turn-3", "user_message") for row in rows
        )
        _ = _assert_reconciled_user(host, binding, inbox, "turn-3", "item-1")
        assert _wire_user_sources(host) == [
            ("turn-2", "native"),
            ("turn-3", "bridge"),
            ("turn-4", "native"),
        ]
        (key,) = fake.requested_keys
        assert host.acks() == [(inbox, "codex", key)]
        assert host.wire.ack_calls == 1
        assert [
            params["cursor"]
            for method, params in fake.calls
            if method == "thread/turns/list" and params["sortDirection"] == "asc"
        ] == ["previous:1"]
        starts = [event.turn_id for event in _arp(host) if isinstance(event, TurnStarted)]
        completed = [event.turn_id for event in _arp(host) if isinstance(event, TurnCompleted)]
        assert sorted(starts) == sorted(completed) == ["turn-2", "turn-3", "turn-4"]


@pytest.mark.parametrize("has_key", [True, False])
async def test_uncertain_admission_requires_exact_history_key(
    tmp_path: Path, has_key: bool
) -> None:
    host, fake = host_fixture(tmp_path), FakeDaemon(drop_reply=True, omit_key=not has_key)
    async with host.client, daemon_socket(fake) as socket:
        binding = host.bind()
        sender = host.sender(binding, socket)
        inbox = host.inbox("BRIDGE-START-1")
        async with _driver(sender) as driver:
            with pytest.raises(TransportClosedError, match="admission is uncertain"):
                await sender.cycle(driver)
        sender = host.sender(binding, socket)
        async with _driver(sender) as driver:
            await sender.cycle(driver)
            await sender.cycle(driver)
            pending = (await sender.bridge.pull(0)).items
        (key,) = fake.requested_keys
        assert host.acks() == ([(inbox, "codex", key)] if has_key else [])
        assert [item.inbox_id for item in pending] == ([] if has_key else [inbox])
        assert host.wire.ack_calls == int(has_key)


async def test_revoke_unsubscribes_and_drops_cross_thread_events(tmp_path: Path) -> None:
    host, fake = host_fixture(tmp_path), FakeDaemon()
    async with host.client, daemon_socket(fake) as socket:
        binding = host.bind()
        sender = host.sender(binding, socket)
        async with asyncio.TaskGroup() as tasks:
            running = tasks.create_task(sender.run())
            async with asyncio.timeout(4):
                while not host.wire.events:
                    await asyncio.sleep(0.01)
                _ = await fake.start("Visible Desktop input")
                while not host.projections(binding):
                    await asyncio.sleep(0.01)
            await fake.notify(
                "item/completed",
                {
                    "turnId": fake.active,
                    "item": {"id": "foreign", "type": "agentMessage", "text": "private"},
                },
                thread="other-thread",
            )
            await host.revoke(binding)
            await fake.finish("Desktop completed after revoke")
            await asyncio.wait_for(running, 4)
        assert ("thread/unsubscribe", {"threadId": THREAD}) in fake.calls
        assert not fake.subscribers
        with pytest.raises(httpx.HTTPStatusError, match="403"):
            _ = await sender.bridge.pull(0)
        _ = await fake.start("Desktop after revoke")
        await fake.finish("Still usable")
        assert [row.item.payload for row in host.projections(binding)] == ["Visible Desktop input"]
