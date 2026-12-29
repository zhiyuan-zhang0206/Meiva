"""A slow name server or a hostile receiver delays its own webhook, not the rest of the Host."""

from __future__ import annotations

import asyncio
import gzip
import json
import threading
from collections.abc import AsyncGenerator, Callable, Coroutine, Sequence
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.host.capabilities.agent.self_capability import INBOX_MESSAGE_EVENT_TYPE
from base.db.sqlite.schema import SchemaVersionError
from mmhr.browser_http.external_mcp import (
    CallbackEndpointError,
    EventHub,
    SubscriptionTarget,
)

from ._fakes import OBJ, fixture_agent_uuid, init_session, make_unit_app, resolve_public

_SECRET = "whsec_" + "QUFB" * 10
_AGENT = fixture_agent_uuid(1)
_PAYLOAD: dict[str, object] = {
    "inbox_id": 1,
    "agent_uuid": _AGENT,
    "agent_alias": 1,
    "from_principal": "user",
    "from_alias": None,
    "content": "hello",
    "created_at": "2026-12-15T12:00:00Z",
    "delivery": "steer",
}


def _hub(
    client: httpx.AsyncClient | None = None,
    resolve_host: Callable[[str], Sequence[str]] = lambda _name: ("127.0.0.1",),
) -> EventHub:
    return EventHub(
        clock=lambda: datetime(2026, 12, 15, 12, 0, tzinfo=UTC),
        http_client=client,
        allow_loopback_webhooks=True,
        resolve_host=resolve_host,
        retry_base_s=0,
        mint_secret=lambda: "fixture-minted",
    )


async def _verify(hub: EventHub, url: str) -> None:
    await hub.verify_webhook_endpoint(
        principal="fixture-client", url=url, secret=_SECRET, subscription_id="sub"
    )


async def _publish(hub: EventHub, url: str) -> None:
    target = SubscriptionTarget("sub", _AGENT, (), "webhook", url, _SECRET)
    _ = await hub.publish(INBOX_MESSAGE_EVENT_TYPE, _AGENT, _PAYLOAD, (target,))


@asynccontextmanager
async def _receiver(chunk: bytes, pause_s: float) -> AsyncGenerator[tuple[str, list[int]]]:
    """Answers every request with 200 and `chunk` again and again until the Host hangs up."""
    requests: list[int] = []

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        requests.append(1)
        with suppress(ConnectionError, asyncio.IncompleteReadError):
            _ = await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n")
            while True:
                writer.write(chunk)
                await writer.drain()
                await asyncio.sleep(pause_s)
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    try:
        _, port = TypeAdapter(tuple[str, int]).validate_python(server.sockets[0].getsockname())
        yield f"http://localhost:{port}/hook", requests
    finally:
        server.close()


@pytest.mark.parametrize("act", [_verify, _publish])
async def test_a_slow_name_server_does_not_stop_the_event_loop(
    act: Callable[[EventHub, str], Coroutine[None, None, None]],
) -> None:
    asked, answered = threading.Event(), threading.Event()

    def resolve(_name: str) -> tuple[str, ...]:
        asked.set()
        # On the event loop nothing could end this wait early.
        assert answered.wait(timeout=2), "the event loop waited for the name server"
        return ("127.0.0.1",)

    def receive(request: httpx.Request) -> httpx.Response:
        challenge = OBJ.validate_json(request.content).get("challenge")
        return httpx.Response(200, json={"challenge": challenge})

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        hub = _hub(client, resolve)
        running = asyncio.create_task(act(hub, "https://hooks.example.test/cb"))
        while not asked.is_set():
            await asyncio.sleep(0)
        answered.set()
        await running


async def test_an_endless_reply_ends_the_verification() -> None:
    async with _receiver(b"x" * 65536, 0) as (url, _requests):
        with pytest.raises(CallbackEndpointError, match="not valid JSON"):
            await asyncio.wait_for(_verify(_hub(), url), timeout=5)


async def test_a_dripping_reply_ends_at_the_deadline() -> None:
    hub = _hub()
    hub.exchange_s = 0.3
    async with _receiver(b" ", 0.02) as (url, _requests):
        with pytest.raises(CallbackEndpointError) as failure:
            await asyncio.wait_for(_verify(hub, url), timeout=5)
    assert failure.value.reason == "timeout"


async def test_a_delivery_is_over_with_the_status_line() -> None:
    async with _receiver(b"x" * 65536, 0) as (url, requests):
        await asyncio.wait_for(_publish(_hub(), url), timeout=5)
    assert requests == [1]


@pytest.mark.parametrize(
    "content",
    [b"[" * 60_000, json.dumps({"challenge": "\u00e9"}).encode()],
    ids=["nested-too-deep", "not-ascii"],
)
async def test_an_unusable_challenge_reply_is_a_failed_challenge(content: bytes) -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, content=content))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(CallbackEndpointError) as failure:
            await _verify(_hub(client), "https://hooks.example.test/cb")
    assert failure.value.reason == "challenge_failed"


async def test_a_packed_reply_is_not_unpacked() -> None:
    asked: list[str] = []

    def receive(request: httpx.Request) -> httpx.Response:
        asked.append(request.headers["accept-encoding"])
        packed = gzip.compress(request.content)
        return httpx.Response(200, content=packed, headers={"Content-Encoding": "gzip"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        with pytest.raises(CallbackEndpointError, match="not valid JSON"):
            await _verify(_hub(client), "https://hooks.example.test/cb")
    assert asked == ["identity"]


async def _event(
    client: httpx.AsyncClient, method: str, url: str, agent: str, headers: dict[str, str]
) -> dict[str, object]:
    delivery = {"mode": "webhook", "url": url, "secret": _SECRET}
    params = {
        "name": "inbox.message_received",
        "arguments": {"agent_uuid": agent},
        "delivery": delivery,
    }
    reply = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers=headers,
    )
    assert reply.status_code == 200
    return OBJ.validate_python(reply.json())


async def test_a_callback_that_no_longer_resolves_can_still_be_unsubscribed() -> None:
    names = {"hooks.example.test"}

    def resolve(name: str) -> tuple[str, ...]:
        if name not in names:
            raise OSError("no such host")
        return resolve_public(name)

    def receive(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"challenge": OBJ.validate_json(request.content)["challenge"]}
        )

    app, _now, backend = make_unit_app(
        webhook_transport=httpx.MockTransport(receive), resolve_host=resolve
    )
    async with httpx.AsyncClient(
        base_url="https://net.ts.net",
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
    ) as client:
        agent = str((await backend.provision_agent("Fixture"))["uuid"])
        headers = await init_session(client, backend.oauth_headers(agent))
        url = "https://hooks.example.test/cb"
        assert "result" in await _event(client, "events/subscribe", url, agent, headers)
        assert len(backend.subs) == 1
        names.clear()
        assert "result" in await _event(client, "events/unsubscribe", url, agent, headers)
        assert backend.subs == []


@pytest.mark.parametrize("port", ["port", "99999"])
async def test_a_malformed_callback_url_is_an_invalid_parameter(port: str) -> None:
    app, _now, backend = make_unit_app()
    async with httpx.AsyncClient(
        base_url="https://net.ts.net",
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
    ) as client:
        agent = str((await backend.provision_agent("Fixture"))["uuid"])
        headers = await init_session(client, backend.oauth_headers(agent))
        url = f"https://hooks.example.test:{port}/cb"
        reply = await _event(client, "events/subscribe", url, agent, headers)
    assert OBJ.validate_python(reply["error"])["code"] == -32602


@asynccontextmanager
async def _worker(hub: EventHub) -> AsyncGenerator[None]:
    stop = asyncio.Event()
    running = asyncio.create_task(hub.run_webhook_worker(stop))
    try:
        yield
    finally:
        stop.set()
        await asyncio.wait_for(running, timeout=5)


def _queue(hub: EventHub, *names: str) -> None:
    targets = tuple(
        SubscriptionTarget(name, _AGENT, (), "webhook", f"https://{name}.example.test/cb", _SECRET)
        for name in names
    )
    _ = hub.queue_webhook_publish(INBOX_MESSAGE_EVENT_TYPE, _AGENT, _PAYLOAD, targets)


async def test_a_receiver_that_hangs_delays_only_its_own_webhooks() -> None:
    hang, arrived = asyncio.Event(), asyncio.Event()
    received: list[str] = []

    async def receive(request: httpx.Request) -> httpx.Response:
        name = request.headers["host"].split(".")[0]
        received.append(name)
        if name == "slow":
            _ = await hang.wait()
        elif received.count("quick") == 2:
            arrived.set()
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        hub = _hub(client)
        async with _worker(hub):
            _queue(hub, "slow", "quick")
            _queue(hub, "slow", "quick")
            try:
                _ = await asyncio.wait_for(arrived.wait(), timeout=2)
                # Its own webhooks stay in order: the second waits for the first.
                assert received.count("slow") == 1
            finally:
                hang.set()


async def test_a_hanging_receiver_does_not_pile_up_webhooks_without_end() -> None:
    hang, started, sorted_out = asyncio.Event(), asyncio.Event(), asyncio.Event()
    slow: list[int] = []

    async def receive(request: httpx.Request) -> httpx.Response:
        if request.headers["host"].startswith("quick"):
            sorted_out.set()
            return httpx.Response(200)
        slow.append(1)
        started.set()
        _ = await hang.wait()
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        hub = _hub(client)
        async with _worker(hub):
            _queue(hub, "slow")
            _ = await asyncio.wait_for(started.wait(), timeout=2)
            for _ in range(150):
                _queue(hub, "slow")
            _queue(hub, "quick")
            try:
                # The worker takes events in order, so by now it has seen every slow one.
                _ = await asyncio.wait_for(sorted_out.wait(), timeout=2)
            finally:
                hang.set()
            async with asyncio.timeout(5):
                while len(slow) < 101:
                    await asyncio.sleep(0.01)
            await asyncio.sleep(0.1)
    # The one under way and the 100 that may wait behind it; the Inbox still holds the others.
    assert len(slow) == 101


@pytest.mark.parametrize("error", [OSError("database is locked"), SchemaVersionError("too new")])
async def test_a_subscription_that_cannot_be_removed_does_not_stop_the_others(
    error: BaseException,
) -> None:
    arrived = asyncio.Event()

    def receive(request: httpx.Request) -> httpx.Response:
        if request.headers["host"].startswith("gone"):
            return httpx.Response(410)
        arrived.set()
        return httpx.Response(200)

    def locked(_subscription_id: str) -> None:
        raise error

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        hub = _hub(client)
        hub.on_gone = locked
        async with _worker(hub):
            _queue(hub, "gone", "quick")
            _ = await asyncio.wait_for(arrived.wait(), timeout=2)


async def test_a_name_server_that_fails_once_does_not_lose_the_webhook() -> None:
    answers: list[tuple[str, ...]] = [(), ("127.0.0.1",)]
    received: list[str] = []

    def resolve(_name: str) -> tuple[str, ...]:
        answer = answers.pop(0)
        if not answer:
            raise OSError("temporary failure in name resolution")
        return answer

    def receive(request: httpx.Request) -> httpx.Response:
        received.append(request.headers["host"])
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        await _publish(_hub(client, resolve), "https://hooks.example.test/cb")
    assert received == ["hooks.example.test"]


async def test_an_address_that_became_private_is_not_tried_again() -> None:
    asked: list[str] = []

    def resolve(name: str) -> tuple[str, ...]:
        asked.append(name)
        return ("10.0.0.1",)

    def receive(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("a private address was contacted")

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        await _publish(_hub(client, resolve), "https://hooks.example.test/cb")
    assert asked == ["hooks.example.test"]
