from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout
from pydantic import ValidationError

from base.agents.history.timeline_item import TimelineItem
from base.agents.history.transcript_timeline.items import format_tool_use
from base.agents.history.transcript_timeline.sent import DELIVERABLE_KINDS, SentRow, row_item
from base.agents.incarnation.write_lease import lock_runtime_writer
from base.agents.runtime_events.live_drafts import (
    RuntimeDraftSnapshot,
    clear_live_drafts,
    write_live_drafts,
)
from base.api_contracts.runtime_event import ActiveDraftBlock, TimelineDraftKind
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import Clock
from base.db.rows import aquery_all, aquery_one
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.events.live.bus import EventBus
from base.events.live.projection import (
    EVENT_ADAPTER,
    ChatDelta,
    ChatStart,
    CodeDelta,
    CodeStart,
    CompactFinished,
    CompactionMode,
    CompactionStatus,
    CompactStarted,
    ExecOutput,
    ExecOutputChunk,
    ExecStart,
    ReasoningDelta,
    ReasoningStart,
    TimelineDraft,
)
from base.lm.harness import (
    AssistantText,
    BridgeEvent,
    ContextCompacted,
    InputInContext,
    ReasoningText,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnFaulted,
    TurnStarted,
)
from base.lm.harness import ReasoningDelta as HarnessReasoningDelta
from base.log import logger
from base.native_process.runtime_incarnation import (
    RuntimeIncarnation,
    RuntimeWriteLease,
    StaleIncarnationError,
)
from base.native_process.turn_identity import HostedTurnResources
from services.agent_runner.agent_host.runtime_timeline import (
    TimelineScope,
    active_scope,
    append_batches,
    external_input_turn_id,
    external_timeline_origin,
    timeline_id,
    turn_event,
)

_MAX_DRAFT_BLOCKS = 512
_CHUNK_SIZE = 16384
_SNAPSHOT_INTERVAL_S = 0.5
_INBOUND_LOOKUP_LIMIT = 50


def _chunk_text(text: str) -> list[str]:
    if not text:
        return [""]
    return [text[start : start + _CHUNK_SIZE] for start in range(0, len(text), _CHUNK_SIZE)]


_NATIVE_START_KINDS: dict[type, TimelineDraftKind] = {
    ReasoningStart: "reasoning",
    CodeStart: "tool_call",
    ExecStart: "tool_result",
}
_NATIVE_DELTA_KINDS: dict[type, TimelineDraftKind] = {
    ChatDelta: "reply",
    ReasoningDelta: "reasoning",
    CodeDelta: "tool_call",
}


class NativeDrafts:
    def __init__(
        self, scope: TimelineScope, lease: RuntimeWriteLease, resources: HostedTurnResources
    ) -> None:
        self._scope = scope
        self._lease = lease
        self._resources = resources
        self._turn: int | None = None
        self._deltas: dict[str, tuple[TimelineDraftKind, int]] = {}

    def __call__(self, payload: str, enqueue: Callable[[str], None]) -> None:
        current = self._resources.native_turn
        if current is None:
            return
        if self._turn != current.turn:
            self._turn = current.turn
            self._deltas.clear()
        try:
            event = EVENT_ADAPTER.validate_json(payload)
        except ValidationError:
            return
        turn = timeline_id(str(self._lease.id), str(current.turn))
        self._dispatch(event, turn, enqueue)

    def _dispatch(self, event: object, turn: UUID, enqueue: Callable[[str], None]) -> None:
        if isinstance(event, ChatStart):
            _ = self._register(event.item_id, "reply")
        elif isinstance(event, (ReasoningStart, CodeStart, ExecStart)):
            self._start_block(
                event.agent_id, turn, event.item_id, _NATIVE_START_KINDS[type(event)], enqueue
            )
        elif isinstance(event, (ChatDelta, ReasoningDelta, CodeDelta)):
            self._emit_text(
                event.agent_id,
                turn,
                event.item_id,
                _NATIVE_DELTA_KINDS[type(event)],
                event.content,
                enqueue,
            )
        elif isinstance(event, ExecOutputChunk):
            self._emit_exec_chunk(event, turn, enqueue)
        elif isinstance(event, ExecOutput):
            self._finish_exec(event.agent_id, turn, event.item_id, event.content, enqueue)

    def _emit_exec_chunk(
        self, event: ExecOutputChunk, turn: UUID, enqueue: Callable[[str], None]
    ) -> None:
        if event.keepalive:
            if event.item_id not in self._deltas:
                self._start_block(event.agent_id, turn, event.item_id, "tool_result", enqueue)
            return
        self._emit_text(event.agent_id, turn, event.item_id, "tool_result", event.content, enqueue)

    def _register(self, item_id: str, kind: TimelineDraftKind) -> bool:
        if item_id in self._deltas:
            return False
        if len(self._deltas) >= _MAX_DRAFT_BLOCKS:
            return False
        self._deltas[item_id] = (kind, 0)
        return True

    def _start_block(
        self,
        agent_id: int,
        turn: UUID,
        item_id: str,
        kind: TimelineDraftKind,
        enqueue: Callable[[str], None],
    ) -> None:
        if not self._register(item_id, kind):
            return
        self._deltas[item_id] = (kind, 1)
        signal = TimelineDraft(
            agent_id=agent_id,
            epoch=self._scope.epoch,
            context_id=str(self._scope.context_id),
            turn_id=str(turn),
            block_id=str(timeline_id(str(turn), item_id)),
            kind=kind,
            delta_seq="1",
            op="append",
            text="",
        )
        enqueue(signal.model_dump_json())

    def _emit_text(
        self,
        agent_id: int,
        turn: UUID,
        item_id: str,
        kind: TimelineDraftKind,
        content: str,
        enqueue: Callable[[str], None],
    ) -> None:
        entry = self._deltas.get(item_id)
        if entry is None:
            return
        recorded_kind, sequence = entry
        if recorded_kind != kind:
            return
        for start in range(0, len(content), _CHUNK_SIZE):
            sequence += 1
            signal = TimelineDraft(
                agent_id=agent_id,
                epoch=self._scope.epoch,
                context_id=str(self._scope.context_id),
                turn_id=str(turn),
                block_id=str(timeline_id(str(turn), item_id)),
                kind=kind,
                delta_seq=str(sequence),
                op="append",
                text=content[start : start + _CHUNK_SIZE],
            )
            enqueue(signal.model_dump_json())
        self._deltas[item_id] = (kind, sequence)

    def _finish_exec(
        self,
        agent_id: int,
        turn: UUID,
        item_id: str,
        content: str,
        enqueue: Callable[[str], None],
    ) -> None:
        entry = self._deltas.get(item_id)
        if entry is None:
            if not self._register(item_id, "tool_result"):
                return
            sequence = 0
        else:
            recorded_kind, sequence = entry
            if recorded_kind != "tool_result":
                return
        chunks = _chunk_text(content)
        last_idx = len(chunks) - 1
        for idx, chunk in enumerate(chunks):
            sequence += 1
            signal = TimelineDraft(
                agent_id=agent_id,
                epoch=self._scope.epoch,
                context_id=str(self._scope.context_id),
                turn_id=str(turn),
                block_id=str(timeline_id(str(turn), item_id)),
                kind="tool_result",
                delta_seq=str(sequence),
                op="replace" if idx == 0 else "append",
                text=chunk,
                done=True if idx == last_idx else None,
            )
            enqueue(signal.model_dump_json())
        self._deltas[item_id] = ("tool_result", sequence)


@dataclass(frozen=True)
class _BindingGeneration:
    process_generation: int


@dataclass(frozen=True)
class _ExternalTurn:
    bridge_id: str
    scope: TimelineScope
    event_id: UUID
    origin: str


@dataclass(slots=True)
class _DraftState:
    block_id: str | None
    kind: TimelineDraftKind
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
            done=self.done,
            source=self.source,
            inbound_id=self.inbound_id,
            is_error=self.is_error,
        )


class ExternalDrafts:
    def __init__(
        self,
        pool: AsyncConnectionSource,
        incarnation: RuntimeIncarnation,
        mode: UserDeliveryMode,
        enqueue: Callable[[str], None],
        hint: Callable[[int, int], Awaitable[None]] | None,
        *,
        bus: EventBus | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._pool = pool
        self._incarnation = incarnation
        self._mode = mode
        self._enqueue = enqueue
        self._hint = hint
        self._bus = bus
        self._clock = clock
        self._turn: _ExternalTurn | None = None
        self._ended = False
        self._blocks: dict[tuple[str | None, TimelineDraftKind], _DraftState] = {}
        self._open_unkeyed: dict[TimelineDraftKind, str] = {}
        self._active_streaming: dict[TimelineDraftKind, str | None] = {}
        self._streamed_blocks: dict[TimelineDraftKind, set[str]] = {}
        self._emitted_inbounds: set[int] = set()
        self._unkeyed_counter = 0
        self._compact_counter = 0
        self._last_snapshot_at = 0.0

    async def observe(self, event: BridgeEvent, session_id: str | None) -> None:
        lease = self._incarnation.write_lease
        if (
            lease is None
            or lease.epoch is None
            or lease.harness == "meiva"
            or not session_id
            or (lease.session_id is not None and lease.session_id != session_id)
        ):
            return
        if isinstance(event, TurnStarted):
            await self._open(lease, event, session_id)
            return
        if isinstance(event, InputInContext):
            await self._on_input_in_context(event)
            return
        if isinstance(event, ContextCompacted):
            self._on_compacted(event)
            return
        force_sync = self._apply_turn_event(event)
        if force_sync is not None:
            await self._sync_snapshot(force=force_sync)

    def _apply_turn_event(self, event: BridgeEvent) -> bool | None:
        if isinstance(event, TextDelta):
            self._on_delta(event, kind="reply")
            return False
        if isinstance(event, HarnessReasoningDelta):
            self._on_delta(event, kind="reasoning")
            return False
        if isinstance(event, ReasoningText):
            self._on_complete_text(event.turn_id, event.text, kind="reasoning")
            return True
        if isinstance(event, AssistantText):
            self._on_complete_text(event.turn_id, event.text, kind="reply")
            return True
        if isinstance(event, ToolUse):
            self._on_tool_use(event)
            return True
        if isinstance(event, ToolResult):
            self._on_tool_result(event)
            return True
        if (
            isinstance(event, (TurnCompleted, TurnFaulted))
            and self._turn is not None
            and self._turn.bridge_id == event.turn_id
        ):
            self._close_open_unkeyed("reasoning", "reply")
            self._ended = True
            return True
        return None

    async def _open(self, lease: RuntimeWriteLease, event: TurnStarted, session_id: str) -> None:
        if self._turn is not None and self._turn.bridge_id == event.turn_id:
            return
        agent = self._incarnation.agent_id
        previous = self._turn
        try:
            async with async_write_transaction(self._pool) as conn:
                scope = await active_scope(conn, agent, self._mode)
                if scope is None or scope.epoch != lease.epoch:
                    return
                _ = await lock_runtime_writer(conn, self._incarnation)
                if await active_scope(conn, agent, self._mode) != scope:
                    return
                origin = external_timeline_origin(scope.epoch, lease.harness, session_id)
                generation = await _binding_generation(
                    conn, agent, scope.epoch, lease.harness, session_id, fallback=event.generation
                )
                turn_id = _live_turn_id(lease.harness, event, origin, generation)
                turn = _ExternalTurn(event.turn_id, scope, turn_id, origin)
                head = await self._stage(conn, turn, boundary="opened", previous=previous)
                input_items = await _load_input_items(conn, agent, event.keys) if event.keys else []
            self._reset_turn(turn)
            for item in input_items:
                _ = self._emit_input(turn, item)
            await self._sync_snapshot(force=True)
            await self._publish(head)
        except (DatabaseError, PoolTimeout, StaleIncarnationError) as exc:
            logger.debug("External timeline turn open deferred: {}", type(exc).__name__)

    def _reset_turn(self, turn: _ExternalTurn | None) -> None:
        self._turn = turn
        self._ended = False
        self._blocks.clear()
        self._open_unkeyed.clear()
        self._active_streaming.clear()
        self._streamed_blocks.clear()
        self._emitted_inbounds.clear()
        self._unkeyed_counter = 0
        self._compact_counter = 0
        self._last_snapshot_at = 0.0

    async def _on_input_in_context(self, event: InputInContext) -> None:
        turn = self._turn
        if turn is None or self._ended or turn.bridge_id != event.turn_id:
            return
        try:
            async with self._pool.connection() as conn:
                items = await _load_input_items(conn, self._incarnation.agent_id, (event.key,))
        except (DatabaseError, PoolTimeout):
            return
        changed = False
        for item in items:
            if self._emit_input(turn, item):
                changed = True
        if changed:
            await self._sync_snapshot(force=True)

    def _emit_input(self, turn: _ExternalTurn, item: TimelineItem) -> bool:
        if item.kind != "inbound_chat" or not item.payload:
            return False
        if item.inbound_id is not None and item.inbound_id in self._emitted_inbounds:
            return False
        if item.inbound_id is not None:
            self._emitted_inbounds.add(item.inbound_id)
            block_id = f"live_input_{item.inbound_id}"
        else:
            block_id = self._next_unkeyed_id("live_input")
        self._emit_replace(
            turn,
            block_id,
            "input",
            item.payload,
            done=True,
            source=item.source,
            inbound_id=item.inbound_id,
        )
        return True

    def _on_delta(
        self,
        event: TextDelta | HarnessReasoningDelta,
        *,
        kind: TimelineDraftKind,
    ) -> None:
        turn = self._turn
        if turn is None or self._ended or turn.bridge_id != event.turn_id or not event.text:
            return
        other: TimelineDraftKind = "reply" if kind == "reasoning" else "reasoning"
        self._close_open_unkeyed(other)
        if event.block is not None:
            block_id = str(timeline_id(turn.origin, event.block))
        elif (block_id := self._open_unkeyed.get(kind)) is None:
            block_id = self._next_unkeyed_id("live")
            self._open_unkeyed[kind] = block_id
        previous = self._active_streaming.get(kind)
        if previous is not None and previous != block_id:
            self._mark_done(turn, previous, kind)
        self._active_streaming[kind] = block_id
        self._streamed_blocks.setdefault(kind, set()).add(block_id)
        self._emit_append(turn, block_id, kind, event.text)

    def _on_complete_text(
        self,
        bridge_turn_id: str,
        text: str,
        *,
        kind: TimelineDraftKind,
    ) -> None:
        turn = self._turn
        if turn is None or self._ended or turn.bridge_id != bridge_turn_id:
            return
        self._close_open_unkeyed(kind)
        streamed = self._streamed_blocks.get(kind)
        if streamed:
            _ = streamed.pop()
            return
        if not text:
            return
        block_id = self._next_unkeyed_id("live")
        self._emit_replace(turn, block_id, kind, text, done=True)

    def _on_tool_use(self, event: ToolUse) -> None:
        turn = self._turn
        if (
            turn is None
            or self._ended
            or turn.bridge_id != event.turn_id
            or event.parent_tool_use_id is not None
        ):
            return
        self._close_open_unkeyed("reasoning", "reply")
        self._streamed_blocks.clear()
        block_id = (
            str(timeline_id(turn.origin, event.tool_use_id))
            if event.tool_use_id
            else self._next_unkeyed_id("live_tool")
        )
        source = event.name if event.name and event.name != "execute_code" else None
        rendered = format_tool_use(event.name, event.tool_input)
        self._emit_replace(turn, block_id, "tool_call", rendered, done=True, source=source)
        self._emit_append(turn, block_id, "tool_result", "", done=False)

    def _on_tool_result(self, event: ToolResult) -> None:
        turn = self._turn
        if (
            turn is None
            or self._ended
            or turn.bridge_id != event.turn_id
            or event.parent_tool_use_id is not None
        ):
            return
        block_id = (
            str(timeline_id(turn.origin, event.tool_use_id))
            if event.tool_use_id
            else self._next_unkeyed_id("live_tool")
        )
        self._emit_replace(
            turn,
            block_id,
            "tool_result",
            event.content,
            done=True,
            is_error=event.is_error,
        )

    def _on_compacted(self, event: ContextCompacted) -> None:
        turn = self._turn
        if turn is None or self._ended:
            return
        if event.turn_id is not None and event.turn_id != turn.bridge_id:
            return
        self._compact_counter += 1
        compact_id = f"external:{turn.event_id}:{self._compact_counter}"
        stamp = (
            self._clock.now().isoformat()
            if self._clock is not None
            else "1970-01-01T00:00:00+00:00"
        )
        agent = self._incarnation.agent_id
        self._enqueue(
            CompactStarted(
                agent_id=agent,
                compact_id=compact_id,
                started_at=stamp,
                mode=CompactionMode.AUTO,
            ).model_dump_json()
        )
        self._enqueue(
            CompactFinished(
                agent_id=agent,
                compact_id=compact_id,
                status=CompactionStatus.SUCCESS,
                finished_at=stamp,
            ).model_dump_json()
        )

    def _close_open_unkeyed(self, *kinds: TimelineDraftKind) -> None:
        turn = self._turn
        if turn is None:
            return
        for kind in kinds:
            unkeyed_id = self._open_unkeyed.pop(kind, None)
            active_id = self._active_streaming.pop(kind, None)
            for block_id in dict.fromkeys(
                bid for bid in (unkeyed_id, active_id) if bid is not None
            ):
                self._mark_done(turn, block_id, kind)

    def _mark_done(self, turn: _ExternalTurn, block_id: str, kind: TimelineDraftKind) -> None:
        state = self._blocks.get((block_id, kind))
        if state is not None and not state.done:
            self._emit_append(turn, block_id, kind, "", done=True)

    def _next_unkeyed_id(self, prefix: str) -> str:
        self._unkeyed_counter += 1
        return f"{prefix}_{self._unkeyed_counter}"

    def _state_for(self, block_id: str | None, kind: TimelineDraftKind) -> _DraftState | None:
        key = (block_id, kind)
        state = self._blocks.get(key)
        if state is not None:
            return state
        if len(self._blocks) >= _MAX_DRAFT_BLOCKS:
            return None
        state = _DraftState(block_id=block_id, kind=kind)
        self._blocks[key] = state
        return state

    def _emit_append(
        self,
        turn: _ExternalTurn,
        block_id: str | None,
        kind: TimelineDraftKind,
        text: str,
        *,
        done: bool | None = None,
    ) -> None:
        state = self._state_for(block_id, kind)
        if state is None:
            return
        chunks = _chunk_text(text)
        last_idx = len(chunks) - 1
        for idx, chunk in enumerate(chunks):
            state.seq += 1
            state.text += chunk
            chunk_done = done if idx == last_idx else None
            if chunk_done is not None:
                state.done = chunk_done
            draft = TimelineDraft(
                agent_id=self._incarnation.agent_id,
                epoch=turn.scope.epoch,
                context_id=str(turn.scope.context_id),
                turn_id=str(turn.event_id),
                block_id=block_id,
                kind=kind,
                delta_seq=str(state.seq),
                op="append",
                text=chunk,
                done=chunk_done,
            )
            self._enqueue(draft.model_dump_json())

    def _emit_replace(
        self,
        turn: _ExternalTurn,
        block_id: str | None,
        kind: TimelineDraftKind,
        text: str,
        *,
        done: bool | None = None,
        source: str | None = None,
        inbound_id: int | None = None,
        is_error: bool | None = None,
    ) -> None:
        state = self._state_for(block_id, kind)
        if state is None:
            return
        if source is not None:
            state.source = source
        if inbound_id is not None:
            state.inbound_id = inbound_id
        if is_error is not None:
            state.is_error = is_error
        chunks = _chunk_text(text)
        last_idx = len(chunks) - 1
        state.text = text
        for idx, chunk in enumerate(chunks):
            state.seq += 1
            chunk_done = done if idx == last_idx else None
            if chunk_done is not None:
                state.done = chunk_done
            draft = TimelineDraft(
                agent_id=self._incarnation.agent_id,
                epoch=turn.scope.epoch,
                context_id=str(turn.scope.context_id),
                turn_id=str(turn.event_id),
                block_id=block_id,
                kind=kind,
                delta_seq=str(state.seq),
                op="replace" if idx == 0 else "append",
                text=chunk,
                done=chunk_done,
                source=source if idx == 0 else None,
                inbound_id=inbound_id if idx == 0 else None,
                is_error=is_error if idx == last_idx else None,
            )
            self._enqueue(draft.model_dump_json())

    async def _sync_snapshot(self, *, force: bool) -> None:
        if self._bus is None or self._turn is None:
            return
        if not force and self._clock is not None:
            now = self._clock.monotonic()
            if now - self._last_snapshot_at < _SNAPSHOT_INTERVAL_S:
                return
            self._last_snapshot_at = now
        elif self._clock is not None:
            self._last_snapshot_at = self._clock.monotonic()
        turn = self._turn
        turn_id = str(turn.event_id)
        snapshot = RuntimeDraftSnapshot(
            epoch=turn.scope.epoch,
            context_id=str(turn.scope.context_id),
            turn_id=turn_id,
            blocks=tuple(
                state.snapshot_block(turn_id) for state in self._blocks.values() if state.seq > 0
            ),
        )
        _ = await write_live_drafts(self._bus, self._incarnation.agent_id, snapshot)

    async def finish(self, *, force: bool = False) -> None:
        turn = self._turn
        if turn is not None and not self._ended and not force:
            return
        if self._bus is not None:
            _ = await clear_live_drafts(self._bus, self._incarnation.agent_id)
        if turn is None:
            return
        try:
            async with async_write_transaction(self._pool) as conn:
                _ = await lock_runtime_writer(conn, self._incarnation)
                if await active_scope(conn, self._incarnation.agent_id, self._mode) != turn.scope:
                    return
                head = await self._stage(conn, turn, boundary="ended")
            await self._publish(head)
        except (DatabaseError, PoolTimeout, StaleIncarnationError) as exc:
            logger.debug("External timeline turn end deferred: {}", type(exc).__name__)
        finally:
            self._reset_turn(None)

    async def _stage(
        self,
        conn: AsyncConnection,
        turn: _ExternalTurn,
        *,
        boundary: Literal["opened", "ended"],
        previous: _ExternalTurn | None = None,
    ) -> int | None:
        agent, epoch, ctx = self._incarnation.agent_id, turn.scope.epoch, turn.scope.context_id
        current = turn_event(agent, epoch, ctx, turn.event_id, boundary=boundary)
        close_prev = (
            boundary == "opened"
            and previous is not None
            and previous.scope == turn.scope
            and previous.event_id != turn.event_id
        )
        events = (
            (turn_event(agent, epoch, ctx, previous.event_id, boundary="ended"), current)
            if close_prev and previous is not None
            else (current,)
        )
        return await append_batches(conn, self._incarnation, epoch, ctx, events, ())

    async def _publish(self, head: int | None) -> None:
        if head is not None and self._hint is not None:
            await self._hint(self._incarnation.agent_id, head)


async def _binding_generation(
    conn: AsyncConnection,
    agent_id: int,
    epoch: int,
    harness: str,
    session_id: str,
    *,
    fallback: int,
) -> int:
    row = await aquery_one(
        conn,
        _BindingGeneration,
        "SELECT process_generation FROM runtime_record_bindings "
        "WHERE agent_id=%s AND epoch=%s AND harness=%s "
        "AND state IN ('launch_pending', 'active') AND (session_id IS NULL OR session_id=%s)",
        (agent_id, epoch, harness, session_id),
    )
    return row.process_generation if row is not None else fallback


def _live_turn_id(harness: str, event: TurnStarted, origin: str, generation: int) -> UUID:
    if harness == "codex" and event.provider_turn_id:
        return timeline_id(origin, event.provider_turn_id)
    if harness != "codex" and event.keys:
        return external_input_turn_id(origin, generation, event.keys[0])
    return timeline_id(origin, f"live/{generation}/{event.turn_id}")


async def _load_input_items(
    conn: AsyncConnection, agent_id: int, keys: Sequence[str]
) -> list[TimelineItem]:
    wanted = set(keys)
    if not wanted:
        return []
    rows = await aquery_all(
        conn,
        SentRow,
        "SELECT id, agent_id, kind, source, content, payload, created_at, claimed_at "
        "FROM inbound_messages WHERE agent_id=%s AND kind=ANY(%s) AND claimed_at IS NOT NULL "
        "ORDER BY created_at DESC, id DESC LIMIT %s",
        (agent_id, list(DELIVERABLE_KINDS), _INBOUND_LOOKUP_LIMIT),
    )
    return [
        item
        for row in reversed(rows)
        if any(key in wanted for key in row.input_keys) and (item := row_item(row)) is not None
    ]
