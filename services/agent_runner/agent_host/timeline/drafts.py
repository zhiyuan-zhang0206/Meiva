from __future__ import annotations

import asyncio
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
from base.agents.messages.harness_input_key import (
    EXTERNAL_ACCEPTED_INPUTS,
    external_input_is_confirmed,
)
from base.agents.runtime_events.boundaries import execution_fault_event, turn_event
from base.agents.runtime_events.live_drafts import clear_live_drafts
from base.agents.runtime_events.model import TurnAnchor
from base.agents.runtime_events.timing import (
    TIMELINE_DRAIN_SECONDS,
    BlockIdentity,
    ObservationLedger,
    reply_text_digest,
)
from base.api_contracts.runtime_event import TimelineDraftKind
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import Clock
from base.db.rows import aquery_all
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
    TextBlockCompleted,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnFaulted,
    TurnStarted,
)
from base.lm.harness import ReasoningDelta as HarnessReasoningDelta
from base.lm.harness.antigravity.transcript.snapshot import planner_reply_offset
from base.log import logger
from base.native_process.runtime_incarnation import (
    RuntimeIncarnation,
    RuntimeWriteLease,
    StaleIncarnationError,
)
from services.agent_runner.agent_host.runtime_timeline import (
    ObservedRecordReply,
    PendingTurnEnds,
    TimelineScope,
    active_scope,
    append_batches,
    binding_generation,
    external_input_turn_id,
    external_timeline_origin,
    reconcile_record_publications,
    seal_external_pickup,
    timeline_id,
)
from services.agent_runner.agent_host.timeline.live_tracker import LiveBlockTracker
from services.agent_runner.agent_host.timeline.live_tracker import now_utc as _now_utc
from services.agent_runner.agent_host.timeline.native_drafts import NativeDrafts as NativeDrafts

_INBOUND_LOOKUP_LIMIT = 50


@dataclass(frozen=True)
class _ExternalTurn:
    bridge_id: str
    scope: TimelineScope
    event_id: UUID
    origin: str
    started_at: datetime
    process_generation: int
    bridge_generation: int


type LiveRecordIngest = Callable[[Callable[[tuple[BlockIdentity, ...]], None]], Awaitable[bool]]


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
        clock: Clock,
        observations: ObservationLedger | None = None,
        pending_ends: PendingTurnEnds | None = None,
        ingest: LiveRecordIngest | None = None,
        durable_input_pickups: bool = False,
    ) -> None:
        self._pool = pool
        self._incarnation = incarnation
        self._mode = mode
        self._enqueue = enqueue
        self._hint = hint
        self._bus = bus
        self._clock = clock
        self._observations = observations
        self._pending_ends = pending_ends if pending_ends is not None else PendingTurnEnds()
        self._ingest = ingest
        self._durable_input_pickups = durable_input_pickups
        self._ingest_lock = asyncio.Lock()
        self._turn: _ExternalTurn | None = None
        self._tracker: LiveBlockTracker | None = None
        self._ended_at: datetime | None = None
        self._end_written = False
        self._unkeyed_streamed: set[TimelineDraftKind] = set()
        self._emitted_inbounds: set[int] = set()
        self._compact_counter = 0

    async def observe(self, event: BridgeEvent, session_id: str | None) -> bool:
        lease = self._eligible_lease(event, session_id)
        if lease is None or not session_id:
            return False
        if isinstance(event, TurnStarted):
            await self._open(lease, event, session_id)
            return False
        if isinstance(event, InputInContext):
            await self._on_input_in_context(event)
            return False
        if isinstance(event, ContextCompacted):
            self._on_compacted(event)
            return False
        if isinstance(event, (TurnCompleted, TurnFaulted)):
            if self._turn is not None and self._turn.bridge_id == event.turn_id:
                await self._end_turn(_now_utc(self._clock))
                await self._reconcile_publications(turn_ended=True)
                return True
            return False
        force_sync = self._apply_turn_event(event)
        if isinstance(event, AssistantText) and not event.record_only:
            await self._reconcile_publications(turn_ended=False, reply=event)
        if force_sync is not None and self._tracker is not None:
            await self._tracker.sync_snapshot(self._bus, force=force_sync, clock=self._clock)
        return bool(force_sync)

    def _eligible_lease(
        self, event: BridgeEvent, session_id: str | None
    ) -> RuntimeWriteLease | None:
        lease = self._incarnation.write_lease
        if lease is not None and lease.harness == "meiva":
            return None
        reason = _ineligible_reason(lease, session_id)
        if reason is None and lease is not None and session_id is not None:
            if (
                isinstance(event, AssistantText)
                and (turn := self._turn) is not None
                and (
                    turn.origin
                    != external_timeline_origin(turn.scope.epoch, lease.harness, session_id)
                    or (
                        (lease.harness == "antigravity" or event.generation > 0)
                        and event.generation != turn.bridge_generation
                    )
                )
            ):
                return None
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
        if isinstance(event, (ReasoningText, AssistantText, TextBlockCompleted)):
            self._on_complete_text(event, now=now)
            return True
        if isinstance(event, ToolUse):
            self._on_tool_use(event, now=now)
            return True
        if isinstance(event, ToolResult):
            self._on_tool_result(event, now=now)
            return True
        return None

    async def _stage_opened_turn(
        self,
        lease: RuntimeWriteLease,
        event: TurnStarted,
        session_id: str,
        *,
        opened_at: datetime,
    ) -> tuple[_ExternalTurn, int | None, list[TimelineItem]] | None:
        agent = self._incarnation.agent_id
        async with async_write_transaction(self._pool) as conn:
            _ = await lock_runtime_writer(conn, self._incarnation)
            scope = await active_scope(conn, agent, self._mode)
            if scope is None or lease.epoch is None:
                return None
            if scope.epoch != lease.epoch:
                logger.warning(
                    "External timeline turn open skipped for agent {} epoch {}: active stream epoch {} differs from lease",
                    agent,
                    lease.epoch,
                    scope.epoch,
                )
                return None
            turn, anchor = await _external_turn(
                conn, agent, lease.harness, session_id, scope, event, opened_at
            )
            _, pending = await self._pending_ends.flush_locked(conn, self._incarnation, scope)
            head = await self._stage(conn, turn, boundary="opened", at=opened_at, anchor=anchor)
            input_items = (
                []
                if self._durable_input_pickups
                else await _load_input_items(conn, agent, event.keys, scope.epoch, opening=True)
            )
        self._pending_ends.committed(agent, pending)
        return turn, head, input_items

    async def _open(self, lease: RuntimeWriteLease, event: TurnStarted, session_id: str) -> None:
        if self._turn is not None and self._turn.bridge_id == event.turn_id:
            return
        opened_at = _now_utc(self._clock)
        try:
            if self._turn is not None:
                await self.finish(force=True)
            staged = await self._stage_opened_turn(lease, event, session_id, opened_at=opened_at)
            if staged is None:
                return
            turn, head, input_items = staged
            self._reset_turn(turn)
            for item in input_items:
                _ = self._emit_input(item, now=opened_at)
            if self._tracker is not None:
                await self._tracker.sync_snapshot(self._bus, force=True, clock=self._clock)
            await self.publish_head(head)
        except (DatabaseError, PoolTimeout, StaleIncarnationError) as exc:
            logger.warning("External timeline turn open deferred: {}", type(exc).__name__)

    def _reset_turn(self, turn: _ExternalTurn | None) -> None:
        self._turn = turn
        lease = self._incarnation.write_lease
        if turn is not None and self._observations is not None and lease is not None:
            self._observations.open_turn(
                str(turn.event_id),
                agent_id=self._incarnation.agent_id,
                harness=lease.harness,
                now=self._clock.now,
                started_at=turn.started_at,
            )
        self._tracker = (
            LiveBlockTracker(
                agent_id=self._incarnation.agent_id,
                epoch=turn.scope.epoch,
                context_id=str(turn.scope.context_id),
                turn_id=str(turn.event_id),
                turn_started_at=turn.started_at,
                observations=self._observations,
            )
            if turn is not None
            else None
        )
        self._ended_at = None
        self._end_written = False
        self._unkeyed_streamed.clear()
        self._emitted_inbounds.clear()
        self._compact_counter = 0

    async def _on_input_in_context(self, event: InputInContext) -> None:
        turn = self._turn
        tracker = self._tracker
        if (
            turn is None
            or tracker is None
            or self._ended_at is not None
            or turn.bridge_id != event.turn_id
            or (self._durable_input_pickups and event.generation != turn.bridge_generation)
        ):
            return
        if self._durable_input_pickups:
            _ = tracker.timing.instant(_now_utc(self._clock))
            return
        try:
            async with self._pool.connection() as conn:
                items = await _load_input_items(
                    conn, self._incarnation.agent_id, (event.key,), turn.scope.epoch
                )
        except (DatabaseError, PoolTimeout):
            return
        now = _now_utc(self._clock)
        changed = False
        for item in items:
            changed |= self._emit_input(item, now=now)
        if changed:
            await tracker.sync_snapshot(self._bus, force=True, clock=self._clock)

    async def seal_external_input_pickup(
        self, conn: AsyncConnection, inbound_ids: Sequence[int], mode: Literal["live", "recovery"]
    ) -> int | None:
        lease = self._incarnation.write_lease
        if lease is None or lease.harness == "meiva":
            raise StaleIncarnationError("Input pickup requires an external runtime writer")
        agent = self._incarnation.agent_id
        scope = await active_scope(conn, agent, self._mode)
        if scope is None or scope.epoch != lease.epoch:
            raise StaleIncarnationError("Input pickup does not own the timeline scope")
        at = _now_utc(self._clock) if mode == "live" else None
        head = await seal_external_pickup(conn, self._incarnation, scope, inbound_ids, at)
        if head is None:
            raise StaleIncarnationError("Input pickup could not seal its timeline receipt")
        return head

    def _emit_input(self, item: TimelineItem, *, now: datetime) -> bool:
        tracker, turn = self._tracker, self._turn
        if tracker is None or turn is None or item.kind != "inbound_chat" or not item.payload:
            return False
        if item.inbound_id is not None and item.inbound_id in self._emitted_inbounds:
            return False
        _ = tracker.close_open("reasoning", "reply", now=now, enqueue=self._enqueue)
        block_id = (
            str(timeline_id(turn.origin, f"input/{item.inbound_id}"))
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
            browser_send_id=item.browser_send_id,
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
            or self._ended_at is not None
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
        if event.block is None:
            self._unkeyed_streamed.add(kind)
        _ = tracker.emit(block_id, kind, event.text, replace=False, now=now, enqueue=self._enqueue)

    def _on_complete_text(
        self, event: ReasoningText | AssistantText | TextBlockCompleted, *, now: datetime
    ) -> None:
        turn = self._turn
        tracker = self._tracker
        if turn is None or tracker is None or self._ended_at is not None:
            return
        if turn.bridge_id != event.turn_id:
            return
        if isinstance(event, ReasoningText) and event.already_streamed:
            return
        kind: TimelineDraftKind = (
            event.kind
            if isinstance(event, TextBlockCompleted)
            else ("reasoning" if isinstance(event, ReasoningText) else "reply")
        )
        if event.block is None:
            if not isinstance(event, AssistantText) or not event.already_streamed:
                self._complete_unkeyed(event, tracker, kind=kind, now=now)
            return
        block_id = str(timeline_id(turn.origin, event.block))
        self._complete_keyed(event, tracker, block_id, kind=kind, now=now)

    def _complete_keyed(
        self,
        event: ReasoningText | AssistantText | TextBlockCompleted,
        tracker: LiveBlockTracker,
        block_id: str,
        *,
        kind: TimelineDraftKind,
        now: datetime,
    ) -> None:
        if tracker.has_block(block_id, kind):
            _ = tracker.mark_done(block_id, kind, now=now, enqueue=self._enqueue)
        elif (
            isinstance(event, (ReasoningText, AssistantText))
            and event.text
            and not event.already_streamed
        ):
            _ = tracker.emit(
                block_id, kind, event.text, replace=True, done=True, now=now, enqueue=self._enqueue
            )
        if isinstance(event, AssistantText) and not event.record_only:
            tracker.confirm_reply(block_id, event.text)

    def _complete_unkeyed(
        self,
        event: ReasoningText | AssistantText | TextBlockCompleted,
        tracker: LiveBlockTracker,
        *,
        kind: TimelineDraftKind,
        now: datetime,
    ) -> None:
        _ = tracker.close_open(kind, now=now, enqueue=self._enqueue)
        if kind in self._unkeyed_streamed:
            self._unkeyed_streamed.discard(kind)
        elif isinstance(event, (ReasoningText, AssistantText)) and event.text:
            _ = tracker.emit(
                tracker.next_unkeyed_id("live"),
                kind,
                event.text,
                replace=True,
                done=True,
                now=now,
                enqueue=self._enqueue,
            )

    def _on_tool_use(self, event: ToolUse, *, now: datetime) -> None:
        turn = self._turn
        tracker = self._tracker
        if (
            turn is None
            or tracker is None
            or self._ended_at is not None
            or turn.bridge_id != event.turn_id
            or event.parent_tool_use_id is not None
        ):
            return
        _ = tracker.close_open("reasoning", "reply", now=now, enqueue=self._enqueue)
        self._unkeyed_streamed.clear()
        key = event.block or event.tool_use_id
        block_id = (
            str(timeline_id(turn.origin, key)) if key else tracker.next_unkeyed_id("live_tool")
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
            or self._ended_at is not None
            or turn.bridge_id != event.turn_id
            or event.parent_tool_use_id is not None
        ):
            return
        key = event.block or event.tool_use_id
        block_id = (
            str(timeline_id(turn.origin, key)) if key else tracker.next_unkeyed_id("live_tool")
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
        if turn is None or self._ended_at is not None:
            return
        if event.turn_id is not None and event.turn_id != turn.bridge_id:
            return
        self._compact_counter += 1
        compact_id = f"external:{turn.event_id}:{self._compact_counter}"
        stamp = self._clock.now().isoformat()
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
        if self._turn is not None and self._ended_at is None and not force:
            return
        if self._turn is not None:
            await self._end_turn(_now_utc(self._clock))
            await self._reconcile_publications(turn_ended=True)
        if self._tracker is not None:
            await self._tracker.stop_snapshots()
        if self._bus is not None:
            _ = await clear_live_drafts(self._bus, self._incarnation.agent_id)
        self._reset_turn(None)

    async def flush_completed(self) -> bool:
        try:
            async with asyncio.timeout(TIMELINE_DRAIN_SECONDS):
                return await self._flush_record()
        except TimeoutError:
            logger.warning("Live record flush timed out for agent {}", self._incarnation.agent_id)
            return False

    async def _flush_record(self) -> bool:
        ingest = self._ingest
        if ingest is None:
            return True
        async with self._ingest_lock:
            tracker = self._tracker
            if tracker is None:
                return True
            settled = await ingest(tracker.retire_sealed)
            await tracker.sync_snapshot(self._bus, force=True, clock=self._clock)
            return settled and not tracker.has_unsealed_completed()

    async def _reconcile_publications(
        self, *, turn_ended: bool, reply: AssistantText | None = None
    ) -> None:
        turn = self._turn
        if turn is None or self._observations is None:
            return
        lease = self._incarnation.write_lease
        witnessed = None
        if (
            lease is not None
            and lease.harness == "antigravity"
            and self._ended_at is None
            and reply is not None
            and reply.turn_id == turn.bridge_id
            and reply.generation == turn.bridge_generation
            and reply.block is not None
            and reply.text.strip()
            and (offset := planner_reply_offset(reply.block)) is not None
        ):
            witnessed = ObservedRecordReply(
                timeline_id(turn.origin, reply.block),
                turn.event_id,
                offset,
                reply_text_digest(reply.text),
                turn.process_generation,
            )
        try:
            await reconcile_record_publications(
                self._pool,
                self._incarnation,
                turn.scope,
                turn.origin,
                self._observations,
                ended_turn=turn.event_id if turn_ended else None,
                observed_reply=witnessed,
            )
        except (DatabaseError, PoolTimeout, StaleIncarnationError) as exc:
            logger.warning(
                "Runtime publication attribution deferred for agent {}: {}",
                self._incarnation.agent_id,
                type(exc).__name__,
            )

    async def record_failure(self, scope: TimelineScope) -> None:
        now = _now_utc(self._clock)
        turn = self._turn if self._ended_at is None else None
        agent = self._incarnation.agent_id
        if turn is not None:
            scope = turn.scope
        turn_id = (
            turn.event_id
            if turn
            else timeline_id(str(self._incarnation.generation), now.isoformat())
        )
        event = execution_fault_event(agent, scope.epoch, scope.context_id, turn_id, at=now)
        self._pending_ends.remember(agent, event)
        if turn is not None:
            await self._end_turn(now)
        else:
            _ = await self._flush_ends(scope)

    async def _end_turn(self, now: datetime) -> None:
        turn = self._turn
        if turn is None or self._end_written:
            return
        if self._ended_at is None:
            tracker = self._tracker
            if tracker is not None:
                _ = tracker.close_all(now=now, enqueue=self._enqueue)
                await tracker.sync_snapshot(self._bus, force=True, clock=self._clock)
            self._ended_at = max(turn.started_at, now, tracker.timing.cursor if tracker else now)
        agent = self._incarnation.agent_id
        event = turn_event(
            agent,
            turn.scope.epoch,
            turn.scope.context_id,
            turn.event_id,
            boundary="ended",
            at=self._ended_at,
        )
        self._pending_ends.remember(agent, event)
        if self._observations is not None:
            self._observations.end_turn(str(turn.event_id), ended_at=self._ended_at)
        self._end_written = await self._flush_ends(turn.scope)

    async def _flush_ends(self, scope: TimelineScope) -> bool:
        agent = self._incarnation.agent_id
        try:
            async with async_write_transaction(self._pool) as conn:
                _ = await lock_runtime_writer(conn, self._incarnation)
                if await active_scope(conn, agent, self._mode) != scope:
                    logger.warning(
                        "External timeline turn end skipped for agent {}: scope changed",
                        self._incarnation.agent_id,
                    )
                    return False
                head, pending = await self._pending_ends.flush_locked(
                    conn, self._incarnation, scope
                )
            self._pending_ends.committed(agent, pending)
            await self.publish_head(head)
            return True
        except (DatabaseError, PoolTimeout, StaleIncarnationError) as exc:
            logger.warning(
                "External timeline turn end deferred for agent {}: {}",
                self._incarnation.agent_id,
                type(exc).__name__,
            )
            return False

    async def _stage(
        self,
        conn: AsyncConnection,
        turn: _ExternalTurn,
        *,
        boundary: Literal["opened", "ended"],
        at: datetime,
        anchor: TurnAnchor | None = None,
    ) -> int | None:
        agent, epoch, ctx = self._incarnation.agent_id, turn.scope.epoch, turn.scope.context_id
        event = turn_event(
            agent, epoch, ctx, turn.event_id, boundary=boundary, at=at, anchor=anchor
        )
        return await append_batches(conn, self._incarnation, epoch, ctx, (event,), ())

    async def publish_head(self, head: int | None) -> None:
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


def _live_turn_id(harness: str, event: TurnStarted, origin: str, generation: int) -> UUID:
    if harness == "codex" and event.provider_turn_id:
        return timeline_id(origin, event.provider_turn_id)
    if harness != "codex" and event.keys:
        return external_input_turn_id(origin, generation, event.keys[0])
    return timeline_id(origin, f"live/{generation}/{event.turn_id}")


async def _external_turn(
    conn: AsyncConnection,
    agent: int,
    harness: str,
    session_id: str,
    scope: TimelineScope,
    event: TurnStarted,
    opened_at: datetime,
) -> tuple[_ExternalTurn, TurnAnchor]:
    origin = external_timeline_origin(scope.epoch, harness, session_id)
    generation = await binding_generation(
        conn, agent, scope.epoch, harness, session_id, fallback=event.generation
    )
    turn_id = _live_turn_id(harness, event, origin, generation)
    return (
        _ExternalTurn(
            event.turn_id, scope, turn_id, origin, opened_at, generation, event.generation
        ),
        TurnAnchor(
            origin=origin,
            process_generation=generation,
            input_keys=event.keys,
            provider_turn_id=event.provider_turn_id,
            record_start=event.record_start,
        ),
    )


async def _load_input_items(
    conn: AsyncConnection, agent_id: int, keys: Sequence[str], epoch: int, *, opening: bool = False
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
        if _matches_live_input(row, wanted, epoch, opening=opening)
        and (item := row_item(row)) is not None
    ]


def _matches_live_input(row: SentRow, keys: set[str], epoch: int, *, opening: bool) -> bool:
    if row.payload is None or EXTERNAL_ACCEPTED_INPUTS not in row.payload:
        return any(key in keys for key in row.input_keys)
    return not opening and any(external_input_is_confirmed(row.payload, key, epoch) for key in keys)
