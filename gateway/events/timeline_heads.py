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

    async def _run(self) -> None:
        while True:
            await self._ready.wait()
            self._ready.clear()
            batch, self._waiting = self._waiting, {}
            if not batch:
                continue
            ids = sorted({agent for agents in batch.values() for agent in agents})
            try:
                async with asyncio.timeout(self._timeout):
                    heads: dict[int, int] = {}
                    for first in range(0, len(ids), _MAX_HEAD_BATCH):
                        heads.update(await self._read(ids[first : first + _MAX_HEAD_BATCH]))
            except (DatabaseError, PoolTimeout, TimeoutError):
                for future in batch:
                    if not future.done():
                        future.set_result(None)
                continue
            for future, requested in batch.items():
                if not future.done():
                    future.set_result({key: heads[key] for key in requested if key in heads})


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
        self._agents = agents
        self._reader = reader
        self._interval = interval
        self._monotonic = monotonic
        self._authorize = authorize
        self.closed = False
        self._heads: dict[int, TimelineHead] = {}
        self._changed: dict[int, TimelineHead] = {}
        self.frames: asyncio.Queue[list[TimelineHead]] = asyncio.Queue(maxsize=1)

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[TimelineFeed, None]:
        async with asyncio.TaskGroup() as group:
            task = group.create_task(self._run())
            try:
                yield self
            finally:
                task.cancel()

    async def refresh_access(self) -> bool:
        if not self.closed and self._authorize is not None and not await self._authorize():
            self.closed = True
        return not self.closed

    async def _run(self) -> None:
        deadline = self._monotonic()
        while True:
            await asyncio.sleep(max(0, deadline - self._monotonic()))
            if not await self.refresh_access():
                return
            heads = await self._reader.probe(self._agents)
            if self.closed:
                return
            if heads is None:
                for agent, head in self._heads.copy().items():
                    self._remember(agent, head.head_seq, "stale")
            else:
                for agent in self._heads.keys() - heads.keys():
                    self._heads.pop(agent)
                    self._changed.pop(agent, None)
                for agent, head in heads.items():
                    prior = self._heads.get(agent)
                    self._remember(
                        agent, str(max(head, int(prior.head_seq) if prior else 0)), "fresh"
                    )
            self._flush()
            deadline += self._interval
            if deadline < self._monotonic():
                deadline = self._monotonic() + self._interval

    def hint(self, event: TimelineHead) -> None:
        prior = self._heads.get(event.agent_id)
        if prior is not None and int(event.head_seq) > int(prior.head_seq):
            self._remember(event.agent_id, event.head_seq, prior.freshness)
            self._flush()

    def allows_draft(self, event: TimelineDraft) -> bool:
        head = self._heads.get(event.agent_id)
        return head is not None and head.freshness == "fresh"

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
