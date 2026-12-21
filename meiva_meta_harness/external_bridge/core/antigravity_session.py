"""Local Antigravity control for the one explicitly selected Cascade."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from base.api_contracts.harness.values import AttachedRunStatus
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.rpc import (
    AgySubagentInfo,
    AntigravityServer,
    HttpAgyConversationPort,
    extract_subagents_from_summaries,
    read_trajectory_steps,
    read_trajectory_summaries,
)
from base.lm.harness.antigravity.trajectory import (
    RunStatus,
    TrajectoryStep,
    UnknownRunStatusError,
    live_step_status,
)

_log = logging.getLogger(__name__)
_STATUS_TIMEOUT = 3.0
_MAX_STATUS_BYTES = 32 * 1024 * 1024
_TAIL_STEP_WINDOW = 100


def _step_count(summary: Mapping[str, object]) -> int:
    raw = summary.get("stepCount", 0)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return 0
    return raw


@dataclass(slots=True)
class AntigravitySession:
    cascade: str
    http: httpx.AsyncClient
    connect: Callable[[], Awaitable[AntigravityServer]]
    server: AntigravityServer | None = None
    list_subagents: (
        Callable[[AntigravityServer, str], Awaitable[tuple[AgySubagentInfo, ...]]] | None
    ) = None
    app_data_dir: Path | None = None
    last_subagents: tuple[AgySubagentInfo, ...] = field(default=(), init=False)

    async def _active_subagents(
        self,
        server: AntigravityServer,
        summaries: Mapping[str, object],
        *,
        skip_rpc: bool,
    ) -> tuple[AgySubagentInfo, ...]:
        if self.list_subagents is None:
            try:
                found = await asyncio.to_thread(
                    extract_subagents_from_summaries,
                    summaries,
                    self.cascade,
                    app_data_dir=self.app_data_dir,
                )
            except (OSError, ValueError) as error:
                _log.debug("Antigravity subagent descriptor read failed (%s)", type(error).__name__)
                found = extract_subagents_from_summaries(summaries, self.cascade)
            return tuple(sub for sub in found if sub.running or sub.active_workers_count > 0)
        if skip_rpc:
            return self.last_subagents
        try:
            async with asyncio.timeout(_STATUS_TIMEOUT):
                subagents = await self.list_subagents(server, self.cascade)
        except (OSError, RuntimeError, TimeoutError, ValueError, httpx.HTTPError) as error:
            _log.debug("Antigravity subagent status unavailable (%s)", type(error).__name__)
            return ()
        return tuple(sub for sub in subagents if sub.running or sub.active_workers_count > 0)

    async def _read_tail_steps(
        self, server: AntigravityServer, step_count: int
    ) -> tuple[TrajectoryStep, ...]:
        if step_count <= 0:
            return ()
        try:
            async with asyncio.timeout(_STATUS_TIMEOUT):
                return await read_trajectory_steps(
                    server,
                    self.cascade,
                    step_offset=max(0, step_count - _TAIL_STEP_WINDOW),
                    timeout=_STATUS_TIMEOUT,
                    client=self.http,
                    max_bytes=_MAX_STATUS_BYTES,
                )
        except (OSError, RuntimeError, TimeoutError, ValueError, httpx.HTTPError) as error:
            _log.debug("Antigravity tail step probe unavailable (%s)", type(error).__name__)
            return ()

    async def observe(self) -> tuple[AttachedRunStatus, frozenset[str]]:
        try:
            if self.server is None:
                self.server = await self.connect()
            server = self.server
            async with asyncio.timeout(_STATUS_TIMEOUT):
                summaries = await read_trajectory_summaries(
                    server,
                    timeout=_STATUS_TIMEOUT,
                    client=self.http,
                    max_bytes=_MAX_STATUS_BYTES,
                )
        except UnknownRunStatusError:
            raise
        except (OSError, RuntimeError, TimeoutError, ValueError, httpx.HTTPError) as error:
            self.server = None
            self.last_subagents = ()
            _log.debug("Antigravity status unavailable (%s)", type(error).__name__)
            return "unavailable", frozenset()
        summary = summaries.get(self.cascade)
        if not is_object_dict(summary):
            self.last_subagents = ()
            _log.debug("Antigravity cascade %s absent from trajectory summaries", self.cascade)
            return "unavailable", frozenset()
        raw_status = summary.get("status")
        if RunStatus.summary_is_active(raw_status):
            main_running = True
        else:
            main_running = (
                RunStatus.from_wire(raw_status, source="GetAllCascadeTrajectories")
                is RunStatus.RUNNING
            )
        tail_steps = await self._read_tail_steps(server, _step_count(summary))
        client_ids = frozenset(
            step.client_message_id for step in tail_steps if step.client_message_id
        )
        parent_busy = main_running or any(live_step_status(step.status) for step in tail_steps)
        active_subagents = await self._active_subagents(server, summaries, skip_rpc=parent_busy)
        self.last_subagents = active_subagents
        running = parent_busy or bool(active_subagents)
        status: AttachedRunStatus = "running" if running else "idle"
        return status, client_ids

    async def send(self, text: str, key: str) -> None:
        if self.server is None:
            raise RuntimeError("Antigravity app endpoint is unavailable")
        port = HttpAgyConversationPort(server=self.server, http_client=self.http, timeout_s=8)
        try:
            _ = await port.send_user_message(self.cascade, text, client_message_id=key)
        except (RuntimeError, httpx.TransportError):
            self.server = None
            raise
