"""The four ways one Host asks others. The function's name is the kind of the operation.

`ask_all` gathers what each Host has, `require_all` needs every one of them, `ask_owner` sends to
the Host an Agent or thing belongs to (`find_owner` finds it), and `ask_any` takes whichever Host
answers. Only this module and the exchange call `post_peer`.
"""

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

import httpx

from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    SilentHostsError,
)
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.host.net.peer_exchange import PeerHTTPStatusError, classified_send
from meiva_meta_harness.host.net.read_snapshot import SNAPSHOT_TIMEOUT_S, PeerRead

PULL_TIMEOUT_S = SNAPSHOT_TIMEOUT_S
_log = logging.getLogger(__name__)


class PeerSnapshot(Protocol):
    @property
    def node(self) -> str: ...


def _reason(error: Exception) -> str:
    """Name a failure by its types only: a message can carry a URL or a peer's reply body."""
    name = type(error).__name__
    if isinstance(error, PeerHTTPStatusError):
        return f"{name} {error.status}"
    cause = error.__cause__
    return name if cause is None else f"{name} ({type(cause).__name__})"


async def ask_all[Snapshot: PeerSnapshot](
    exchange: AgentMessagePeerExchange | None,
    hosts: frozenset[str],
    path: str,
    request: bytes,
    decode: Callable[[bytes], Snapshot],
    *,
    limit: int,
    timeout: float = PULL_TIMEOUT_S,
    log_level: int = logging.WARNING,
) -> PeerRead[Snapshot]:
    """Ask every Host and keep what arrives in time; the others are named, not waited for.

    A periodic caller that reports lost Hosts itself passes `log_level=logging.DEBUG`."""
    replies: dict[str, Snapshot] = {}
    if exchange is None:
        return PeerRead(replies, tuple(sorted(hosts)))

    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = started + timeout
    waiting = set(hosts)

    def lost(host: str, reason: str) -> None:
        elapsed = loop.time() - started
        _log.log(log_level, "Peer %s read %s failed after %.2fs: %s", host, path, elapsed, reason)

    async def read(host: str) -> None:
        try:
            raw = await exchange.post_peer(host, path, request, limit=limit, timeout_s=timeout)
            reply = await asyncio.to_thread(decode, raw)
        except (OSError, ValueError) as error:
            lost(host, _reason(error))
        else:
            if reply.node != host:
                lost(host, "returned a different Host identity")
            elif loop.time() < deadline:
                replies[host] = reply
            else:
                lost(host, "deadline exceeded")
        waiting.discard(host)

    try:
        async with asyncio.timeout_at(deadline), asyncio.TaskGroup() as tasks:
            for host in sorted(hosts):
                _ = tasks.create_task(read(host))
    except TimeoutError:
        for host in sorted(waiting):
            lost(host, "deadline exceeded")

    return PeerRead(
        {host: replies[host] for host in sorted(replies)},
        tuple(sorted(hosts - replies.keys())),
    )


async def require_all[Snapshot: PeerSnapshot](
    exchange: AgentMessagePeerExchange | None,
    hosts: frozenset[str],
    path: str,
    request: bytes,
    decode: Callable[[bytes], Snapshot],
    *,
    limit: int,
    timeout: float = PULL_TIMEOUT_S,
    log_level: int = logging.WARNING,
) -> list[Snapshot]:
    """Every Host's reply; `SilentHostsError` names those that did not give one."""
    read = await ask_all(
        exchange, hosts, path, request, decode, limit=limit, timeout=timeout, log_level=log_level
    )
    if read.unavailable_hosts:
        raise SilentHostsError(read.unavailable_hosts)
    return list(read.replies.values())


async def ask_owner(
    exchange: AgentMessagePeerExchange,
    host: str,
    path: str,
    request: bytes,
    *,
    limit: int,
    timeout: float = PULL_TIMEOUT_S,
    total: bool = True,
) -> bytes:
    """Send once to the one Host that owns the thing; a failure is one of the three of
    `classified_send`. `timeout` bounds the whole exchange, or with `total` false each wait for
    a byte."""
    with classified_send():
        async with asyncio.timeout(timeout if total else None):
            return await exchange.post_peer(host, path, request, limit=limit, timeout_s=timeout)


async def stream_owner(
    exchange: AgentMessagePeerExchange, host: str, path: str, request: bytes
) -> AbstractAsyncContextManager[httpx.Response]:
    """As `ask_owner`, for a reply that is read while it arrives; only silence ends the wait."""
    return await exchange.stream_peer(host, path, request)


async def find_owner[Claim](
    hosts: Iterable[str],
    claim: Callable[[str], Coroutine[object, object, Claim | None]],
    *,
    discard: Callable[[Claim], Awaitable[object]] | None = None,
) -> Claim | None:
    """The first claim any Host makes; the others are not waited for.

    `claim` returns None for a Host that answers it does not own the thing, and raises `OSError`
    or `ValueError` when the Host gives no answer. None means every Host answered and none owns
    it: a Host that gave no answer raises `SilentHostsError` instead. `discard` closes a claim
    that lost the race."""
    asks = {asyncio.create_task(claim(host)): host for host in hosts}
    pending = set(asks)
    chosen: asyncio.Task[Claim | None] | None = None
    silent: list[str] = []
    try:
        while pending and chosen is None:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for ask in done:
                try:
                    found = ask.result()
                except (OSError, ValueError) as error:
                    silent.append(asks[ask])
                    _log.debug("Host %s gave no claim: %s", asks[ask], _reason(error))
                else:
                    if found is not None and chosen is None:
                        chosen = ask
    finally:
        await _drop_claims([ask for ask in asks if ask is not chosen], discard)
    if chosen is not None:
        return chosen.result()
    if silent:
        raise SilentHostsError(tuple(sorted(silent)))
    return None


async def _drop_claims[Claim](
    asks: list[asyncio.Task[Claim | None]],
    discard: Callable[[Claim], Awaitable[object]] | None,
) -> None:
    for ask in asks:
        _ = ask.cancel()
    for answer in await asyncio.gather(*asks, return_exceptions=True):
        if discard is not None and answer is not None and not isinstance(answer, BaseException):
            _ = await discard(answer)


async def ask_any[Reply](
    hosts: frozenset[str], ask: Callable[[str], Awaitable[Reply]], *, rng: random.Random
) -> Reply:
    """The reply of the first Host that gives one, asked one at a time in an order `rng` draws.

    For what any of them can do; `SilentHostsError` when none answers."""
    for host in rng.sample(sorted(hosts), len(hosts)):
        try:
            return await ask(host)
        except (OSError, ValueError) as error:
            _log.warning("Host %s gave no answer, asking another: %s", host, _reason(error))
    raise SilentHostsError(tuple(sorted(hosts)))
