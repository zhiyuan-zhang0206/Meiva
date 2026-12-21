"""Local Antigravity control for the one explicitly selected Cascade."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

from base.api_contracts.harness.values import AttachedRunStatus
from base.lm.harness.antigravity.rpc import (
    AgySubagentInfo,
    AntigravityServer,
    HttpAgyConversationPort,
    read_trajectory,
)
from base.lm.harness.antigravity.trajectory import UnknownRunStatusError

_log = logging.getLogger(__name__)
_STATUS_TIMEOUT = 3.0
_MAX_STATUS_BYTES = 32 * 1024 * 1024


@dataclass(slots=True)
class AntigravitySession:
    cascade: str
    http: httpx.AsyncClient
    connect: Callable[[], Awaitable[AntigravityServer]]
    server: AntigravityServer | None = None
    list_subagents: (
        Callable[[AntigravityServer, str], Awaitable[tuple[AgySubagentInfo, ...]]] | None
    ) = None

    async def _has_active_subagents(self, server: AntigravityServer) -> bool:
        try:
            async with asyncio.timeout(_STATUS_TIMEOUT):
                if self.list_subagents is not None:
                    subagents = await self.list_subagents(server, self.cascade)
                else:
                    port = HttpAgyConversationPort(
                        server=server, http_client=self.http, timeout_s=_STATUS_TIMEOUT
                    )
                    subagents = await port.list_subagents(self.cascade)
        except (OSError, RuntimeError, TimeoutError, ValueError, httpx.HTTPError) as error:
            _log.debug("Antigravity subagent status unavailable (%s)", type(error).__name__)
            return False
        return any(sub.running or sub.active_workers_count > 0 for sub in subagents)

    async def observe(self) -> tuple[AttachedRunStatus, frozenset[str]]:
        try:
            if self.server is None:
                self.server = await self.connect()
            async with asyncio.timeout(_STATUS_TIMEOUT):
                trajectory = await read_trajectory(
                    self.server,
                    self.cascade,
                    timeout=_STATUS_TIMEOUT,
                    client=self.http,
                    max_bytes=_MAX_STATUS_BYTES,
                )
        except UnknownRunStatusError:
            raise
        except (OSError, RuntimeError, TimeoutError, ValueError, httpx.HTTPError) as error:
            self.server = None
            _log.debug("Antigravity status unavailable (%s)", type(error).__name__)
            return "unavailable", frozenset()
        running = trajectory.is_live() or await self._has_active_subagents(self.server)
        status: AttachedRunStatus = "running" if running else "idle"
        return status, frozenset(trajectory.client_message_ids())

    async def send(self, text: str, key: str) -> None:
        if self.server is None:
            raise RuntimeError("Antigravity app endpoint is unavailable")
        port = HttpAgyConversationPort(server=self.server, http_client=self.http, timeout_s=8)
        try:
            _ = await port.send_user_message(self.cascade, text, client_message_id=key)
        except (RuntimeError, httpx.TransportError):
            self.server = None
            raise
