from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout

from base.agents.history.timeline_item import TimelineItem
from base.agents.history.transcript_timeline.items import format_tool_use
from base.agents.history.transcript_timeline.sent import DELIVERABLE_KINDS, SentRow, row_item
from base.agents.incarnation.write_lease import lock_runtime_writer
from base.agents.runtime_events.live_drafts import clear_live_drafts
from base.api_contracts.runtime_event import TimelineDraftKind
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import Clock
from base.db.rows import aquery_all, aquery_one
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.events.live.bus import EventBus
from base.events.live.projection import (
    CompactFinished,
    CompactionMode,
    CompactionStatus,
    CompactStarted,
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
from services.agent_runner.agent_host.runtime_timeline import (
    TimelineScope,
    active_scope,
    append_batches,
    external_input_turn_id,
    external_timeline_origin,
    timeline_id,
    turn_event,
)
from services.agent_runner.agent_host.timeline.live_tracker import LiveBlockTracker
from services.agent_runner.agent_host.timeline.live_tracker import now_utc as _now_utc
from services.agent_runner.agent_host.timeline.native_drafts import NativeDrafts as NativeDrafts

_INBOUND_LOOKUP_LIMIT = 50


@dataclass(frozen=True)
class _BindingGeneration:
    process_generation: int


@dataclass(frozen=True)
class _ExternalTurn:
    bridge_id: str
    scope: TimelineScope
    event_id: UUID
    origin: str
    started_at: datetime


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
        self._tracker: LiveBlockTracker | None = None
        self._ended = False
        self._ended_at: datetime | None = None
        self._streamed_blocks: dict[TimelineDraftKind, set[str]] = {}
        self._emitted_inbounds: set[int] = set()
        self._compact_counter = 0

    async def observe(self, event: BridgeEvent, session_id: str | None) -> None:
        lease = self._eligible_lease(event, session_id)
        if lease is None or not session_id:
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
        if force_sync is not None and self._tracker is not None:
            await self._tracker.sync_snapshot(self._bus, force=force_sync, clock=self._clock)

    def _eligible_lease(
        self, event: BridgeEvent, session_id: str | None
    ) -> RuntimeWriteLease | None:
        lease = self._incarnation.write_lease
        if lease is not None and lease.harness == "meiva":
            return None
        reason = _ineligible_reason(lease, session_id)
        if reason is None:
            return lease
        if isinstance(event, TurnStarted):
            logger.warning(
                "External timeline turn open skipped for agent {} epoch {}: {}",
                self._incarnation.agent_id,
                None if lease is None else lease.epoch,
                reason,
            )
        return None

    def _apply_turn_event(self, event: BridgeEvent) -> bool | None:
        now = _now_utc(self._clock)
        if isinstance(event, TextDelta):
            self._on_delta(event, kind="reply", now=now)
            return False
        if isinstance(event, HarnessReasoningDelta):
            self._on_delta(event, kind="reasoning", now=now)
            return False
        if isinstance(event, ReasoningText):
            self._on_complete_text(event.turn_id, event.text, kind="reasoning", now=now)
            return True
        if isinstance(event, AssistantText):
            self._on_complete_text(event.turn_id, event.text, kind="reply", now=now)
            return True
        if isinstance(event, ToolUse):
            self._on_tool_use(event, now=now)
            return True
        if isinstance(event, ToolResult):
            self._on_tool_result(event, now=now)
            return True
        if (
            isinstance(event, (TurnCompleted, TurnFaulted))
            and self._turn is not None
            and self._tracker is not None
            and self._turn.bridge_id == event.turn_id
        ):
            _ = self._tracker.close_all(now=now, enqueue=self._enqueue)
            self._ended = True
            self._ended_at = max(self._tracker.timing.cursor, now)
            return True
        return None

    def _previous_turn_end(self, previous: _ExternalTurn | None, opened_at: datetime) -> datetime:
        candidate = (
            self._ended_at
            or (self._tracker.timing.cursor if self._tracker is not None else None)
            or (previous.started_at if previous is not None else None)
        )
        return max(candidate, opened_at) if candidate is not None else opened_at

    async def _stage_opened_turn(
        self,
        lease: RuntimeWriteLease,
        event: TurnStarted,
        session_id: str,
        *,
        opened_at: datetime,
        previous: _ExternalTurn | None,
    ) -> tuple[_ExternalTurn, int | None, list[TimelineItem]] | None:
        agent = self._incarnation.agent_id
        prev_end = self._previous_turn_end(previous, opened_at)
        async with async_write_transaction(self._pool) as conn:
            _ = await lock_runtime_writer(conn, self._incarnation)
            scope = await active_scope(conn, agent, self._mode)
            if scope is None or lease.epoch is None:
                return None
            if scope.epoch > lease.epoch:
                logger.warning(
                    "External timeline turn open skipped for agent {} epoch {}: active stream epoch {} is ahead of lease",
                    agent,
                    lease.epoch,
                    scope.epoch,
                )
                return None
            origin = external_timeline_origin(lease.epoch, lease.harness, session_id)
            if scope.epoch != lease.epoch:
                scope = TimelineScope(
                    lease.epoch, timeline_id(origin, "context"), scope.mode, scope.reference_ready
                )
            generation = await _binding_generation(
                conn, agent, scope.epoch, lease.harness, session_id, fallback=event.generation
            )
            turn_id = _live_turn_id(lease.harness, event, origin, generation)
            turn = _ExternalTurn(event.turn_id, scope, turn_id, origin, opened_at)
            head = await self._stage(
                conn,
                turn,
                boundary="opened",
                at=opened_at,
                previous=previous,
                previous_ended_at=prev_end,
            )
            input_items = await _load_input_items(conn, agent, event.keys) if event.keys else []
        return turn, head, input_items

    async def _open(self, lease: RuntimeWriteLease, event: TurnStarted, session_id: str) -> None:
        if self._turn is not None and self._turn.bridge_id == event.turn_id:
            return
        opened_at = _now_utc(self._clock)
        try:
            staged = await self._stage_opened_turn(
                lease, event, session_id, opened_at=opened_at, previous=self._turn
            )
            if staged is None:
                return
            turn, head, input_items = staged
            self._reset_turn(turn)
            for item in input_items:
                _ = self._emit_input(item, now=opened_at)
            if self._tracker is not None:
                await self._tracker.sync_snapshot(self._bus, force=True, clock=self._clock)
            await self._publish(head)
        except (DatabaseError, PoolTimeout, StaleIncarnationError) as exc:
            logger.warning("External timeline turn open deferred: {}", type(exc).__name__)

    def _reset_turn(self, turn: _ExternalTurn | None) -> None:
        self._turn = turn
        self._tracker = (
            LiveBlockTracker(
                agent_id=self._incarnation.agent_id,
                epoch=turn.scope.epoch,
                context_id=str(turn.scope.context_id),
                turn_id=str(turn.event_id),
                turn_started_at=turn.started_at,
            )
            if turn is not None
            else None
        )
        self._ended = False
        self._ended_at = None
        self._streamed_blocks.clear()
        self._emitted_inbounds.clear()
        self._compact_counter = 0

    async def _on_input_in_context(self, event: InputInContext) -> None:
        turn = self._turn
        tracker = self._tracker
        if turn is None or tracker is None or self._ended or turn.bridge_id != event.turn_id:
            return
        try:
            async with self._pool.connection() as conn:
                items = await _load_input_items(conn, self._incarnation.agent_id, (event.key,))
        except (DatabaseError, PoolTimeout):
            return
        now = _now_utc(self._clock)
        changed = False
        for item in items:
            if self._emit_input(item, now=now):
                changed = True
        if changed:
            await tracker.sync_snapshot(self._bus, force=True, clock=self._clock)

    def _emit_input(self, item: TimelineItem, *, now: datetime) -> bool:
        tracker = self._tracker
        if tracker is None or item.kind != "inbound_chat" or not item.payload:
            return False
        if item.inbound_id is not None and item.inbound_id in self._emitted_inbounds:
            return False
        _ = tracker.close_open("reasoning", "reply", now=now, enqueue=self._enqueue)
        block_id = (
            f"live_input_{item.inbound_id}"
            if item.inbound_id is not None
            else tracker.next_unkeyed_id("live_input")
        )
        emitted = tracker.emit(
            block_id,
            "input",
            item.payload,
            replace=True,
            done=True,
            now=now,
            enqueue=self._enqueue,
            source=item.source,
            inbound_id=item.inbound_id,
        )
        if emitted and item.inbound_id is not None:
            self._emitted_inbounds.add(item.inbound_id)
        return emitted

    def _on_delta(
        self,
        event: TextDelta | HarnessReasoningDelta,
        *,
        kind: TimelineDraftKind,
        now: datetime,
    ) -> None:
        turn = self._turn
        tracker = self._tracker
        if (
            turn is None
            or tracker is None
            or self._ended
            or turn.bridge_id != event.turn_id
            or not event.text
        ):
            return
        other: TimelineDraftKind = "reply" if kind == "reasoning" else "reasoning"
        _ = tracker.close_open(other, now=now, enqueue=self._enqueue)
        block_id = (
            str(timeline_id(turn.origin, event.block))
            if event.block is not None
            else tracker.open_unkeyed_id(kind)
        )
        tracker.activate_streaming(block_id, kind, now=now, enqueue=self._enqueue)
        self._streamed_blocks.setdefault(kind, set()).add(block_id)
        _ = tracker.emit(block_id, kind, event.text, replace=False, now=now, enqueue=self._enqueue)

    def _on_complete_text(
        self,
        bridge_turn_id: str,
        text: str,
        *,
        kind: TimelineDraftKind,
        now: datetime,
    ) -> None:
        turn = self._turn
        tracker = self._tracker
        if turn is None or tracker is None or self._ended or turn.bridge_id != bridge_turn_id:
            return
        _ = tracker.close_open(kind, now=now, enqueue=self._enqueue)
        streamed = self._streamed_blocks.get(kind)
        if streamed:
            _ = streamed.pop()
            return
        if not text:
            return
        block_id = tracker.next_unkeyed_id("live")
        _ = tracker.emit(
            block_id, kind, text, replace=True, done=True, now=now, enqueue=self._enqueue
        )

    def _on_tool_use(self, event: ToolUse, *, now: datetime) -> None:
        turn = self._turn
        tracker = self._tracker
        if (
            turn is None
            or tracker is None
            or self._ended
            or turn.bridge_id != event.turn_id
            or event.parent_tool_use_id is not None
        ):
            return
        _ = tracker.close_open("reasoning", "reply", now=now, enqueue=self._enqueue)
        self._streamed_blocks.clear()
        block_id = (
            str(timeline_id(turn.origin, event.tool_use_id))
            if event.tool_use_id
            else tracker.next_unkeyed_id("live_tool")
        )
        source = event.name if event.name and event.name != "execute_code" else None
        rendered = format_tool_use(event.name, event.tool_input)
        _ = tracker.emit(
            block_id,
            "tool_call",
            rendered,
            replace=True,
            done=True,
            now=now,
            enqueue=self._enqueue,
            call_key=block_id,
            source=source,
        )
        _ = tracker.emit(
            block_id,
            "tool_result",
            "",
            replace=False,
            done=False,
            now=now,
            enqueue=self._enqueue,
            call_key=block_id,
        )

    def _on_tool_result(self, event: ToolResult, *, now: datetime) -> None:
        turn = self._turn
        tracker = self._tracker
        if (
            turn is None
            or tracker is None
            or self._ended
            or turn.bridge_id != event.turn_id
            or event.parent_tool_use_id is not None
        ):
            return
        block_id = (
            str(timeline_id(turn.origin, event.tool_use_id))
            if event.tool_use_id
            else tracker.next_unkeyed_id("live_tool")
        )
        _ = tracker.emit(
            block_id,
            "tool_result",
            event.content,
            replace=True,
            done=True,
            now=now,
            enqueue=self._enqueue,
            call_key=block_id,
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

    def close_open_blocks(self) -> bool:
        tracker = self._tracker
        if tracker is None:
            return False
        return tracker.close_all(now=_now_utc(self._clock), enqueue=self._enqueue)

    async def finish(self, *, force: bool = False) -> None:
        turn = self._turn
        tracker = self._tracker
        if turn is not None and not self._ended and not force:
            return
        now = _now_utc(self._clock)
        if tracker is not None and not self._ended:
            _ = tracker.close_all(now=now, enqueue=self._enqueue)
        if self._bus is not None:
            _ = await clear_live_drafts(self._bus, self._incarnation.agent_id)
        if turn is None:
            return
        ended_at = self._ended_at or (
            max(tracker.timing.cursor, now) if tracker is not None else max(turn.started_at, now)
        )
        try:
            async with async_write_transaction(self._pool) as conn:
                _ = await lock_runtime_writer(conn, self._incarnation)
                if await active_scope(conn, self._incarnation.agent_id, self._mode) != turn.scope:
                    return
                head = await self._stage(conn, turn, boundary="ended", at=ended_at)
            await self._publish(head)
        except (DatabaseError, PoolTimeout, StaleIncarnationError) as exc:
            logger.warning("External timeline turn end deferred: {}", type(exc).__name__)
        finally:
            self._reset_turn(None)

    async def _stage(
        self,
        conn: AsyncConnection,
        turn: _ExternalTurn,
        *,
        boundary: Literal["opened", "ended"],
        at: datetime,
        previous: _ExternalTurn | None = None,
        previous_ended_at: datetime | None = None,
    ) -> int | None:
        agent, epoch, ctx = self._incarnation.agent_id, turn.scope.epoch, turn.scope.context_id
        current = turn_event(agent, epoch, ctx, turn.event_id, boundary=boundary, at=at)
        close_prev = (
            boundary == "opened"
            and previous is not None
            and previous.scope == turn.scope
            and previous.event_id != turn.event_id
        )
        events = (
            (
                turn_event(
                    agent,
                    epoch,
                    ctx,
                    previous.event_id,
                    boundary="ended",
                    at=previous_ended_at or at,
                ),
                current,
            )
            if close_prev and previous is not None
            else (current,)
        )
        return await append_batches(conn, self._incarnation, epoch, ctx, events, ())

    async def _publish(self, head: int | None) -> None:
        if head is not None and self._hint is not None:
            await self._hint(self._incarnation.agent_id, head)


def _ineligible_reason(lease: RuntimeWriteLease | None, session_id: str | None) -> str | None:
    if lease is None or lease.epoch is None:
        return "missing write lease or epoch"
    if not session_id:
        return "missing session_id"
    if lease.session_id is not None and lease.session_id != session_id:
        return f"session_id mismatch ({session_id!r} != {lease.session_id!r})"
    return None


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
