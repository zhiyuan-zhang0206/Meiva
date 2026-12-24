"""Requests to other Hosts that are cancelled leave no connection behind."""

import asyncio
import contextlib
import itertools
from contextlib import AsyncExitStack

import httpx

from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.ask import find_owner
from meiva_meta_harness.host.net.peer_exchange import PeerHTTPStatusError, peer_client


async def test_cancelled_asks_leave_no_connection_open() -> None:
    # Answers that arrive at different moments put the cancel of the slower asks everywhere.
    delays = itertools.cycle(millis / 1000 for millis in (0, 3, 1, 4, 0, 2, 5, 1, 0, 3, 2))
    open_connections: set[asyncio.StreamWriter] = set()

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        open_connections.add(writer)
        with contextlib.suppress(OSError, asyncio.IncompleteReadError):
            head = await reader.readuntil(b"\r\n\r\n")
            _ = await reader.readexactly(2)
            await asyncio.sleep(next(delays))
            status = b"200 OK" if b"/owner" in head else b"404 Not Found"
            writer.write(
                b"HTTP/1.1 " + status + b"\r\nContent-Length: 2\r\nConnection: close\r\n\r\nhi"
            )
            _ = await reader.read()  # until the asking side closes
        open_connections.discard(writer)
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    base = httpx.URL(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
    async with server, peer_client(5) as client:
        exchange = AgentMessagePeerExchange(client, lambda _node: base)

        async def by_reply(host: str) -> bytes | None:
            try:
                return await exchange.post_peer(host, f"/{host}", b"{}", limit=100)
            except PeerHTTPStatusError:
                return None

        async def by_stream(host: str) -> AsyncExitStack | None:
            try:
                async with AsyncExitStack() as stack:
                    _ = await stack.enter_async_context(
                        await exchange.stream_peer(host, f"/{host}", b"{}")
                    )
                    return stack.pop_all()
            except PeerHTTPStatusError:
                return None

        async def close(held: AsyncExitStack) -> None:
            await held.aclose()

        hosts = ("owner", "b", "c", "d")
        for _ in range(300):
            assert await find_owner(hosts, by_reply) == b"hi"
            held = await find_owner(hosts, by_stream, discard=close)
            assert held is not None
            await held.aclose()

        async with asyncio.timeout(5):
            while open_connections:
                await asyncio.sleep(0.01)
