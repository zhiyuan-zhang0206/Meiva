from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from base.agents.runtime_events.live_drafts import (
    RuntimeDraftSnapshot,
    select_eviction_key,
    write_live_drafts,
)
from base.agents.runtime_events.timing import TurnTiming
from base.api_contracts.runtime_event import (
    ActiveDraftBlock,
    TimelineDraftKind,
    format_utc_ms,
    truncate_utc_ms,
)
from base.clock import Clock
from base.events.live.bus import EventBus
from base.events.live.projection import TimelineDraft

_CHUNK_SIZE = 16384
_MAX_DRAFT_BLOCKS = 512
_SNAPSHOT_INTERVAL_S = 0.5
_FALLBACK_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def now_utc(clock: Clock | None) -> datetime:
    return truncate_utc_ms(clock.now() if clock is not None else _FALLBACK_EPOCH)


def _chunk_text(text: str) -> list[str]:
    if not text:
        return [""]
    return [text[start : start + _CHUNK_SIZE] for start in range(0, len(text), _CHUNK_SIZE)]


@dataclass(slots=True)
class DraftState:
    block_id: str | None
    kind: TimelineDraftKind
    started_at: datetime
    ended_at: datetime | None = None
    seq: int = 0
    text: str = ""
    done: bool = False
    source: str | None = None
    inbound_id: int | None = None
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
            is_error=self.is_error,
        )


class LiveBlockTracker:
    def __init__(
        self,
        *,
        agent_id: int,
        epoch: int,
        context_id: str,
        turn_id: str,
        turn_started_at: datetime,
    ) -> None:
        self.agent_id = agent_id
        self.epoch = epoch
        self.context_id = context_id
        self.turn_id = turn_id
        self.timing = TurnTiming(turn_started_at)
        self._blocks: dict[tuple[str | None, TimelineDraftKind], DraftState] = {}
        self._open_unkeyed: dict[TimelineDraftKind, str] = {}
        self._active_streaming: dict[TimelineDraftKind, str | None] = {}
        self._unkeyed_counter = 0
        self._last_snapshot_at = 0.0

    def next_unkeyed_id(self, prefix: str) -> str:
        self._unkeyed_counter += 1
        return f"{prefix}_{self._unkeyed_counter}"

    def has_block(self, block_id: str | None, kind: TimelineDraftKind) -> bool:
        return (block_id, kind) in self._blocks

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
        is_error: bool | None = None,
    ) -> bool:
        state = self._state_for(block_id, kind, now=now, call_key=call_key)
        if state is None:
            return False
        self._apply_metadata(state, source=source, inbound_id=inbound_id, is_error=is_error)
        if done is True:
            self._finish_block_timing(state, kind, block_id, now=now, call_key=call_key)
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
        if not force and clock is not None:
            mono = clock.monotonic()
            if mono - self._last_snapshot_at < _SNAPSHOT_INTERVAL_S:
                return
            self._last_snapshot_at = mono
        elif clock is not None:
            self._last_snapshot_at = clock.monotonic()
        _ = await write_live_drafts(bus, self.agent_id, self.snapshot())

    def _apply_metadata(
        self,
        state: DraftState,
        *,
        source: str | None,
        inbound_id: int | None,
        is_error: bool | None,
    ) -> None:
        if source is not None:
            state.source = source
        if inbound_id is not None:
            state.inbound_id = inbound_id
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
        state = DraftState(block_id=block_id, kind=kind, started_at=started_at)
        self._blocks[key] = state
        return state
