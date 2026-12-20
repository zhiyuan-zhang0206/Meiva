from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from uuid import UUID

from base.api_contracts.conversation.live_chat import (
    MAX_LIVE_FRAME_BYTES,
    ConversationDraft,
    DraftFrame,
    LiveChatEvent,
    SnapshotInvalidated,
)


def _frame(event: LiveChatEvent) -> bytes:
    frame = f"event: {event.kind}\ndata: {event.model_dump_json()}\n\n".encode()
    if len(frame) > MAX_LIVE_FRAME_BYTES:
        raise ValueError("Live Chat frame exceeds its byte budget")
    return frame


@dataclass(eq=False, slots=True)
class _Subscriber:
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    version: int = 0


class ConversationStreams:
    """Event-loop-owned notifications. Draft values live with the active turn."""

    def __init__(self) -> None:
        self._subscribers: dict[UUID, set[_Subscriber]] = {}

    def invalidate(self, agent: UUID) -> None:
        for subscriber in self._subscribers.get(agent, ()):
            subscriber.version += 1
            subscriber.changed.set()

    def draft_changed(self, agent: UUID) -> None:
        for subscriber in self._subscribers.get(agent, ()):
            subscriber.changed.set()

    @asynccontextmanager
    async def subscribe(
        self,
        agent: UUID,
        authorize: Callable[[], Awaitable[None]],
        draft: Callable[[], ConversationDraft | None],
    ) -> AsyncGenerator[AsyncIterator[bytes]]:
        await authorize()
        subscribers = self._subscribers.setdefault(agent, set())
        if len(subscribers) >= 8:
            raise ConnectionError("Live Chat stream is busy")
        subscriber = _Subscriber()
        subscribers.add(subscriber)
        frames = _frames(subscriber, authorize, draft)
        try:
            yield frames
        finally:
            subscribers.remove(subscriber)
            if not subscribers:
                del self._subscribers[agent]
            await frames.aclose()


async def _frames(
    subscriber: _Subscriber,
    authorize: Callable[[], Awaitable[None]],
    draft: Callable[[], ConversationDraft | None],
) -> AsyncGenerator[bytes]:
    version = 0
    yield _frame(SnapshotInvalidated(kind="snapshot_invalidated", version=version))
    await authorize()
    previous = draft()
    yield _frame(DraftFrame(kind="draft", draft=previous))
    while True:
        try:
            async with asyncio.timeout(10):
                _ = await subscriber.changed.wait()
        except TimeoutError:
            await authorize()
            yield b": keepalive\n\n"
            continue
        await asyncio.sleep(0.1)
        await authorize()
        subscriber.changed.clear()
        current = draft()
        invalidated = subscriber.version != version
        if invalidated:
            version = subscriber.version
            yield _frame(SnapshotInvalidated(kind="snapshot_invalidated", version=version))
            await authorize()
            current = draft()
        if invalidated or current != previous:
            previous = current
            yield _frame(DraftFrame(kind="draft", draft=current))
