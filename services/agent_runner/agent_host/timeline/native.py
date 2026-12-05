from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from hashlib import sha256
from typing import Literal
from uuid import UUID

from langchain_core.messages import BaseMessage, SystemMessage, ToolMessage
from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg.rows import DictRow
from psycopg_pool import PoolTimeout

from agent.runtime.native.checkpoint import TimelineCommit
from base.agents.history.native_source import (
    has_native_quote_block,
    native_message_identity,
    native_tool_call_item,
)
from base.agents.history.runtime_locators import anchor_digest, source_key
from base.agents.history.timeline import build_timeline_items
from base.agents.history.timeline_item import TimelineItem
from base.agents.incarnation.write_lease import lock_runtime_writer
from base.agents.messages.kwargs import (
    MeivaMsgType,
    NoteTag,
    kwargs_read_time,
    read_meiva_kwargs,
)
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.runtime_events.boundaries import repair_turn_boundaries, turn_event
from base.agents.runtime_events.model import (
    EffectIntent,
    IndexedEvent,
    SealEvent,
    TimelineConflictError,
    UntimedRecoveredEvent,
    key_bytes,
)
from base.agents.runtime_events.timing import BlockIdentity, ObservationLedger, TurnTiming
from base.api_contracts.runtime_event import (
    RuntimeEventKind,
    RuntimeProvenance,
    parse_utc_ms,
    truncate_utc_ms,
)
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import aquery_all, aquery_one
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError
from base.native_process.turn_identity import NativeTurn
from services.agent_runner.agent_host.runtime_timeline import (
    TimelineScope,
    active_scope,
    append_batches,
    item_kind,
    native_block_id,
    publication_intent,
    timeline_id,
    timeline_observation,
)
from services.agent_runner.agent_host.timeline.usage import seal_native_receipts


@dataclass(frozen=True)
class NativeBoundaryWriter:
    pool: AsyncConnectionSource
    incarnation: RuntimeIncarnation
    mode: UserDeliveryMode
    publish_head: Callable[[int, int], Awaitable[None]] | None
    observations: ObservationLedger

    async def __call__(
        self, turn: NativeTurn, boundary: Literal["opened", "ended"], at: datetime
    ) -> None:
        lease = self.incarnation.write_lease
        if lease is None or lease.epoch is None:
            return
        agent = self.incarnation.agent_id
        turn_id = timeline_id(str(lease.id), str(turn.turn))
        try:
            async with async_write_transaction(self.pool) as conn:
                _ = await lock_runtime_writer(conn, self.incarnation)
                scope = await active_scope(conn, agent, self.mode)
                if scope is None:
                    return
                if scope.epoch != lease.epoch:
                    logger.warning(
                        "Native timeline epoch differs from the lease for agent {}", agent
                    )
                    return
                if boundary == "opened":
                    _ = await repair_turn_boundaries(conn, agent, exclude=turn_id)
                context = scope.context_id
                event = turn_event(agent, lease.epoch, context, turn_id, boundary=boundary, at=at)
                head = await append_batches(
                    conn, self.incarnation, lease.epoch, context, (event,), ()
                )
            if head is not None and self.publish_head is not None:
                await self.publish_head(agent, head)
        except (DatabaseError, PoolTimeout, StaleIncarnationError) as exc:
            logger.warning("Native timeline turn {} deferred: {}", boundary, type(exc).__name__)
        finally:
            if boundary == "opened":
                self.observations.open_turn(str(turn_id), agent_id=agent, harness=lease.harness)
            else:
                self.observations.end_turn(str(turn_id))


@dataclass(frozen=True)
class _PreviousBody:
    pos: int
    anchor: bytes
    end_pos: int


@dataclass(frozen=True)
class _SealedBody:
    source_key: bytes
    semantic_digest: bytes
    context_id: UUID
    seq: int


@dataclass(frozen=True)
class _ExistingTurnEvent:
    kind: str
    block_id: UUID | None
    started_at: datetime | None
    ended_at: datetime | None


async def _load_native_turn_timing[Row](
    conn: AsyncConnection[Row],
    agent_id: int,
    turn: UUID,
    *,
    default_started_at: datetime,
) -> TurnTiming:
    rows = await aquery_all(
        conn,
        _ExistingTurnEvent,
        """
        SELECT kind, block_id, started_at, ended_at
        FROM agent_runtime_events
        WHERE agent_id=%s AND turn_id=%s AND block_id IS NOT NULL
        ORDER BY seq
        """,
        (agent_id, turn),
    )
    if not rows:
        return TurnTiming(default_started_at)
    opened_at = default_started_at
    cursor = opened_at
    call_ended: dict[str, datetime] = {}
    last_call_ended: datetime | None = None
    for row in rows:
        if row.kind == "turn_ended" or row.ended_at is None:
            continue
        cursor = max(cursor, row.ended_at)
        if row.kind == "tool_call":
            last_call_ended = row.ended_at
            if row.block_id is not None:
                call_ended[str(row.block_id)] = row.ended_at
    return TurnTiming(
        opened_at, cursor=cursor, call_ended=call_ended, last_call_ended=last_call_ended
    )


def _parse_optional_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return parse_utc_ms(raw)
    except ValueError:
        return None


def _earliest_message_ts(messages: Sequence[BaseMessage], start: int) -> datetime | None:
    for msg in messages[start:]:
        kw = read_meiva_kwargs(msg)
        ts = _parse_optional_ts(kwargs_read_time(kw))
        if ts is not None:
            return ts
    return None


@dataclass(frozen=True)
class _AdmissionCheckpoint:
    checkpoint_id: str | None


async def _new_native_publications(
    conn: AsyncConnection[DictRow],
    agent: int,
    scope: TimelineScope,
    epoch: int,
    effects: list[EffectIntent],
    load_messages: Callable[[str], Awaitable[list[BaseMessage]]],
) -> list[EffectIntent]:
    if not effects:
        return effects
    boundary = await aquery_one(
        conn,
        _AdmissionCheckpoint,
        """
        SELECT to_jsonb(s)->>'native_history_checkpoint_id' AS checkpoint_id
        FROM agent_runtime_streams s WHERE s.agent_id=%s
        """,
        (agent,),
    )
    if boundary is None or boundary.checkpoint_id is None:
        return effects
    # meiva:link agent/ownership/README.md
    messages = await load_messages(boundary.checkpoint_id)
    historical, _ = project_native_messages(
        agent,
        epoch,
        scope.context_id,
        scope.context_id,
        boundary.checkpoint_id,
        messages,
        0,
        scope,
        emit_publications=False,
    )
    old_sources = {event.source_key for event in historical if event.kind == "reply"}
    return [effect for effect in effects if effect.source_key not in old_sources]


@dataclass(frozen=True)
class NativeTimelineWriter:
    mode: UserDeliveryMode
    now: Callable[[], datetime]
    observations: ObservationLedger | None = None

    async def __call__(
        self,
        conn: AsyncConnection[DictRow],
        incarnation: RuntimeIncarnation,
        checkpoint_id: str,
        turn_number: int,
        load_messages: Callable[[str], Awaitable[list[BaseMessage]]],
        *,
        final: bool,
        turn_started_at: datetime | None = None,
        context_version: int = 0,
    ) -> TimelineCommit:
        lease = incarnation.write_lease
        if lease is None or lease.epoch is None or lease.harness != "meiva":
            return TimelineCommit()
        scope = await active_scope(conn, incarnation.agent_id, self.mode)
        if scope is None:
            return TimelineCommit()
        if scope.epoch != lease.epoch:
            logger.warning(
                "Native timeline epoch differs from the lease for agent {}", incarnation.agent_id
            )
            return TimelineCommit()
        messages = await load_messages(checkpoint_id)
        origin = f"{incarnation.agent_id}/{lease.epoch}/native"
        context = scope.context_id
        previous = await aquery_one(
            conn,
            _PreviousBody,
            """
            SELECT start_pos AS pos, anchor_digest AS anchor, end_pos
            FROM agent_runtime_events
            WHERE agent_id=%s AND context_id=%s AND checkpoint_id IS NOT NULL
            ORDER BY seq DESC LIMIT 1
            """,
            (incarnation.agent_id, context),
        )
        start = 0
        if previous is not None:
            continuation = (
                previous.pos < len(messages)
                and anchor_digest(messages[previous.pos].model_dump(mode="json"))
                == previous.anchor.hex()
            )
            if continuation:
                start = previous.end_pos
            else:
                context = timeline_id(origin, checkpoint_id)
        turn = timeline_id(str(lease.id), str(turn_number))
        now = truncate_utc_ms(self.now())
        default_start = (
            truncate_utc_ms(turn_started_at)
            if turn_started_at is not None
            else (_earliest_message_ts(messages, start) or now)
        )
        timing = await _load_native_turn_timing(
            conn, incarnation.agent_id, turn, default_started_at=default_start
        )
        matched: set[BlockIdentity] = set()
        body_events, effects = project_native_messages(
            incarnation.agent_id,
            lease.epoch,
            context,
            turn,
            checkpoint_id,
            messages,
            start,
            scope,
            timing=timing,
            observations=self.observations,
            matched=matched,
            context_version=context_version,
        )
        body_events, effects = await reuse_native_bodies(
            conn, incarnation.agent_id, lease.epoch, context, body_events, effects, at=now
        )
        effects = await _new_native_publications(
            conn, incarnation.agent_id, scope, lease.epoch, effects, load_messages
        )
        events = [
            turn_event(
                incarnation.agent_id,
                lease.epoch,
                context,
                turn,
                boundary="opened",
                at=timing.turn_started_at,
            ),
            *body_events,
        ]
        if final:
            end_at = max(timing.cursor, now) if body_events else max(timing.cursor, default_start)
            events.append(
                turn_event(
                    incarnation.agent_id,
                    lease.epoch,
                    context,
                    turn,
                    boundary="ended",
                    at=end_at,
                )
            )
        usage = await seal_native_receipts(
            conn, incarnation, checkpoint_id, turn_number, messages[start:]
        )
        head = await append_batches(
            conn, incarnation, lease.epoch, context, events, [*effects, *usage]
        )
        committed = (
            partial(self.observations.acknowledge, matched)
            if self.observations is not None
            else None
        )
        return TimelineCommit(head, committed)


_STANDING_HEAD_NOTE_TAGS = frozenset(
    {
        "exec_timeout",
        "timezone",
        "memory",
        "agent_id",
        "agent_memory",
        "inherited_memory",
        "preloaded_skills",
    }
)


def _standing_head_positions(messages: Sequence[BaseMessage]) -> frozenset[int]:
    if not messages or not isinstance(messages[0], SystemMessage):
        return frozenset()
    positions: set[int] = set()
    for idx in range(1, len(messages)):
        kwargs = read_meiva_kwargs(messages[idx])
        if (
            kwargs.get("meiva_msg_type") == MeivaMsgType.SYSTEM_NOTE
            and kwargs.get("meiva_note_tag") in _STANDING_HEAD_NOTE_TAGS
        ):
            positions.add(idx)
        else:
            break
    return frozenset(positions)


def _inherited_prefix_end(messages: Sequence[BaseMessage]) -> int:
    last_fork = -1
    for idx, message in enumerate(messages):
        kwargs = read_meiva_kwargs(message)
        if (
            kwargs.get("meiva_msg_type") == MeivaMsgType.SYSTEM_NOTE
            and kwargs.get("meiva_note_tag") == NoteTag.LIFECYCLE_FORK
        ):
            last_fork = idx
    return last_fork if last_fork > 0 else 0


def _native_item_end_ts(
    message: BaseMessage,
    block: int,
    item_created_at: str | None,
) -> datetime | None:
    kwargs = read_meiva_kwargs(message)
    block_ended = kwargs.get("meiva_block_ended_at")
    if isinstance(block_ended, dict):
        per_block = _parse_optional_ts(block_ended.get(str(block)))
        if per_block is not None:
            return per_block
    for raw in (item_created_at, kwargs_read_time(kwargs)):
        parsed = _parse_optional_ts(raw)
        if parsed is not None:
            return parsed
    return None


def _native_entity(message: BaseMessage, context: UUID, position: int) -> tuple[str, str | None]:
    identity = native_message_identity(message)
    if identity.inbound_id is not None:
        return f"inbound/{identity.inbound_id}", identity.message_id
    if identity.message_id is not None:
        return f"message/{identity.message_id}", identity.message_id
    return f"position/{context}/{position}", None


def _native_block_times(
    message: BaseMessage,
    item: TimelineItem,
    kind: RuntimeEventKind,
    identity: BlockIdentity,
    block: int,
    *,
    timing: TurnTiming | None,
    call_key: str | None,
    observations: ObservationLedger | None,
    matched: set[BlockIdentity] | None,
) -> tuple[datetime, datetime] | None:
    reading = timeline_observation(observations, identity)
    if reading is not None and reading.ended_at is not None:
        if timing is not None:
            _ = timing.finish(kind.value, reading.started_at, reading.ended_at, call_key=call_key)
        if matched is not None:
            matched.add(identity)
        return reading.started_at, reading.ended_at
    stamp = _native_item_end_ts(message, block, item.created_at)
    if stamp is None or timing is None:
        return None
    return timing.complete(kind.value, stamp, call_key=call_key)


def _project_native_item(
    item: TimelineItem,
    *,
    agent: int,
    epoch: int,
    context: UUID,
    turn: UUID,
    checkpoint_id: str,
    messages: Sequence[BaseMessage],
    end: int,
    scope: TimelineScope,
    standing_head: frozenset[int],
    inherited_end: int,
    timing: TurnTiming | None,
    emit_publications: bool,
    observations: ObservationLedger | None,
    matched: set[BlockIdentity] | None,
    context_version: int,
) -> tuple[SealEvent, EffectIntent | None] | None:
    position, block = (int(piece) for piece in item.item_id.split("."))
    kind = (
        RuntimeEventKind.STANDING_NOTE
        if item.kind == "system_marker" and position in standing_head
        else item_kind(item)
    )
    if kind is None:
        return None
    message = messages[position]
    entity, message_id = _native_entity(message, context, position)
    anchor = anchor_digest(message.model_dump(mode="json"))
    key = source_key(agent, f"{epoch}/native", f"{entity}/{block}", kind.value)
    inherited = position < inherited_end
    block_id = native_block_id(str(turn), context_version, item.item_id)
    call_item = (
        native_tool_call_item(messages, position, message.tool_call_id)
        if isinstance(message, ToolMessage) and kind is RuntimeEventKind.TOOL_RESULT
        else item.item_id
    )
    call_key = (
        str(native_block_id(str(turn), context_version, call_item))
        if call_item is not None
        else None
    )
    identity = BlockIdentity(str(turn), kind.value, str(block_id))
    times = _native_block_times(
        message,
        item,
        kind,
        identity,
        block,
        timing=timing,
        call_key=call_key,
        observations=observations,
        matched=matched,
    )
    fields = {
        "epoch": epoch,
        "context_id": context,
        "turn_id": turn,
        "block_id": block_id,
        "kind": kind,
        "source_key": key,
        "semantic_digest": anchor,
        "provenance": RuntimeProvenance.INHERITED if inherited else RuntimeProvenance.NATIVE,
        "visible": True,
        "quote_eligible": has_native_quote_block(message, block),
        "checkpoint_id": checkpoint_id,
        "start_pos": position,
        "end_pos": end,
        "block_pos": block,
        "anchor_digest": anchor,
    }
    event = (
        UntimedRecoveredEvent.model_validate(fields)
        if times is None
        else IndexedEvent.model_validate({**fields, "started_at": times[0], "ended_at": times[1]})
    )
    intent: EffectIntent | None = None
    if emit_publications and not inherited and kind is RuntimeEventKind.REPLY and message_id:
        intent = publication_intent(
            item,
            key,
            f"assistant:{message_id}:0.{block}",
            scope,
        )
    return event, intent


def project_native_messages(
    agent: int,
    epoch: int,
    context: UUID,
    turn: UUID,
    checkpoint_id: str,
    messages: Sequence[BaseMessage],
    start: int,
    scope: TimelineScope,
    *,
    emit_publications: bool = True,
    timing: TurnTiming | None = None,
    observations: ObservationLedger | None = None,
    matched: set[BlockIdentity] | None = None,
    context_version: int = 0,
) -> tuple[list[SealEvent], list[EffectIntent]]:
    projected, end = build_timeline_items(
        messages,
        inputs=TimestampPolicy.off(),
        start=start,
        sealed_positions=range(start, len(messages)),
    )
    standing_head = _standing_head_positions(messages)
    inherited_end = _inherited_prefix_end(messages)
    events: list[SealEvent] = []
    effects: list[EffectIntent] = []
    for item in projected:
        pair = _project_native_item(
            item,
            agent=agent,
            epoch=epoch,
            context=context,
            turn=turn,
            checkpoint_id=checkpoint_id,
            messages=messages,
            end=end,
            scope=scope,
            standing_head=standing_head,
            inherited_end=inherited_end,
            timing=timing,
            emit_publications=emit_publications,
            observations=observations,
            matched=matched,
            context_version=context_version,
        )
        if pair is None:
            continue
        event, intent = pair
        events.append(event)
        if intent is not None:
            effects.append(intent)
    return events, effects


async def reuse_native_bodies[Row](
    conn: AsyncConnection[Row],
    agent: int,
    epoch: int,
    context: UUID,
    events: list[SealEvent],
    effects: list[EffectIntent],
    *,
    at: datetime | None = None,
) -> tuple[list[SealEvent], list[EffectIntent]]:
    if not events:
        return events, effects
    sealed = {
        row.source_key: row
        for row in await aquery_all(
            conn,
            _SealedBody,
            "SELECT source_key,semantic_digest,context_id,seq FROM agent_runtime_events "
            "WHERE agent_id=%s AND source_key=ANY(%s)",
            (agent, [key_bytes(event.source_key) for event in events]),
        )
    }
    fresh: list[SealEvent] = []
    admitted: set[str] = set()
    for event in events:
        previous = sealed.get(key_bytes(event.source_key))
        if previous is None or previous.context_id == context:
            fresh.append(event)
            admitted.add(event.source_key)
            continue
        if previous.semantic_digest.hex() != event.semantic_digest:
            raise TimelineConflictError(
                "A retained checkpoint message changed its sealed semantics"
            )
        key = source_key(agent, str(context), event.source_key, "context_membership")
        fields = {
            "epoch": epoch,
            "context_id": context,
            "kind": RuntimeEventKind.CONTEXT_MEMBERSHIP,
            "source_key": key,
            "semantic_digest": sha256(key.encode()).hexdigest(),
            "provenance": RuntimeProvenance.HOST,
            "visible": False,
            "member_from": previous.seq,
            "member_to": previous.seq,
        }
        fresh.append(
            UntimedRecoveredEvent.model_validate(fields)
            if at is None
            else IndexedEvent.model_validate({**fields, "started_at": at, "ended_at": at})
        )
    return fresh, [effect for effect in effects if effect.source_key in admitted]
