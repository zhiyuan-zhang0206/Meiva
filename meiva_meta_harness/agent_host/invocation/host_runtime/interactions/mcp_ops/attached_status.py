"""Read the active Bridge's status from the owning Agent database."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.external_bridge.wire import BridgeBinding
from base.api_contracts.harness.values import AttachedRunStatus
from base.lm.harness.session import BackgroundItem
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError

from ..bridge_daemon.events import read_bridge_background, read_projected_status

type ActiveBridgeBinding = Callable[[UUID], BridgeBinding | None]


@dataclass(slots=True)
class AttachedRunStatusReader:
    writes: HostLocalWrites
    active_binding: ActiveBridgeBinding

    def read_in_conn(
        self, agent: UUID, conn: Connection, runner: Runner
    ) -> AttachedRunStatus | None:
        """The attached session's status from the Agent's database; None when this host runs it."""
        if runner is Runner.HOST:
            return None
        binding = self.active_binding(agent)
        if binding is None:
            return "unavailable"
        return read_projected_status(conn, binding.binding_id)

    def background_work(self, agent: UUID) -> tuple[BackgroundItem, ...]:
        """The background work the attached session last reported for `agent`."""
        binding = self.active_binding(agent)
        if binding is None:
            return ()
        with self.writes.read_agent(agent) as conn:
            return read_bridge_background(conn, binding.binding_id)

    def background_work_batch(
        self, agents: Sequence[UUID], *, now: float
    ) -> dict[UUID, tuple[BackgroundItem, ...]]:
        """Non-empty pending background work reported by attached sessions for `agents`."""
        found: dict[UUID, tuple[BackgroundItem, ...]] = {}
        for agent in agents:
            items = tuple(item for item in self.background_work(agent) if item.pending_at(now))
            if items:
                found[agent] = items
        return found

    def _read(self, agent: UUID) -> AttachedRunStatus | None:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, hosted):
            return self.read_in_conn(agent, conn, hosted.runner)

    async def read_if_attached(self, agent: UUID) -> AttachedRunStatus | None:
        try:
            return await asyncio.to_thread(self._read, agent)
        except (NotCurrentHostError, sqlite3.Error, ValueError):
            return "unavailable"
