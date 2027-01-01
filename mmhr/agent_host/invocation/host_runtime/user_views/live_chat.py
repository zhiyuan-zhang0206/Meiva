"""Timeline v4 SSE fanout with 50ms delta coalescing and bounded backpressure."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from uuid import UUID

from base.api_contracts.conversation.timeline.timeline_v4 import (
    MAX_ITEM_DELTA_BYTES,
    MAX_REPLAY_CHANGES,
    MAX_STREAM_BUFFER_BYTES,
    STREAMABLE_TIMELINE_KINDS,
    FileChangedFrame,
    ItemDeltaFrame,
    ItemUpsertFrame,
    QuestionsStepsFrame,
    ResyncFrame,
    ResyncReason,
    RunStateFrame,
    TimelineBodyState,
    TimelineItemStatus,
    TimelineItemV4,
)
from mmhr.domain.timeline.mapping import PREVIEW_ITEM_PREFIX
from mmhr.domain.timeline.v4_store import TimelineChangesResult

# Each says how something is now, so only the latest of its type counts.
type StateFrame = RunStateFrame | QuestionsStepsFrame


@dataclass(frozen=True, slots=True)
class ConversationReplay:
    """What the Agent's database holds after a revision, and the Agent's current state."""

    changes: TimelineChangesResult
    state: tuple[StateFrame, ...]


type ReadReplay = Callable[[int], Awaitable[ConversationReplay]]
# Reports a watched file's index to its first argument until the second is set.
type FollowSubscriberFiles = Callable[[Callable[[int], None], asyncio.Event], Awaitable[None]]

_SUBSCRIBER_QUEUE_LIMIT = 64
_MAX_SUBSCRIBERS_PER_AGENT = 8
_KEEPALIVE_SECONDS = 10.0
_DEFAULT_FLUSH_SECONDS = 0.05


def _encode_upsert(frame: ItemUpsertFrame) -> bytes:
    cursor = (
        ""
        if frame.replay or frame.item.item_id.startswith(PREVIEW_ITEM_PREFIX)
        else f"id: {frame.rev}\n"
    )
    return f"{cursor}event: item_upsert\ndata: {frame.model_dump_json()}\n\n".encode()


def _encode_delta(frame: ItemDeltaFrame) -> bytes:
    return f"event: item_delta\ndata: {frame.model_dump_json()}\n\n".encode()


def _encode_resync(frame: ResyncFrame) -> bytes:
    return f"event: resync\ndata: {frame.model_dump_json()}\n\n".encode()


def _encode_state(frame: StateFrame | FileChangedFrame) -> bytes:
    cursor = (
        f"id: {frame.replay_head_rev}\n"
        if isinstance(frame, RunStateFrame) and frame.replay_head_rev is not None
        else ""
    )
    return f"{cursor}event: {frame.type}\ndata: {frame.model_dump_json()}\n\n".encode()


def _split_utf8_chunks(text: str, max_bytes: int) -> list[str]:
    if len(text.encode("utf-8")) <= max_bytes:
        return [text] if text else []
    chunks: list[str] = []
    start = 0
    while start < len(text):
        low, high = start + 1, len(text)
        best = start + 1
        while low <= high:
            mid = (low + high) // 2
            if len(text[start:mid].encode("utf-8")) <= max_bytes:
                best = mid
                low = mid + 1
            else:
                high = mid - 1
        chunks.append(text[start:best])
        start = best
    return chunks


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    prefix = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return prefix, True


@dataclass(slots=True)
class _StreamBuffer:
    item: TimelineItemV4
    base_rev: str
    buffered: str
    pending: str = ""
    delta_seq: int = 0
    truncated: bool = False

    def snapshot_frame(self) -> ItemUpsertFrame:
        item = self.item.model_copy(
            update={
                "payload": self.buffered,
                "body_state": (
                    TimelineBodyState.TRUNCATED if self.truncated else self.item.body_state
                ),
            }
        )
        delta_seq = self.delta_seq if item.status is TimelineItemStatus.STREAMING else None
        return ItemUpsertFrame(rev=item.rev, item=item, delta_seq=delta_seq)


@dataclass(slots=True)
class _QueuedFrame:
    kind: str  # "upsert" | "delta" | "resync"
    data: bytes
    item_id: str | None = None
    rev: int | None = None


@dataclass(eq=False, slots=True)
class _Subscriber:
    queue: deque[_QueuedFrame] = field(default_factory=deque)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    dirty_items: set[str] = field(default_factory=set)
    overflowed_revs: int = 0
    resync_reason: ResyncReason | None = None
    last_head_seq: str = "0"
    last_head_rev: str = "0"
    # Every row change up to `cursor` was sent, and of the later ones those in `sent`.
    cursor: int | None = None
    sent: set[int] = field(default_factory=set)
    state: tuple[StateFrame, ...] = ()
    behind: bool = False
    closed: bool = False
    changed_files: set[int] = field(default_factory=set)

    def file_changed(self, watch: int) -> None:
        self.changed_files.add(watch)
        self.wake.set()

    def mark_sent(self, rev: int) -> None:
        if self.cursor is None or rev <= self.cursor:
            return
        self.sent.add(rev)
        while self.cursor + 1 in self.sent:
            self.cursor += 1
            self.sent.remove(self.cursor)

    def enqueue(self, frame: _QueuedFrame) -> None:
        if self.resync_reason is not None:
            return
        if len(self.queue) >= _SUBSCRIBER_QUEUE_LIMIT:
            if frame.kind == "delta":
                _ = self._drop_oldest_delta(frame.item_id)
                return
            dropped = self._drop_oldest_delta(None)
            if not dropped:
                self.overflowed_revs += 1
                if self.overflowed_revs > MAX_REPLAY_CHANGES:
                    self.queue.clear()
                    self.dirty_items.clear()
                    self.resync_reason = "slow_consumer"
                    self.wake.set()
                    return
                _ = self.queue.popleft()
        self.queue.append(frame)
        self.wake.set()

    def _drop_oldest_delta(self, dirty_item_id: str | None) -> bool:
        for index, queued in enumerate(self.queue):
            if queued.kind == "delta":
                del self.queue[index]
                if queued.item_id is not None:
                    self.dirty_items.add(queued.item_id)
                if dirty_item_id is not None:
                    self.dirty_items.add(dirty_item_id)
                self.wake.set()
                return True
        if dirty_item_id is not None:
            self.dirty_items.add(dirty_item_id)
            self.wake.set()
        return False


class ConversationStreams:
    """Event-loop-owned Timeline v4 SSE fanout with 50ms delta coalescing."""

    def __init__(self, *, flush_interval_s: float = _DEFAULT_FLUSH_SECONDS) -> None:
        self._flush_interval_s = flush_interval_s
        self._subscribers: dict[UUID, set[_Subscriber]] = {}
        self._buffers: dict[UUID, dict[str, _StreamBuffer]] = {}
        self._flush_handles: dict[UUID, asyncio.TimerHandle] = {}
        self._heads: dict[UUID, tuple[str, str]] = {}

    def _update_head(self, agent: UUID, seq: str, rev: str) -> None:
        prev_seq, prev_rev = self._heads.get(agent, ("0", "0"))
        next_seq = seq if int(seq) >= int(prev_seq) else prev_seq
        next_rev = rev if int(rev) >= int(prev_rev) else prev_rev
        self._heads[agent] = (next_seq, next_rev)

    def _active_buffer_frames(self, agent: UUID) -> list[ItemUpsertFrame]:
        buffers = self._buffers.get(agent)
        if not buffers:
            return []
        return [buf.snapshot_frame() for buf in buffers.values()]

    def _discard_preview(self, agent: UUID, turn: str | None) -> None:
        buffers = self._buffers.get(agent, {})
        for item_id, buffer in tuple(buffers.items()):
            if item_id.startswith(PREVIEW_ITEM_PREFIX) and buffer.item.turn_id == turn:
                del buffers[item_id]
        if not buffers:
            _ = self._buffers.pop(agent, None)

    def _remember_upsert(
        self, agent: UUID, item: TimelineItemV4, *, preview: bool
    ) -> ItemUpsertFrame:
        streaming = item.status is TimelineItemStatus.STREAMING
        if not streaming and not preview:
            buffers = self._buffers.get(agent)
            if buffers is not None:
                _ = buffers.pop(item.item_id, None)
                if not buffers:
                    _ = self._buffers.pop(agent, None)
            return ItemUpsertFrame(rev=item.rev, item=item)
        buffers = self._buffers.setdefault(agent, {})
        existing = buffers.get(item.item_id)
        if existing is not None and existing.base_rev == item.rev:
            existing.item = item
            return existing.snapshot_frame()
        buffered, truncated = _truncate_utf8(item.payload, MAX_STREAM_BUFFER_BYTES)
        current = buffers[item.item_id] = _StreamBuffer(
            item=item,
            base_rev=item.rev,
            buffered=buffered,
            truncated=truncated or item.body_state is TimelineBodyState.TRUNCATED,
        )
        return current.snapshot_frame()

    def publish_upsert(self, agent: UUID, item: TimelineItemV4) -> None:
        preview = item.item_id.startswith(PREVIEW_ITEM_PREFIX)
        if preview and item.body_state is TimelineBodyState.UNAVAILABLE:
            self._discard_preview(agent, item.turn_id)
            frame = ItemUpsertFrame(rev=item.rev, item=item)
        else:
            frame = self._remember_upsert(agent, item, preview=preview)
        if not preview:
            self._update_head(agent, item.seq, item.rev)
        queued = _QueuedFrame(
            kind="upsert",
            data=_encode_upsert(frame),
            item_id=item.item_id,
            rev=None if preview else int(item.rev),
        )
        for subscriber in self._subscribers.get(agent, ()):
            if not preview:
                subscriber.last_head_seq, subscriber.last_head_rev = self._heads[agent]
            subscriber.dirty_items.discard(item.item_id)
            subscriber.enqueue(queued)

    def publish_delta(self, agent: UUID, item_id: str, base_rev: str, delta: str) -> None:
        if not delta:
            return
        buffers = self._buffers.get(agent)
        if buffers is None:
            return
        buf = buffers.get(item_id)
        if (
            buf is None
            or buf.base_rev != base_rev
            or buf.truncated
            or buf.item.status is not TimelineItemStatus.STREAMING
            or buf.item.kind not in STREAMABLE_TIMELINE_KINDS
        ):
            return
        buf.pending += delta
        if self._flush_interval_s <= 0:
            self._flush_agent(agent)
            return
        handle = self._flush_handles.get(agent)
        if handle is None or handle.cancelled():
            loop = asyncio.get_running_loop()
            self._flush_handles[agent] = loop.call_later(
                self._flush_interval_s, self._flush_agent, agent
            )

    def _flush_agent(self, agent: UUID) -> None:
        _ = self._flush_handles.pop(agent, None)
        buffers = self._buffers.get(agent)
        if not buffers:
            return
        for item_id, buf in tuple(buffers.items()):
            if not buf.pending or buf.truncated:
                continue
            pending, buf.pending = buf.pending, ""
            candidate = buf.buffered + pending
            truncated_text, hit_cap = _truncate_utf8(candidate, MAX_STREAM_BUFFER_BYTES)
            accepted = truncated_text[len(buf.buffered) :]
            buf.buffered = truncated_text
            if hit_cap:
                buf.truncated = True
                upsert = buf.snapshot_frame()
                queued_upsert = _QueuedFrame(
                    kind="upsert", data=_encode_upsert(upsert), item_id=item_id
                )
                for subscriber in self._subscribers.get(agent, ()):
                    subscriber.dirty_items.discard(item_id)
                    subscriber.enqueue(queued_upsert)
                continue
            for chunk in _split_utf8_chunks(accepted, MAX_ITEM_DELTA_BYTES):
                buf.delta_seq += 1
                frame = ItemDeltaFrame(
                    item_id=item_id,
                    base_rev=buf.base_rev,
                    delta_seq=buf.delta_seq,
                    delta=chunk,
                )
                queued = _QueuedFrame(kind="delta", data=_encode_delta(frame), item_id=item_id)
                for subscriber in self._subscribers.get(agent, ()):
                    subscriber.enqueue(queued)

    def changed(self, agent: UUID) -> None:
        """Send every subscriber the row changes and the state it has not received."""
        for subscriber in self._subscribers.get(agent, ()):
            subscriber.behind = True
            subscriber.wake.set()

    @asynccontextmanager
    async def subscribe(
        self,
        agent: UUID,
        authorize: Callable[[], Awaitable[None]],
        *,
        after_rev: int | None = None,
        read_replay: ReadReplay | None = None,
        follow_files: FollowSubscriberFiles | None = None,
    ) -> AsyncGenerator[AsyncIterator[bytes]]:
        await authorize()
        subscribers = self._subscribers.setdefault(agent, set())
        if len(subscribers) >= _MAX_SUBSCRIBERS_PER_AGENT:
            raise ConnectionError("Live Chat stream is busy")
        initial_buffers = self._active_buffer_frames(agent)
        subscriber = _Subscriber(cursor=after_rev)
        subscribers.add(subscriber)
        frames = self._frames(
            agent,
            subscriber,
            authorize,
            read_replay=read_replay,
            initial_buffers=initial_buffers,
        )
        stop = asyncio.Event()
        following = (
            None
            if follow_files is None
            else asyncio.ensure_future(follow_files(subscriber.file_changed, stop))
        )
        try:
            yield frames
        finally:
            stop.set()
            subscribers.discard(subscriber)
            if not subscribers:
                _ = self._subscribers.pop(agent, None)
            await frames.aclose()
            if following is not None:
                await following

    def _replay_upsert_frame(self, agent: UUID, item: TimelineItemV4, *, replay: bool) -> bytes:
        buf = self._buffers.get(agent, {}).get(item.item_id)
        if buf is not None and buf.base_rev == item.rev:
            frame = buf.snapshot_frame()
        else:
            delta_seq = 0 if item.status is TimelineItemStatus.STREAMING else None
            frame = ItemUpsertFrame(rev=item.rev, item=item, delta_seq=delta_seq)
        return _encode_upsert(frame.model_copy(update={"replay": True}) if replay else frame)

    async def _catch_up(
        self,
        agent: UUID,
        subscriber: _Subscriber,
        read_replay: ReadReplay,
        buffers: Sequence[ItemUpsertFrame] = (),
    ) -> list[bytes]:
        """The frames that bring `subscriber` up to date."""
        subscriber.behind = False
        cursor = subscriber.cursor
        preview_turns = self._preview_turns(agent)
        replay = await read_replay(0 if cursor is None else cursor)
        changes = replay.changes
        self._update_head(agent, str(changes.head_seq), str(changes.head_rev))
        # Without a cursor the subscriber asked only for what happens from now on.
        if cursor is not None and changes.resync_reason is not None:
            resync = ResyncFrame(
                head_seq=str(changes.head_seq),
                head_rev=str(changes.head_rev),
                reason=changes.resync_reason,
            )
            subscriber.closed = True
            return [_encode_resync(resync)]
        return self._replay_frames(agent, subscriber, replay, buffers, preview_turns)

    def _preview_turns(self, agent: UUID) -> tuple[str, ...]:
        # A preview retired before the read has its replacement in this snapshot. A preview
        # retired while it was read belongs to the next batch, which its retirement wakes.
        return tuple(
            sorted(
                {
                    buf.item.turn_id
                    for buf in self._buffers.get(agent, {}).values()
                    if buf.item.item_id.startswith(PREVIEW_ITEM_PREFIX)
                    and buf.item.turn_id is not None
                }
            )
        )

    @staticmethod
    def _replay_state(
        replay: ConversationReplay, preview_turns: tuple[str, ...]
    ) -> tuple[StateFrame, ...]:
        return tuple(
            it.model_copy(
                update={
                    "replay_head_rev": str(replay.changes.head_rev),
                    "preview_turn_ids": preview_turns,
                }
            )
            if isinstance(it, RunStateFrame)
            else it
            for it in replay.state
        )

    def _replay_frames(
        self,
        agent: UUID,
        subscriber: _Subscriber,
        replay: ConversationReplay,
        buffers: Sequence[ItemUpsertFrame],
        preview_turns: tuple[str, ...],
    ) -> list[bytes]:
        items = () if subscriber.cursor is None else replay.changes.items
        state = self._replay_state(replay, preview_turns)
        batched = any(isinstance(it, RunStateFrame) for it in state)
        frames = [
            self._replay_upsert_frame(agent, item, replay=batched)
            for item in items
            if int(item.rev) not in subscriber.sent
        ]
        subscriber.cursor = replay.changes.head_rev
        subscriber.sent.clear()
        replayed = {item.item_id for item in items}
        frames.extend(
            _encode_upsert(buf.model_copy(update={"replay": True}) if batched else buf)
            for buf in buffers
            if buf.item.item_id not in replayed
        )
        frames.extend(
            _encode_state(it)
            for it in state
            if it not in subscriber.state or (bool(frames) and isinstance(it, RunStateFrame))
        )
        subscriber.state = state
        return frames

    def _dirty_frames(self, agent: UUID, subscriber: _Subscriber) -> list[bytes]:
        dirty_ids = tuple(subscriber.dirty_items)
        subscriber.dirty_items.clear()
        buffers = self._buffers.get(agent, {})
        return [
            _encode_upsert(buf.snapshot_frame())
            for item_id in dirty_ids
            if (buf := buffers.get(item_id)) is not None
        ]

    async def _ready_frames(
        self,
        agent: UUID,
        subscriber: _Subscriber,
        authorize: Callable[[], Awaitable[None]],
        read_replay: ReadReplay | None,
    ) -> list[bytes] | None:
        """The next frames to send, or None when there is nothing to do but wait."""
        if subscriber.resync_reason is not None:
            reason, subscriber.closed = subscriber.resync_reason, True
            head_seq, head_rev = self._heads.get(
                agent, (subscriber.last_head_seq, subscriber.last_head_rev)
            )
            return [
                _encode_resync(ResyncFrame(head_seq=head_seq, head_rev=head_rev, reason=reason))
            ]
        if subscriber.dirty_items:
            await authorize()
            return self._dirty_frames(agent, subscriber)
        if subscriber.queue:
            await authorize()
            queued = subscriber.queue.popleft()
            if queued.rev is not None:
                subscriber.mark_sent(queued.rev)
            return [queued.data]
        if subscriber.changed_files:
            await authorize()
            changed, subscriber.changed_files = subscriber.changed_files, set()
            return [_encode_state(FileChangedFrame(watch=watch)) for watch in sorted(changed)]
        if subscriber.behind and read_replay is not None:
            await authorize()
            return await self._catch_up(agent, subscriber, read_replay)
        return None

    async def _frames(
        self,
        agent: UUID,
        subscriber: _Subscriber,
        authorize: Callable[[], Awaitable[None]],
        *,
        read_replay: ReadReplay | None,
        initial_buffers: list[ItemUpsertFrame],
    ) -> AsyncGenerator[bytes]:
        if read_replay is None:
            frames = [_encode_upsert(buffer) for buffer in initial_buffers]
        else:
            await authorize()
            frames = await self._catch_up(agent, subscriber, read_replay, initial_buffers)
        while True:
            for frame in frames or ():
                yield frame
            if subscriber.closed:
                return
            frames = await self._ready_frames(agent, subscriber, authorize, read_replay)
            if frames is not None:
                continue
            subscriber.wake.clear()
            try:
                async with asyncio.timeout(_KEEPALIVE_SECONDS):
                    _ = await subscriber.wake.wait()
            except TimeoutError:
                await authorize()
                yield b": keepalive\n\n"
