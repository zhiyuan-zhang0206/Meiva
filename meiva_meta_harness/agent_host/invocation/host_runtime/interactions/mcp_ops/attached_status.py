"""Read the active Bridge's status from the owning Agent database."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.external_bridge.wire import BridgeBinding
from base.api_contracts.harness.values import AttachedRunStatus
from base.lm.harness.session import BackgroundItem
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostScopeCheck,
    bridge_home,
    record_free_home,
)
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError

from ..bridge_daemon.events import read_bridge_background, read_projected_status

type ActiveBridgeBinding = Callable[[UUID], BridgeBinding | None]


@dataclass(slots=True)
class AttachedRunStatusReader:
    writes: HostLocalWrites
    active_binding: ActiveBridgeBinding

    def read_in_conn(self, agent: UUID, conn: Connection) -> AttachedRunStatus | None:
        if not bridge_home(conn) and not record_free_home(conn):
            return None
        binding = self.active_binding(agent)
        if binding is None:
            return "unavailable"
        return read_projected_status(conn, binding.binding_id, binding.generation)

    def background_work(self, agent: UUID) -> tuple[BackgroundItem, ...]:
        """The background work the attached session last reported for `agent`."""
        binding = self.active_binding(agent)
        if binding is None:
            return ()
        with self.writes.read_agent(agent) as conn:
            return read_bridge_background(conn, binding.binding_id, binding.generation)

    def _read(self, agent: UUID, authorize: HostScopeCheck | None) -> AttachedRunStatus | None:
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            return self.read_in_conn(agent, conn)

    async def read_if_attached(
        self, agent: UUID, authorize: HostScopeCheck | None = None
    ) -> AttachedRunStatus | None:
        try:
            return await asyncio.to_thread(self._read, agent, authorize)
        except (NotCurrentHostError, sqlite3.Error, ValueError):
            return "unavailable"
