from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from langchain_core.messages import BaseMessage, SystemMessage
from psycopg import AsyncConnection
from psycopg.rows import DictRow

from base.agents.history.native_source import has_native_quote_block, native_message_identity
from base.agents.history.runtime_locators import anchor_digest, source_key
from base.agents.history.timeline import build_timeline_items
from base.agents.history.timeline_item import TimelineItem
from base.agents.messages.kwargs import (
    MeivaMsgType,
    NoteTag,
    kwargs_read_time,
    read_meiva_kwargs,
)
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.runtime_events.model import (
    EffectIntent,
    IndexedEvent,
    TimelineConflictError,
    key_bytes,
)
from base.agents.runtime_events.timing import TurnTiming
from base.api_contracts.runtime_event import (
    RuntimeEventKind,
    RuntimeProvenance,
    parse_utc_ms,
    truncate_utc_ms,
)
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import aquery_all, aquery_one
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.runtime_timeline import (
    TimelineScope,
    active_scope,
    append_batches,
    item_kind,
    publication_intent,
    timeline_id,
    turn_event,
)
from services.agent_runner.agent_host.timeline.usage import seal_native_receipts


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
        WHERE agent_id=%s AND turn_id=%s
        ORDER BY seq
        """,
        (agent_id, turn),
    )
    if not rows:
        return TurnTiming(default_started_at)
    opened_at = next(
        (
            row.started_at
            for row in rows
            if row.kind == "turn_opened" and row.started_at is not None
        ),
        next((row.started_at for row in rows if row.started_at is not None), default_started_at),
    )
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


_FALLBACK_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class NativeTimelineWriter:
    mode: UserDeliveryMode
    now: Callable[[], datetime] | None = None

    async def __call__(
        self,
        conn: AsyncConnection[DictRow],
        incarnation: RuntimeIncarnation,
        checkpoint_id: str,
        turn_number: int,
        load_messages: Callable[[], Awaitable[list[BaseMessage]]],
        *,
        final: bool,
        turn_started_at: datetime | None = None,
    ) -> int | None:
        lease = incarnation.write_lease
        if lease is None or lease.epoch is None or lease.harness != "meiva":
            return None
        scope = await active_scope(conn, incarnation.agent_id, self.mode)
        if scope is None:
            return None
        messages = await load_messages()
        origin = f"{incarnation.agent_id}/{lease.epoch}/native"
        context = scope.context_id if scope.epoch == lease.epoch else timeline_id(origin, "context")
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
        now = truncate_utc_ms(self.now() if self.now is not None else _FALLBACK_EPOCH)
        default_start = (
            truncate_utc_ms(turn_started_at)
            if turn_started_at is not None
            else (_earliest_message_ts(messages, start) or now)
        )
        timing = await _load_native_turn_timing(
            conn, incarnation.agent_id, turn, default_started_at=default_start
        )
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
        )
        body_events, effects = await reuse_native_bodies(
            conn, incarnation.agent_id, lease.epoch, context, body_events, effects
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
        return await append_batches(
            conn, incarnation, lease.epoch, context, events, [*effects, *usage]
        )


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
    fallback: datetime,
) -> datetime:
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
    return fallback


def _native_entity(message: BaseMessage, context: UUID, position: int) -> tuple[str, str | None]:
    identity = native_message_identity(message)
    if identity.inbound_id is not None:
        return f"inbound/{identity.inbound_id}", identity.message_id
    if identity.message_id is not None:
        return f"message/{identity.message_id}", identity.message_id
    return f"position/{context}/{position}", None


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
    timing: TurnTiming,
    emit_publications: bool,
) -> tuple[IndexedEvent, EffectIntent | None] | None:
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
    block_id = timeline_id(str(turn), item.item_id)
    observed_end = _native_item_end_ts(message, block, item.created_at, timing.cursor)
    started_at, ended_at = timing.complete(
        kind.value,
        observed_end,
        call_key=str(block_id) if kind is RuntimeEventKind.TOOL_CALL else None,
    )
    event = IndexedEvent(
        epoch=epoch,
        context_id=context,
        turn_id=turn,
        block_id=block_id,
        kind=kind,
        source_key=key,
        semantic_digest=anchor,
        provenance=RuntimeProvenance.INHERITED if inherited else RuntimeProvenance.NATIVE,
        visible=True,
        quote_eligible=has_native_quote_block(message, block),
        checkpoint_id=checkpoint_id,
        start_pos=position,
        end_pos=end,
        block_pos=block,
        anchor_digest=anchor,
        started_at=started_at,
        ended_at=ended_at,
    )
    intent: EffectIntent | None = None
    if emit_publications and not inherited and kind is RuntimeEventKind.REPLY and message_id:
        intent = publication_intent(item, key, f"assistant:{message_id}:0.{block}", scope)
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
    fallback_now: datetime | None = None,
) -> tuple[list[IndexedEvent], list[EffectIntent]]:
    projected, end = build_timeline_items(
        messages,
        inputs=TimestampPolicy.off(),
        start=start,
        sealed_positions=range(start, len(messages)),
    )
    if timing is None:
        base_ts = _earliest_message_ts(messages, start) or (
            truncate_utc_ms(fallback_now) if fallback_now is not None else _FALLBACK_EPOCH
        )
        timing = TurnTiming(base_ts)
    standing_head = _standing_head_positions(messages)
    inherited_end = _inherited_prefix_end(messages)
    events: list[IndexedEvent] = []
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
    events: list[IndexedEvent],
    effects: list[EffectIntent],
) -> tuple[list[IndexedEvent], list[EffectIntent]]:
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
    fresh: list[IndexedEvent] = []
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
        fresh.append(
            IndexedEvent(
                epoch=epoch,
                context_id=context,
                kind=RuntimeEventKind.CONTEXT_MEMBERSHIP,
                source_key=key,
                semantic_digest=sha256(key.encode()).hexdigest(),
                provenance=RuntimeProvenance.HOST,
                visible=False,
                member_from=previous.seq,
                member_to=previous.seq,
                started_at=event.started_at,
                ended_at=event.started_at,
            )
        )
    return fresh, [effect for effect in effects if effect.source_key in admitted]
