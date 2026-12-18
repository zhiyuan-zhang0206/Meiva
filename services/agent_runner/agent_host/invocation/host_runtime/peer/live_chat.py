from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from uuid import UUID

from base.api_contracts.live_chat import MAX_WATCH_EVENTS, LiveChatEvent, LiveWatchPage

_WATCH_SECONDS = 3.0
_RETAINED_EVENTS = 2 * MAX_WATCH_EVENTS


@dataclass(slots=True)
class _Mailbox:
    revision: int = 0
    events: deque[tuple[int, LiveChatEvent]] = field(
        default_factory=lambda: deque(maxlen=_RETAINED_EVENTS)
    )
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    waiters: int = 0

    def notify(self) -> None:
        self.changed.set()
        self.changed = asyncio.Event()


class LiveChatWatch:
    def __init__(self, agents: Iterable[UUID], incarnation: str) -> None:
        self._agents = {agent: _Mailbox() for agent in agents}
        self._incarnation = incarnation

    def publish(self, agent: UUID, event: LiveChatEvent) -> None:
        box = self._agents.get(agent)
        if box is None:
            return
        box.revision += 1
        box.events.append((box.revision, event))
        box.notify()

    async def wait(self, agent: UUID, cursor: str | None) -> LiveWatchPage:
        box = self._agents[agent]
        prefix, _, raw_revision = (cursor or "").partition(":")
        if prefix != self._incarnation:
            return LiveWatchPage(cursor=self._cursor(box.revision), reset=True)
        revision = int(raw_revision)
        if box.waiters >= 64:
            raise ConnectionError("Live Chat watch is busy")
        if box.revision == revision:
            box.waiters += 1
            try:
                async with asyncio.timeout(_WATCH_SECONDS):
                    _ = await box.changed.wait()
            except TimeoutError:
                return self._page(box, revision)
            finally:
                box.waiters -= 1
        return self._page(box, revision)

    def _cursor(self, revision: int) -> str:
        return f"{self._incarnation}:{revision}"

    def _page(self, box: _Mailbox, revision: int) -> LiveWatchPage:
        floor = box.events[0][0] - 1 if box.events else box.revision
        if not floor <= revision <= box.revision:
            return LiveWatchPage(cursor=self._cursor(box.revision), reset=True)
        page = [(seq, event) for seq, event in box.events if seq > revision][:MAX_WATCH_EVENTS]
        last = page[-1][0] if page else revision
        return LiveWatchPage(cursor=self._cursor(last), events=tuple(event for _, event in page))
