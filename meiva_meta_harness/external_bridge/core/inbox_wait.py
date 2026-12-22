"""Block until a claimed session has unread Inbox messages."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from uuid import UUID

import httpx

from .bridge_client import BridgeClient, BridgeHost

_log = logging.getLogger(__name__)
_RETRY_S = 3.0


class NotClaimedError(ValueError):
    """The Agent has no claimed session on this Host."""


async def _unread(host: BridgeHost, agent: UUID) -> int:
    for binding in await host.bindings():
        if binding.agent_uuid == agent:
            break
    else:
        raise NotClaimedError(f"Agent {agent} is not claimed by a session on this machine")
    async with aclosing(BridgeClient(host, binding).hints()) as hints:
        async for hint in hints:
            if hint.unread:
                return hint.unread
    return 0


async def wait_for_inbox(
    host: BridgeHost, agent: UUID, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
) -> int:
    """The number of unread messages, once there are any; Host restarts are waited out."""
    while True:
        try:
            if unread := await _unread(host, agent):
                return unread
        except httpx.TransportError as error:
            _log.debug("Meiva Host is unavailable (%s); waiting", error)
        except httpx.HTTPStatusError as error:
            if not error.response.is_server_error:
                raise
        await sleep(_RETRY_S)
