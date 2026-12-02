# meiva:link gateway/events/docs/sse/sse.md
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from psycopg import Error as DatabaseError
from psycopg.rows import class_row
from psycopg_pool import ConnectionPool, PoolTimeout

from base.events.live.projection import AgentSpawned, AgentUpdated

_log = logging.getLogger(__name__)

# meiva:link gateway/events/docs/sse/sse.md
MAX_VISIBLE_AGENTS_PER_STREAM = 128

VISIBLE_READ_ERRORS = (DatabaseError, PoolTimeout, TimeoutError, OSError)

type LoadVisibleAgents = Callable[[int], Awaitable[list[int]]]
type ReadAgentVisible = Callable[[int], Awaitable[bool | None]]


@dataclass(frozen=True)
class _AgentIdRow:
    id: int


@dataclass(frozen=True)
class _VisibilityRow:
    display_to_user: bool


def load_visible_agents(pool: ConnectionPool, limit: int) -> list[int]:
    with pool.connection() as conn, conn.cursor(row_factory=class_row(_AgentIdRow)) as cur:
        _ = cur.execute(
            "SELECT id FROM agents_meta WHERE display_to_user IS TRUE "
            "ORDER BY last_active_at DESC, id DESC LIMIT %s",
            (limit,),
        )
        return [row.id for row in cur.fetchall()]


def read_agent_visible(pool: ConnectionPool, agent_id: int) -> bool | None:
    with pool.connection() as conn, conn.cursor(row_factory=class_row(_VisibilityRow)) as cur:
        _ = cur.execute("SELECT display_to_user FROM agents_meta WHERE id = %s", (agent_id,))
        row = cur.fetchone()
    return None if row is None else row.display_to_user


async def load_visible_agents_async(pool: ConnectionPool, limit: int) -> list[int]:
    return await asyncio.to_thread(load_visible_agents, pool, limit)


async def read_agent_visible_async(pool: ConnectionPool, agent_id: int) -> bool | None:
    return await asyncio.to_thread(read_agent_visible, pool, agent_id)


class VisibleAgentFilter:
    def __init__(
        self,
        *,
        pinned: frozenset[int],
        max_visible: int,
        load_visible: LoadVisibleAgents,
        read_visible: ReadAgentVisible,
    ) -> None:
        if max_visible < 1:
            raise ValueError("max_visible must be at least 1")
        self.pinned = pinned
        self.max_visible = max_visible
        self._load_visible = load_visible
        self._read_visible = read_visible
        self.visible: set[int] = set()
        self.watched: set[int] = set(pinned)

    async def initialize(self) -> set[int]:
        ids = await self._load_visible(self.max_visible)
        self.visible = set(ids[: self.max_visible])
        self.watched = self.visible | self.pinned
        return set(self.watched)

    def allows(self, agent_id: int) -> bool:
        return agent_id == 0 or agent_id in self.watched

    async def on_lifecycle_event(self, event: AgentSpawned | AgentUpdated) -> bool:
        agent_id = event.agent_id
        if agent_id <= 0:
            return False
        try:
            is_visible = await self._read_visible(agent_id)
        except VISIBLE_READ_ERRORS as exc:
            _log.warning("sse visible reconcile failed: agent_id=%s %r", agent_id, exc)
            return False
        if is_visible:
            return await self._on_visible(agent_id)
        return await self._on_hidden(agent_id)

    async def _on_visible(self, agent_id: int) -> bool:
        if agent_id in self.visible:
            return False
        if len(self.visible) < self.max_visible:
            self.visible.add(agent_id)
            return self._sync_watched()
        return await self._refresh_top_visible()

    async def _on_hidden(self, agent_id: int) -> bool:
        if agent_id not in self.visible:
            return False
        was_at_cap = len(self.visible) >= self.max_visible
        self.visible.discard(agent_id)
        if was_at_cap:
            return await self._refresh_top_visible()
        return self._sync_watched()

    async def _refresh_top_visible(self) -> bool:
        try:
            ids = await self._load_visible(self.max_visible)
        except VISIBLE_READ_ERRORS as exc:
            _log.warning("sse visible top-N refresh failed: limit=%d %r", self.max_visible, exc)
            return self._sync_watched()
        self.visible = set(ids[: self.max_visible])
        return self._sync_watched()

    def _sync_watched(self) -> bool:
        next_watched = self.visible | self.pinned
        if next_watched == self.watched:
            return False
        self.watched = next_watched
        return True
