"""Keep one running task for each session the Host says is claimed."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx

from base.api_contracts.host.transport.external_bridge import BridgeBinding

_log = logging.getLogger(__name__)
_POLL_S = 3.0
_RETRY_S = 15.0

type Sleep = Callable[[float], Awaitable[None]]


async def _serve(
    binding: BridgeBinding, serve: Callable[[BridgeBinding], Awaitable[None]], sleep: Sleep
) -> None:
    while True:
        try:
            await serve(binding)
        except Exception:
            # One session's failure must not stop the others in this process.
            _log.warning(
                "Bridge for %s session %s stopped; retrying in %.0f s",
                binding.provider,
                binding.native_session_id,
                _RETRY_S,
                exc_info=True,
            )
        await sleep(_RETRY_S)


async def follow_bindings(
    bindings: Callable[[], Awaitable[list[BridgeBinding]]],
    serve: Callable[[BridgeBinding], Awaitable[None]],
    *,
    sleep: Sleep = asyncio.sleep,
) -> None:
    """Start a session's task when its binding appears and cancel it when the binding is gone.

    An unreachable Host leaves the running tasks alone: each of them already waits for it. A
    Host that has never started has not written the machine's token file yet.
    """
    running: dict[BridgeBinding, asyncio.Task[None]] = {}
    reachable = True
    async with asyncio.TaskGroup() as tasks:
        while True:
            try:
                current = await bindings()
            except (httpx.HTTPError, FileNotFoundError) as error:
                if reachable:
                    _log.warning("Meiva Host is unavailable (%s); waiting", error)
                reachable = False
                await sleep(_POLL_S)
                continue
            reachable = True
            for gone in running.keys() - set(current):
                _log.info("Session %s is no longer claimed", gone.native_session_id)
                _ = running.pop(gone).cancel()
            for binding in current:
                if binding not in running:
                    _log.info("Serving %s session %s", binding.provider, binding.native_session_id)
                    running[binding] = tasks.create_task(_serve(binding, serve, sleep))
            await sleep(_POLL_S)
