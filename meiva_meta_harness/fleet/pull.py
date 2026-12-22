"""Collect one request's peer snapshots within a shared deadline."""

import asyncio
import logging
from collections.abc import Callable
from typing import Protocol

from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.host.net.peer_exchange import PeerHTTPStatusError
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


async def pull[Snapshot: PeerSnapshot](
    exchange: AgentMessagePeerExchange | None,
    nodes: frozenset[str],
    path: str,
    request: bytes,
    decode: Callable[[bytes], Snapshot],
    *,
    limit: int,
    timeout: float = PULL_TIMEOUT_S,
    log_level: int = logging.WARNING,
) -> PeerRead[Snapshot]:
    """`log_lost=False` is for a caller that reports lost peers itself, such as a periodic one."""
    replies: dict[str, Snapshot] = {}
    if exchange is None:
        return PeerRead(replies, tuple(sorted(nodes)))

    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = started + timeout
    waiting = set(nodes)

    def lost(node: str, reason: str) -> None:
        elapsed = loop.time() - started
        _log.log(log_level, "Peer %s read %s failed after %.2fs: %s", node, path, elapsed, reason)

    async def read(node: str) -> None:
        try:
            raw = await exchange.post_peer(node, path, request, limit=limit, timeout_s=timeout)
            reply = await asyncio.to_thread(decode, raw)
        except (OSError, ValueError) as error:
            lost(node, _reason(error))
        else:
            if reply.node != node:
                lost(node, "returned a different Host identity")
            elif loop.time() < deadline:
                replies[node] = reply
            else:
                lost(node, "deadline exceeded")
        waiting.discard(node)

    try:
        async with asyncio.timeout_at(deadline), asyncio.TaskGroup() as tasks:
            for node in sorted(nodes):
                _ = tasks.create_task(read(node))
    except TimeoutError:
        for node in sorted(waiting):
            lost(node, "deadline exceeded")

    return PeerRead(
        {node: replies[node] for node in sorted(replies)},
        tuple(sorted(nodes - replies.keys())),
    )
