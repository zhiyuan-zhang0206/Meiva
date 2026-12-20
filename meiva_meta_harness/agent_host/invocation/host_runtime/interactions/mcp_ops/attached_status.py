"""On-demand live status for an attached Antigravity home."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import httpx

from base.api_contracts.harness.values import AttachedRunStatus
from meiva_meta_harness.agent_host.invocation.host_local import (
    ClientBinding,
    HostLocalWrites,
    HostScopeCheck,
    read_client_binding,
    record_free_home,
)
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.harness.antigravity.rpc import (
    AntigravityServer,
    antigravity_server_from_environment,
    discover_antigravity_server,
    read_trajectory,
)
from meiva_meta_harness.harness.antigravity.trajectory import (
    AgyInterfaceError,
    UnknownRunStatusError,
)

_log = logging.getLogger(__name__)
_RUN_STATUS_TIMEOUT_S = 3.0
_RUN_STATUS_MAX_BYTES = 32 * 1024 * 1024
type ProviderRunStatus = Callable[[str], Awaitable[AttachedRunStatus]]


@dataclass(slots=True)
class AgyProviderStatus:
    """One bounded GetCascadeTrajectory read against the local Antigravity app."""

    home_dir: Path
    environ: Mapping[str, str]
    timeout_s: float = _RUN_STATUS_TIMEOUT_S
    max_bytes: int = _RUN_STATUS_MAX_BYTES
    server: AntigravityServer | None = None
    http_client: httpx.AsyncClient | None = None
    _cached_server: AntigravityServer | None = field(default=None, init=False)
    _discovery: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def _resolve_server(self) -> AntigravityServer:
        if self.server is not None:
            return self.server
        configured = antigravity_server_from_environment(self.environ)
        if configured is not None:
            return configured
        async with self._discovery:
            if self._cached_server is None:
                self._cached_server = await asyncio.to_thread(
                    discover_antigravity_server,
                    timeout=self.timeout_s,
                    home_dir=self.home_dir,
                )
            return self._cached_server

    async def _forget_server(self, target: AntigravityServer) -> None:
        if self.server is not None:
            return
        async with self._discovery:
            if self._cached_server == target:
                self._cached_server = None

    async def __call__(self, cascade_id: str) -> AttachedRunStatus:
        target: AntigravityServer | None = None
        try:
            async with asyncio.timeout(self.timeout_s):
                target = await self._resolve_server()
                trajectory = await read_trajectory(
                    target,
                    cascade_id,
                    timeout=self.timeout_s,
                    client=self.http_client,
                    max_bytes=self.max_bytes,
                )
        except UnknownRunStatusError:
            raise
        except AgyInterfaceError as error:
            _log.debug("Attached Antigravity status unavailable (%s)", type(error).__name__)
            return "unavailable"
        except (OSError, RuntimeError, TimeoutError, ValueError, httpx.HTTPError) as error:
            if (
                target is not None
                and not isinstance(error, TimeoutError)
                and not isinstance(error, AgyInterfaceError)
            ):
                await self._forget_server(target)
            _log.debug("Attached Antigravity status unavailable (%s)", type(error).__name__)
            return "unavailable"
        return "running" if trajectory.is_live() else "idle"


@dataclass(slots=True)
class AttachedRunStatusReader:
    """Map an attached ordinary home's binding to one on-demand provider read."""

    writes: HostLocalWrites
    read_provider: ProviderRunStatus

    def _binding(
        self, agent: UUID, authorize: HostScopeCheck | None = None
    ) -> tuple[ClientBinding | None, bool]:
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            binding = read_client_binding(conn)
            return binding, binding is not None or record_free_home(conn)

    async def _provider(self, binding: ClientBinding) -> AttachedRunStatus:
        return await self.read_provider(binding.cascade_id)

    async def read_if_attached(
        self, agent: UUID, authorize: HostScopeCheck | None = None
    ) -> AttachedRunStatus | None:
        try:
            binding, client_owned = await asyncio.to_thread(self._binding, agent, authorize)
        except PermissionError:
            raise
        except (NotCurrentHostError, OSError, sqlite3.Error, ValueError):
            return "unavailable"
        if binding is None:
            return "unavailable" if client_owned else None
        return await self._provider(binding)

    async def read_current(self, agent: UUID, binding_id: str) -> AttachedRunStatus:
        try:
            binding, _client_owned = await asyncio.to_thread(self._binding, agent)
        except PermissionError:
            raise
        except (NotCurrentHostError, OSError, sqlite3.Error, ValueError):
            return "unavailable"
        if binding is None or binding.binding_id != binding_id:
            return "unavailable"
        return await self._provider(binding)
