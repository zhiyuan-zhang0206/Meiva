from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial

from psycopg import Error as DatabaseError
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from base.agents.runtime_events.reader import active_heads
from base.db import Database
from base.events.live.projection import TimelineDraft, TimelineHead
from gateway.http.config import GatewayAppState

MAX_AGENTS_PER_STREAM = 64
_MAX_HEAD_BATCH = 256

type ReadHeads = Callable[[list[int]], Awaitable[dict[int, int]]]


class HeadReader:
    def __init__(self, read: ReadHeads, *, timeout: float) -> None:
        self._read = read
        self._timeout = timeout
        self._waiting: dict[asyncio.Future[dict[int, int] | None], set[int]] = {}
        self._ready = asyncio.Event()

    async def probe(self, agent_ids: set[int]) -> dict[int, int] | None:
        future: asyncio.Future[dict[int, int] | None] = asyncio.get_running_loop().create_future()
        self._waiting[future] = agent_ids
        self._ready.set()
        try:
            return await future
        finally:
            self._waiting.pop(future, None)

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[HeadReader, None]:
        async with asyncio.TaskGroup() as group:
            task = group.create_task(self._run())
            try:
                yield self
            finally:
                task.cancel()

    async def _fetch_heads(self, ids: list[int]) -> dict[int, int] | None:
        if not ids:
            return {}
        try:
            async with asyncio.timeout(self._timeout):
                heads: dict[int, int] = {}
                for first in range(0, len(ids), _MAX_HEAD_BATCH):
                    heads.update(await self._read(ids[first : first + _MAX_HEAD_BATCH]))
                return heads
        except (DatabaseError, PoolTimeout, TimeoutError):
            return None

    def _resolve_batch(
        self,
        batch: dict[asyncio.Future[dict[int, int] | None], set[int]],
        heads: dict[int, int] | None,
    ) -> None:
        for future, requested in batch.items():
            if future.done():
                continue
            if heads is None:
                future.set_result(None)
            else:
                future.set_result({key: heads[key] for key in requested if key in heads})

    async def _run(self) -> None:
        while True:
            await self._ready.wait()
            self._ready.clear()
            batch, self._waiting = self._waiting, {}
            if not batch:
                continue
            ids = sorted({agent for agents in batch.values() for agent in agents})
            heads = await self._fetch_heads(ids)
            self._resolve_batch(batch, heads)


class TimelineHeadsAppState(GatewayAppState):
    timeline_heads: HeadReader


async def open_timeline_heads(db: Database, resources: AsyncExitStack) -> HeadReader:
    pool = db.async_pool(AsyncConnectionPool, min_size=0, max_size=1, timeout=1.0)
    await resources.enter_async_context(pool)
    return await resources.enter_async_context(
        HeadReader(partial(active_heads, pool), timeout=1.0).running()
    )


class TimelineFeed:
    def __init__(
        self,
        agents: set[int],
        reader: HeadReader,
        *,
        interval: float,
        monotonic: Callable[[], float],
        authorize: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self._agents = set(agents)
        self._reader = reader
        self._interval = interval
        self._monotonic = monotonic
        self._authorize = authorize
        self.closed = False
        self._heads: dict[int, TimelineHead] = {}
        self._changed: dict[int, TimelineHead] = {}
        self._urgent: set[int] = set()
        self._wake = asyncio.Event()
        self.frames: asyncio.Queue[list[TimelineHead]] = asyncio.Queue(maxsize=1)

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[TimelineFeed, None]:
        async with asyncio.TaskGroup() as group:
            task = group.create_task(self._run())
            try:
                yield self
            finally:
                task.cancel()

    def set_agents(self, agents: set[int]) -> None:
        next_agents = set(agents)
        added = next_agents - self._agents
        removed = self._agents - next_agents
        if not added and not removed:
            return
        self._agents = next_agents
        if removed:
            self._urgent.difference_update(removed)
            for agent in removed:
                self._heads.pop(agent, None)
                self._changed.pop(agent, None)
            self._prune_queued_frame(removed)
        if added:
            self._urgent.update(added)
            self._wake.set()

    async def refresh_access(self) -> bool:
        if not self.closed and self._authorize is not None and not await self._authorize():
            self.closed = True
        return not self.closed

    async def _run(self) -> None:
        deadline = self._monotonic()
        while True:
            urgent = await self._wait_next(deadline)
            if not await self.refresh_access():
                return
            if urgent is not None:
                await self._probe_urgent(urgent)
                if self.closed:
                    return
                continue
            await self._probe_all()
            if self.closed:
                return
            deadline += self._interval
            if deadline < self._monotonic():
                deadline = self._monotonic() + self._interval

    async def _wait_next(self, deadline: float) -> set[int] | None:
        while True:
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                self._urgent.clear()
                self._wake.clear()
                return None
            if self._urgent:
                urgent = self._urgent & self._agents
                self._urgent.clear()
                self._wake.clear()
                if urgent:
                    return urgent
            try:
                async with asyncio.timeout(remaining):
                    await self._wake.wait()
            except TimeoutError:
                self._urgent.clear()
                self._wake.clear()
                return None
            self._wake.clear()

    async def _probe_all(self) -> None:
        snapshot = set(self._agents)
        if not snapshot:
            self._heads.clear()
            self._changed.clear()
            return
        heads = await self._reader.probe(snapshot)
        if self.closed:
            return
        if heads is None:
            for agent, head in self._heads.copy().items():
                if agent in self._agents:
                    self._remember(agent, head.head_seq, "stale")
        else:
            dropped = ((self._heads.keys() & snapshot) - heads.keys()) | (
                self._heads.keys() - self._agents
            )
            for agent in dropped:
                self._heads.pop(agent, None)
                self._changed.pop(agent, None)
            for agent, head in heads.items():
                if agent not in self._agents:
                    continue
                prior = self._heads.get(agent)
                self._remember(agent, str(max(head, int(prior.head_seq) if prior else 0)), "fresh")
        self._flush()

    async def _probe_urgent(self, urgent: set[int]) -> None:
        snapshot = urgent & self._agents
        if not snapshot:
            return
        heads = await self._reader.probe(snapshot)
        if self.closed or heads is None:
            return
        for agent, head in heads.items():
            if agent not in self._agents:
                continue
            prior = self._heads.get(agent)
            self._remember(agent, str(max(head, int(prior.head_seq) if prior else 0)), "fresh")
        self._flush()

    def hint(self, event: TimelineHead) -> None:
        if event.agent_id not in self._agents:
            return
        prior = self._heads.get(event.agent_id)
        if prior is not None and int(event.head_seq) > int(prior.head_seq):
            self._remember(event.agent_id, event.head_seq, prior.freshness)
            self._flush()

    def allows_draft(self, event: TimelineDraft) -> bool:
        if event.agent_id not in self._agents:
            return False
        head = self._heads.get(event.agent_id)
        return head is not None and head.freshness == "fresh"

    def _prune_queued_frame(self, removed: set[int]) -> None:
        if not self.frames.empty():
            previous = self.frames.get_nowait()
            kept = [event for event in previous if event.agent_id not in removed]
            if kept:
                self.frames.put_nowait(kept)

    def _remember(self, agent: int, seq: str, freshness: str) -> None:
        event = TimelineHead.model_validate(
            {"agent_id": agent, "head_seq": seq, "freshness": freshness}
        )
        if self._heads.get(agent) != event:
            self._heads[agent] = self._changed[agent] = event

    def _flush(self) -> None:
        if not self.frames.empty():
            previous = self.frames.get_nowait()
            self._changed = {
                **{e.agent_id: e for e in previous if e.agent_id in self._heads},
                **self._changed,
            }
        if self._changed:
            self.frames.put_nowait(list(self._changed.values()))
            self._changed.clear()
