"""On-demand live status for an attached Antigravity home."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import httpx

from base.agents.inbox.host_write import NotCurrentHostError
from base.api_contracts.live_chat import AttachedRunStatus
from base.lm.harness.antigravity.rpc import (
    AntigravityServer,
    antigravity_server_from_environment,
    discover_antigravity_server,
    read_trajectory,
)
from base.lm.harness.antigravity.trajectory import AgyInterfaceError, RunStatus, Trajectory
from services.agent_runner.agent_host.invocation.host_local import (
    ClientBinding,
    HostLocalWrites,
    HostScopeCheck,
    client_owned_home,
    read_client_binding,
)

_log = logging.getLogger(__name__)
_RUN_STATUS_TIMEOUT_S = 8.0
_RUN_STATUS_MAX_BYTES = 32 * 1024 * 1024
_RUNNING_STATUS: dict[RunStatus, bool] = {RunStatus.RUNNING: True, RunStatus.IDLE: False}
type ProviderRunStatus = Callable[[str], Awaitable[AttachedRunStatus]]


def _run_status(trajectory: Trajectory) -> AttachedRunStatus:
    try:
        active = _RUNNING_STATUS[trajectory.status]
    except KeyError:
        raise ValueError(f"Unknown Antigravity run status: {trajectory.status!r}") from None
    return "running" if active or trajectory.has_live_steps() else "idle"


@dataclass(slots=True)
class AgyProviderStatus:
    """One bounded GetCascadeTrajectory read against the local Antigravity app."""

    home_dir: Path
    environ: Mapping[str, str]
    timeout_s: float = _RUN_STATUS_TIMEOUT_S
    server: AntigravityServer | None = None
    http_client: httpx.AsyncClient | None = None

    async def __call__(self, cascade_id: str) -> AttachedRunStatus:
        try:
            async with asyncio.timeout(self.timeout_s):
                server = self.server or antigravity_server_from_environment(self.environ)
                if server is None:
                    server = await asyncio.to_thread(
                        discover_antigravity_server,
                        timeout=self.timeout_s,
                        home_dir=self.home_dir,
                    )
                trajectory = await read_trajectory(
                    server,
                    cascade_id,
                    timeout=self.timeout_s,
                    client=self.http_client,
                    max_bytes=_RUN_STATUS_MAX_BYTES,
                )
        except AgyInterfaceError:
            raise
        except (OSError, RuntimeError, TimeoutError, ValueError, httpx.HTTPError) as error:
            _log.debug("Attached Antigravity status unavailable (%s)", type(error).__name__)
            return "unavailable"
        return _run_status(trajectory)


@dataclass(slots=True)
class AttachedRunStatusReader:
    """Map an attached ordinary home's binding to one on-demand provider read."""

    writes: HostLocalWrites
    read_provider: ProviderRunStatus | None = None

    def _binding(
        self, agent: UUID, authorize: HostScopeCheck | None = None
    ) -> tuple[ClientBinding | None, bool]:
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            return read_client_binding(conn), client_owned_home(conn)

    async def _provider(self, binding: ClientBinding) -> AttachedRunStatus:
        if self.read_provider is None:
            return "unavailable"
        return await self.read_provider(binding.cascade_id)

    async def read_if_attached(
        self, agent: UUID, authorize: HostScopeCheck | None = None
    ) -> AttachedRunStatus | None:
        binding, client_owned = await asyncio.to_thread(self._binding, agent, authorize)
        if binding is None:
            return "unavailable" if client_owned else None
        return await self._provider(binding)

    async def read_current(self, agent: UUID, binding_id: str) -> AttachedRunStatus:
        try:
            binding, _client_owned = await asyncio.to_thread(self._binding, agent)
        except (NotCurrentHostError, OSError, sqlite3.Error, ValueError):
            return "unavailable"
        if binding is None or binding.binding_id != binding_id:
            return "unavailable"
        return await self._provider(binding)
