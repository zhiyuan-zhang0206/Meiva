from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from base.agents.messages.reply_intent import resolve_agent_reply
from base.agents.runtime_events.live_drafts import (
    RuntimeDraftSnapshot,
    select_eviction_key,
    write_live_drafts,
)
from base.agents.runtime_events.reply_order import ObservedReplyOrder
from base.agents.runtime_events.timing import (
    BlockIdentity,
    BlockObservation,
    ObservationLedger,
    TurnTiming,
    reply_text_digest,
)
from base.api_contracts.idempotency import browser_send_id as parse_browser_send_id
from base.api_contracts.runtime_event import (
    ActiveDraftBlock,
    TimelineDraftKind,
    format_utc_ms,
    truncate_utc_ms,
)
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import Clock
from base.events.live.bus import EventBus
from base.events.live.projection import TimelineDraft
from base.log import logger

_CHUNK_SIZE = 16384
_MAX_DRAFT_BLOCKS = 512
_SNAPSHOT_INTERVAL_S = 0.5


def _as_draft_kind(kind: str) -> TimelineDraftKind | None:
    if kind in ("input", "reply", "reasoning", "tool_call", "tool_result"):
        return kind
    return None


def now_utc(clock: Clock) -> datetime:
    return truncate_utc_ms(clock.now())


def _chunk_text(text: str) -> list[str]:
    if not text:
        return [""]
    return [text[start : start + _CHUNK_SIZE] for start in range(0, len(text), _CHUNK_SIZE)]


@dataclass(frozen=True, slots=True)
class _CompletedText:
    text: str
    order: int
    before_work_block: UUID | None = None


@dataclass(slots=True)
class DraftState:
    block_id: str | None
    kind: TimelineDraftKind
    started_at: datetime
    ended_at: datetime | None = None
    seq: int = 0
    text: str = ""
    confirmed_reply: _CompletedText | None = None
    reply_block_completed: _CompletedText | None = None
    done: bool = False
    source: str | None = None
    inbound_id: int | None = None
    browser_send_id: str | None = None
    is_error: bool | None = None

    def snapshot_block(self, turn_id: str) -> ActiveDraftBlock:
        return ActiveDraftBlock(
            turn_id=turn_id,
            block_id=self.block_id,
            kind=self.kind,
            delta_seq=str(self.seq),
            text=self.text,
            started_at=format_utc_ms(self.started_at),
            ended_at=None if self.ended_at is None else format_utc_ms(self.ended_at),
            done=self.done,
            source=self.source,
            inbound_id=self.inbound_id,
            browser_send_id=self.browser_send_id,
            is_error=self.is_error,
        )


def _observed_reply_order(state: DraftState, mode: UserDeliveryMode) -> ObservedReplyOrder | None:
    stopped = state.reply_block_completed
    observed = state.confirmed_reply or stopped
    if observed is None:
        return None
    body, visible = resolve_agent_reply(
        observed.text, non_human_wake=False, delivery_mode=mode.value
    )
    if not visible:
        return None
    digest = reply_text_digest(body)
    if stopped is not None and stopped.order < observed.order:
        earlier, earlier_visible = resolve_agent_reply(
            stopped.text, non_human_wake=False, delivery_mode=mode.value
        )
        if earlier_visible and reply_text_digest(earlier) == digest:
            return ObservedReplyOrder(digest, stopped.before_work_block)
    return ObservedReplyOrder(digest, observed.before_work_block)


def _with_work_anchor(completed: _CompletedText | None, work: UUID) -> _CompletedText | None:
    if completed is not None and completed.before_work_block is None:
        return replace(completed, before_work_block=work)
    return completed


class LiveBlockTracker:
    def __init__(
        self,
        *,
        agent_id: int,
        epoch: int,
        context_id: str,
        turn_id: str,
        turn_started_at: datetime,
        observations: ObservationLedger | None = None,
    ) -> None:
        self.agent_id = agent_id
        self.epoch = epoch
        self.context_id = context_id
        self.turn_id = turn_id
        self.timing = TurnTiming(turn_started_at)
        self._observations = observations
        self._blocks: dict[tuple[str | None, TimelineDraftKind], DraftState] = {}
        self._committed: dict[tuple[str | None, TimelineDraftKind], None] = {}
        self._observation_order = 0
        self._awaiting_reply_anchor: set[str] = set()
        self._open_unkeyed: dict[TimelineDraftKind, str] = {}
        self._active_streaming: dict[TimelineDraftKind, str | None] = {}
        self._unkeyed_counter = 0
        self._snapshot_due_at = float("-inf")
        self._snapshot_dirty = False
        self._snapshots_closed = False
        self._snapshot_lock = asyncio.Lock()
        self._snapshot_tasks: asyncio.TaskGroup | None = None
        self._trailing_snapshot: asyncio.Task[None] | None = None

    def has_unsealed_completed(self) -> bool:
        return any(
            state.done and state.block_id is not None and not state.block_id.startswith("live_")
            for state in self._blocks.values()
        )

    def retire_sealed(self, identities: tuple[BlockIdentity, ...]) -> None:
        if not identities:
            return
        sealed: set[tuple[str | None, TimelineDraftKind]] = set()
        for item in identities:
            if item.turn_id not in (self.turn_id, ""):
                continue
            kind = _as_draft_kind(item.kind)
            if kind is not None:
                sealed.add((item.block_id, kind))
        for key in sealed:
            state = self._blocks.get(key)
            if state is not None:
                if not state.done:
                    continue
                del self._blocks[key]
                if state.kind == "reply" and state.block_id is not None:
                    self._awaiting_reply_anchor.discard(state.block_id)
            self._committed[key] = None
            if len(self._committed) > _MAX_DRAFT_BLOCKS:
                del self._committed[next(iter(self._committed))]

    def next_unkeyed_id(self, prefix: str) -> str:
        self._unkeyed_counter += 1
        return f"{prefix}_{self._unkeyed_counter}"

    def has_block(self, block_id: str | None, kind: TimelineDraftKind) -> bool:
        key = (block_id, kind)
        return key in self._blocks or key in self._committed

    def open_unkeyed_id(self, kind: TimelineDraftKind) -> str:
        block_id = self._open_unkeyed.get(kind)
        if block_id is None:
            block_id = self.next_unkeyed_id("live")
            self._open_unkeyed[kind] = block_id
        return block_id

    def activate_streaming(
        self,
        block_id: str,
        kind: TimelineDraftKind,
        *,
        now: datetime,
        enqueue: Callable[[str], None],
    ) -> None:
        previous = self._active_streaming.get(kind)
        if previous is not None and previous != block_id:
            _ = self.mark_done(previous, kind, now=now, enqueue=enqueue)
        self._active_streaming[kind] = block_id

    def register_pending(
        self,
        block_id: str,
        kind: TimelineDraftKind,
        *,
        now: datetime,
        call_key: str | None = None,
    ) -> DraftState | None:
        state = self._state_for(block_id, kind, now=now, call_key=call_key)
        if state is not None:
            self._active_streaming[kind] = block_id
        return state

    def emit(
        self,
        block_id: str | None,
        kind: TimelineDraftKind,
        text: str,
        *,
        replace: bool,
        now: datetime,
        enqueue: Callable[[str], None],
        done: bool | None = None,
        call_key: str | None = None,
        source: str | None = None,
        inbound_id: int | None = None,
        browser_send_id: str | None = None,
        is_error: bool | None = None,
    ) -> bool:
        state = self._state_for(block_id, kind, now=now, call_key=call_key)
        if state is None:
            return False
        self._apply_metadata(
            state,
            source=source,
            inbound_id=inbound_id,
            browser_send_id=browser_send_id,
            is_error=is_error,
        )
        completed = done is True and state.ended_at is None
        if completed:
            self._finish_block_timing(state, kind, block_id, now=now, call_key=call_key)
        if state.seq == 0 or completed:
            self._observe(state, initial=state.seq == 0)
        state.text = text if replace else state.text + text
        self._emit_chunks(
            state,
            block_id,
            kind,
            text,
            replace=replace,
            done=done,
            source=source,
            inbound_id=inbound_id,
            is_error=is_error,
            enqueue=enqueue,
        )
        if done is True and block_id is not None:
            self._clear_streaming_refs(kind, block_id)
        return True

    def confirm_reply(self, block_id: str, text: str) -> None:
        state = self._blocks.get((block_id, "reply"))
        if state is None or state.ended_at is None:
            return
        if state.confirmed_reply is not None and state.confirmed_reply.text == text:
            return
        state.confirmed_reply = _CompletedText(text, self._next_observation())
        self._awaiting_reply_anchor.add(block_id)
        self._observe(state, initial=False, reply_digest=reply_text_digest(text))

    def note_reply_block_completed(self, block_id: str) -> None:
        state = self._blocks.get((block_id, "reply"))
        if state is not None and state.reply_block_completed is None:
            state.reply_block_completed = _CompletedText(state.text, self._next_observation())
            self._awaiting_reply_anchor.add(block_id)

    def completed_reply_observations(
        self, mode: UserDeliveryMode
    ) -> dict[UUID, ObservedReplyOrder]:
        replies: dict[UUID, ObservedReplyOrder] = {}
        for (block, kind), state in self._blocks.items():
            if kind != "reply" or block is None or not state.done:
                continue
            if (observed := _observed_reply_order(state, mode)) is not None:
                replies[UUID(block)] = observed
        return replies

    def _anchor_completed_replies(self, block_id: str | None, kind: TimelineDraftKind) -> None:
        if not self._awaiting_reply_anchor or kind not in ("reasoning", "tool_call"):
            return
        if block_id is None or block_id.startswith("live_"):
            self._awaiting_reply_anchor.clear()
            return
        work = UUID(block_id)
        for reply in self._awaiting_reply_anchor:
            state = self._blocks.get((reply, "reply"))
            if state is not None:
                state.confirmed_reply = _with_work_anchor(state.confirmed_reply, work)
                state.reply_block_completed = _with_work_anchor(state.reply_block_completed, work)
        self._awaiting_reply_anchor.clear()

    def _next_observation(self) -> int:
        self._observation_order += 1
        return self._observation_order

    def _observe(
        self, state: DraftState, *, initial: bool, reply_digest: str | None = None
    ) -> None:
        if self._observations is None:
            return
        if state.block_id is None or state.block_id.startswith("live_"):
            if initial:
                self._observations.note_unkeyed(self.turn_id)
            return
        evicted = self._observations.observe(
            BlockIdentity(self.turn_id, state.kind, state.block_id),
            BlockObservation(state.started_at, state.ended_at, reply_digest),
            initial=initial,
        )
        if evicted is not None:
            logger.warning(
                "Evicted an unsealed runtime observation for turn {} and block {}",
                evicted.turn_id,
                evicted.block_id,
            )

    def _mark_done_key(
        self,
        block_id: str | None,
        kind: TimelineDraftKind,
        *,
        now: datetime,
        enqueue: Callable[[str], None],
        call_key: str | None = None,
    ) -> bool:
        state = self._blocks.get((block_id, kind))
        if state is None or state.done:
            return False
        if state.seq == 0:
            _ = self._blocks.pop((block_id, kind), None)
            if block_id is not None:
                self._clear_streaming_refs(kind, block_id)
            return False
        return self.emit(
            block_id,
            kind,
            "",
            replace=False,
            now=now,
            enqueue=enqueue,
            done=True,
            call_key=call_key,
        )

    def mark_done(
        self,
        block_id: str,
        kind: TimelineDraftKind,
        *,
        now: datetime,
        enqueue: Callable[[str], None],
        call_key: str | None = None,
    ) -> bool:
        return self._mark_done_key(block_id, kind, now=now, enqueue=enqueue, call_key=call_key)

    def close_open(
        self,
        *kinds: TimelineDraftKind,
        now: datetime,
        enqueue: Callable[[str], None],
    ) -> bool:
        changed = False
        for kind in kinds:
            unkeyed_id = self._open_unkeyed.pop(kind, None)
            active_id = self._active_streaming.pop(kind, None)
            open_ids = [
                block_id
                for (block_id, block_kind), state in list(self._blocks.items())
                if block_kind == kind and not state.done
            ]
            for block_id in dict.fromkeys(
                bid for bid in (unkeyed_id, active_id, *open_ids) if bid is not None
            ):
                if self._mark_done_key(block_id, kind, now=now, enqueue=enqueue):
                    changed = True
            if any(bid is None for bid in open_ids) and self._mark_done_key(
                None, kind, now=now, enqueue=enqueue
            ):
                changed = True
        return changed

    def close_all(self, *, now: datetime, enqueue: Callable[[str], None]) -> bool:
        return self.close_open(
            "reasoning", "tool_call", "tool_result", "reply", now=now, enqueue=enqueue
        )

    def snapshot(self) -> RuntimeDraftSnapshot:
        return RuntimeDraftSnapshot(
            epoch=self.epoch,
            context_id=self.context_id,
            turn_id=self.turn_id,
            blocks=tuple(
                state.snapshot_block(self.turn_id)
                for state in self._blocks.values()
                if state.seq > 0
            ),
        )

    async def sync_snapshot(
        self,
        bus: EventBus | None,
        *,
        force: bool,
        clock: Clock | None,
    ) -> None:
        if bus is None:
            return
        async with self._snapshot_lock:
            if self._snapshots_closed:
                return
            self._snapshot_dirty = True
            if clock is None or force or clock.monotonic() >= self._snapshot_due_at:
                await self._write_snapshot(bus, clock)
            elif self._trailing_snapshot is None or self._trailing_snapshot.done():
                if self._trailing_snapshot is not None:
                    self._trailing_snapshot.result()
                if self._snapshot_tasks is None:
                    self._snapshot_tasks = await asyncio.TaskGroup().__aenter__()
                self._trailing_snapshot = self._snapshot_tasks.create_task(
                    self._flush_snapshot_when_due(bus, clock),
                    name=f"timeline-snapshot-{self.agent_id}",
                )

    async def _write_snapshot(self, bus: EventBus, clock: Clock | None) -> None:
        if clock is not None:
            self._snapshot_due_at = clock.monotonic() + _SNAPSHOT_INTERVAL_S
        _ = await write_live_drafts(bus, self.agent_id, self.snapshot())
        self._snapshot_dirty = False

    async def _flush_snapshot_when_due(self, bus: EventBus, clock: Clock) -> None:
        while True:
            async with self._snapshot_lock:
                if self._snapshots_closed or not self._snapshot_dirty:
                    return
                remaining = self._snapshot_due_at - clock.monotonic()
                if remaining <= 0:
                    try:
                        await self._write_snapshot(bus, clock)
                    except Exception:
                        logger.opt(exception=True).warning(
                            "Trailing timeline snapshot failed for agent {}", self.agent_id
                        )
                    return
            await clock.asleep(remaining)

    async def stop_snapshots(self) -> None:
        self._snapshots_closed = True
        if self._trailing_snapshot is not None:
            _ = self._trailing_snapshot.cancel()
        if self._snapshot_tasks is not None:
            await self._snapshot_tasks.__aexit__(None, None, None)
            self._snapshot_tasks = None
        async with self._snapshot_lock:
            self._trailing_snapshot = None

    def _apply_metadata(
        self,
        state: DraftState,
        *,
        source: str | None,
        inbound_id: int | None,
        browser_send_id: str | None,
        is_error: bool | None,
    ) -> None:
        if source is not None:
            state.source = source
        if inbound_id is not None:
            state.inbound_id = inbound_id
        if state.kind == "input" and source == "user" and browser_send_id is not None:
            state.browser_send_id = parse_browser_send_id(browser_send_id)
        if is_error is not None:
            state.is_error = is_error

    def _finish_block_timing(
        self,
        state: DraftState,
        kind: TimelineDraftKind,
        block_id: str | None,
        *,
        now: datetime,
        call_key: str | None,
    ) -> None:
        if kind == "input":
            state.ended_at = state.started_at
            return
        state.ended_at = self.timing.finish(
            kind,
            state.started_at,
            now,
            call_key=call_key if call_key is not None else block_id,
        )

    def _emit_chunks(
        self,
        state: DraftState,
        block_id: str | None,
        kind: TimelineDraftKind,
        text: str,
        *,
        replace: bool,
        done: bool | None,
        source: str | None,
        inbound_id: int | None,
        is_error: bool | None,
        enqueue: Callable[[str], None],
    ) -> None:
        chunks = _chunk_text(text)
        last_idx = len(chunks) - 1
        started_wire = format_utc_ms(state.started_at)
        ended_wire = None if state.ended_at is None else format_utc_ms(state.ended_at)
        for idx, chunk in enumerate(chunks):
            state.seq += 1
            chunk_done = done if idx == last_idx else None
            if chunk_done is not None:
                state.done = chunk_done
            draft = TimelineDraft(
                agent_id=self.agent_id,
                epoch=self.epoch,
                context_id=self.context_id,
                turn_id=self.turn_id,
                block_id=block_id,
                kind=kind,
                delta_seq=str(state.seq),
                op="replace" if replace and idx == 0 else "append",
                text=chunk,
                started_at=started_wire,
                ended_at=ended_wire if chunk_done is True else None,
                done=chunk_done,
                source=source if idx == 0 else None,
                inbound_id=inbound_id if idx == 0 else None,
                browser_send_id=state.browser_send_id if idx == 0 else None,
                is_error=is_error if idx == last_idx else None,
            )
            enqueue(draft.model_dump_json())

    def _clear_streaming_refs(self, kind: TimelineDraftKind, block_id: str) -> None:
        if self._active_streaming.get(kind) == block_id:
            _ = self._active_streaming.pop(kind, None)
        if self._open_unkeyed.get(kind) == block_id:
            _ = self._open_unkeyed.pop(kind, None)

    def _evict_for(self, kind: TimelineDraftKind) -> bool:
        victim = select_eviction_key(
            ((key, state.kind, state.done) for key, state in self._blocks.items()), kind
        )
        if victim is None:
            return False
        _ = self._blocks.pop(victim, None)
        evicted_id, evicted_kind = victim
        if evicted_id is not None:
            self._clear_streaming_refs(evicted_kind, evicted_id)
            if evicted_kind == "reply":
                self._awaiting_reply_anchor.discard(evicted_id)
        return True

    def _state_for(
        self,
        block_id: str | None,
        kind: TimelineDraftKind,
        *,
        now: datetime,
        call_key: str | None = None,
    ) -> DraftState | None:
        key = (block_id, kind)
        if key in self._committed:
            return None
        state = self._blocks.get(key)
        if state is not None:
            return state
        if len(self._blocks) >= _MAX_DRAFT_BLOCKS and not self._evict_for(kind):
            return None
        if kind == "input":
            started_at, _ = self.timing.instant(now)
        else:
            started_at = self.timing.start_for(
                kind, call_key=call_key if call_key is not None else block_id
            )
        self._anchor_completed_replies(block_id, kind)
        state = DraftState(block_id=block_id, kind=kind, started_at=started_at)
        self._blocks[key] = state
        return state
