from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from uuid import UUID

from langchain_core.messages import BaseMessage
from psycopg import AsyncConnection
from psycopg.rows import DictRow

from base.agents.history.native_source import has_native_quote_block, native_message_identity
from base.agents.history.runtime_locators import anchor_digest, source_key
from base.agents.history.timeline import build_timeline_items
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.runtime_events.model import EffectIntent, IndexedEvent
from base.api_contracts.runtime_event import RuntimeEventKind, RuntimeProvenance
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import aquery_one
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


@dataclass(frozen=True)
class _PreviousBody:
    pos: int
    anchor: bytes
    end_pos: int


@dataclass(frozen=True)
class NativeTimelineWriter:
    mode: UserDeliveryMode

    async def __call__(
        self,
        conn: AsyncConnection[DictRow],
        incarnation: RuntimeIncarnation,
        checkpoint_id: str,
        turn_number: int,
        load_messages: Callable[[], Awaitable[list[BaseMessage]]],
        *,
        final: bool,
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
        body_events, effects = _native_items(
            incarnation.agent_id,
            lease.epoch,
            context,
            turn,
            checkpoint_id,
            messages,
            start,
            scope,
        )
        events = [
            turn_event(incarnation.agent_id, lease.epoch, context, turn, boundary="opened"),
            *body_events,
        ]
        if final:
            events.append(
                turn_event(incarnation.agent_id, lease.epoch, context, turn, boundary="ended")
            )
        return await append_batches(conn, incarnation, lease.epoch, context, events, effects)


def _native_items(
    agent: int,
    epoch: int,
    context: UUID,
    turn: UUID,
    checkpoint_id: str,
    messages: Sequence[BaseMessage],
    start: int,
    scope: TimelineScope,
) -> tuple[list[IndexedEvent], list[EffectIntent]]:
    projected, end = build_timeline_items(
        messages,
        inputs=TimestampPolicy.off(),
        start=start,
        sealed_positions=range(start, len(messages)),
    )
    events: list[IndexedEvent] = []
    effects: list[EffectIntent] = []
    for item in projected:
        kind = item_kind(item)
        if kind is None:
            continue
        position, block = (int(piece) for piece in item.item_id.split("."))
        message = messages[position]
        identity = native_message_identity(message)
        anchor = anchor_digest(message.model_dump(mode="json"))
        entity = identity.message_id or (
            str(identity.inbound_id) if identity.inbound_id else str(position)
        )
        key = source_key(agent, str(context), f"{entity}/{block}", kind.value)
        events.append(
            IndexedEvent(
                epoch=epoch,
                context_id=context,
                turn_id=turn,
                block_id=timeline_id(str(turn), item.item_id),
                kind=kind,
                source_key=key,
                semantic_digest=anchor,
                provenance=RuntimeProvenance.NATIVE,
                visible=True,
                quote_eligible=has_native_quote_block(message, block),
                checkpoint_id=checkpoint_id,
                start_pos=position,
                end_pos=end,
                block_pos=block,
                anchor_digest=anchor,
            )
        )
        if kind is RuntimeEventKind.REPLY and identity.message_id is not None:
            intent = publication_intent(
                item, key, f"assistant:{identity.message_id}:0.{block}", scope
            )
            if intent is not None:
                effects.append(intent)
    return events, effects
