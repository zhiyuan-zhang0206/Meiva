"""Balances are read when a page asks: by any Host logged into the account, and only then."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx

from base.api_contracts.host.status import SubscriptionProvider
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.host_status import (
    BalanceOffer,
    HostStatusService,
    PeerBalances,
)
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.host_status import HostStatusPeer

_NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)
_OFFER = BalanceOffer(provider="codex", account="id-shared")


async def _until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_a_host_that_cannot_be_reached_hands_the_probe_to_the_next(tmp_path: Path) -> None:
    probes: list[str] = []
    holders = frozenset({"one", "two"})

    def handle(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if request.url.path.endswith("refresh-peer"):
            probes.append(host)
            if len(probes) == 1:
                raise httpx.ConnectError("unreachable", request=request)
            return httpx.Response(200, json={})
        reply = PeerBalances(
            node=host, observed_at=_NOW, entries=(), offers=(_OFFER,), unavailable_hosts=()
        )
        return httpx.Response(200, content=reply.model_dump_json())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        exchange = AgentMessagePeerExchange(client, lambda host: httpx.URL(f"http://{host}"))
        peer = HostStatusPeer("here", holders, exchange, lambda: _NOW)
        status = HostStatusService("here", holders, lambda: _NOW, peer)
        stop = asyncio.Event()
        async with asyncio.TaskGroup() as tasks:
            _ = tasks.create_task(status.run(stop))
            assert (await status.read_balances())[0] == 200
            await _until(lambda: len(probes) == 2)
            stop.set()

    assert sorted(probes) == ["one", "two"]


def _recording_refresh(
    calls: list[SubscriptionProvider],
) -> Callable[[SubscriptionProvider], Awaitable[bool]]:
    async def refresh(provider: SubscriptionProvider) -> bool:
        calls.append(provider)
        return True

    return refresh


async def test_nothing_is_probed_while_no_page_is_read() -> None:
    calls: list[SubscriptionProvider] = []
    async with httpx.AsyncClient() as client:
        exchange = AgentMessagePeerExchange(client, lambda _host: httpx.URL("http://peer"))
        peer = HostStatusPeer(
            "here",
            frozenset(),
            exchange,
            lambda: _NOW,
            local_offers=lambda: (_OFFER,),
            local_refresh=_recording_refresh(calls),
        )
        status = HostStatusService(
            "here",
            frozenset({"here"}),
            lambda: _NOW,
            peer,
            local_offers=lambda: (_OFFER,),
            local_refresh=_recording_refresh(calls),
        )
        stop = asyncio.Event()
        async with asyncio.TaskGroup() as tasks:
            _ = tasks.create_task(status.run(stop))
            # Another Host listing this one's accounts is not a probe either.
            assert (await peer.receive_balances(b"{}"))[0] == 200
            await asyncio.sleep(0.05)
            stop.set()

    assert calls == []


async def test_one_account_is_probed_once_while_a_probe_is_in_flight() -> None:
    calls: list[SubscriptionProvider] = []
    release = asyncio.Event()

    async def refresh(provider: SubscriptionProvider) -> bool:
        calls.append(provider)
        _ = await release.wait()
        return True

    status = HostStatusService(
        "here",
        frozenset({"here"}),
        lambda: _NOW,
        None,
        local_offers=lambda: (_OFFER,),
        local_refresh=refresh,
    )
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(status.run(stop))
        assert (await status.read_balances())[0] == 200
        await _until(lambda: bool(calls))
        assert (await status.read_balances())[0] == 200
        await asyncio.sleep(0.05)
        release.set()
        stop.set()

    assert calls == ["codex"]
