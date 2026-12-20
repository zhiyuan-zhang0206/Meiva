"""Collect one request's peer snapshots within a shared deadline."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange

PULL_TIMEOUT_S = 1.5
_log = logging.getLogger(__name__)


class PeerSnapshot(Protocol):
    @property
    def node(self) -> str: ...


@dataclass(frozen=True, slots=True)
class PeerRead[Snapshot]:
    replies: dict[str, Snapshot]
    unavailable_hosts: tuple[str, ...]


async def pull[Snapshot: PeerSnapshot](
    exchange: AgentMessagePeerExchange | None,
    nodes: frozenset[str],
    path: str,
    request: bytes,
    decode: Callable[[bytes], Snapshot],
    *,
    limit: int,
    timeout: float = PULL_TIMEOUT_S,
) -> PeerRead[Snapshot]:
    replies: dict[str, Snapshot] = {}
    if exchange is None:
        return PeerRead(replies, tuple(sorted(nodes)))

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    async def read(node: str) -> None:
        try:
            raw = await exchange.post_peer(node, path, request, limit=limit)
            reply = await asyncio.to_thread(decode, raw)
        except (OSError, ValueError) as error:
            _log.debug("Peer %s read %s failed: %s", node, path, type(error).__name__)
            return
        if reply.node != node:
            _log.debug("Peer %s read %s returned a different Host identity", node, path)
        elif loop.time() < deadline:
            replies[node] = reply

    try:
        async with asyncio.timeout_at(deadline), asyncio.TaskGroup() as tasks:
            for node in sorted(nodes):
                _ = tasks.create_task(read(node))
    except TimeoutError:
        _log.debug("Peer read %s reached its deadline", path)

    return PeerRead(
        {node: replies[node] for node in sorted(replies)},
        tuple(sorted(nodes - replies.keys())),
    )
