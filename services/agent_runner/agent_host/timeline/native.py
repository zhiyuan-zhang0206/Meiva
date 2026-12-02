from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from langchain_core.messages import BaseMessage, SystemMessage
from psycopg import AsyncConnection
from psycopg.rows import DictRow

from base.agents.history.native_source import has_native_quote_block, native_message_identity
from base.agents.history.runtime_locators import anchor_digest, source_key
from base.agents.history.timeline import build_timeline_items
from base.agents.messages.kwargs import MeivaMsgType, NoteTag, read_meiva_kwargs
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.runtime_events.model import (
    EffectIntent,
    IndexedEvent,
    TimelineConflictError,
    key_bytes,
)
from base.api_contracts.runtime_event import RuntimeEventKind, RuntimeProvenance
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
        body_events, effects = project_native_messages(
            incarnation.agent_id,
            lease.epoch,
            context,
            turn,
            checkpoint_id,
            messages,
            start,
            scope,
        )
        body_events, effects = await reuse_native_bodies(
            conn, incarnation.agent_id, lease.epoch, context, body_events, effects
        )
        events = [
            turn_event(incarnation.agent_id, lease.epoch, context, turn, boundary="opened"),
            *body_events,
        ]
        if final:
            events.append(
                turn_event(incarnation.agent_id, lease.epoch, context, turn, boundary="ended")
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
) -> tuple[list[IndexedEvent], list[EffectIntent]]:
    projected, end = build_timeline_items(
        messages,
        inputs=TimestampPolicy.off(),
        start=start,
        sealed_positions=range(start, len(messages)),
    )
    standing_head = _standing_head_positions(messages)
    inherited_end = _inherited_prefix_end(messages)
    events: list[IndexedEvent] = []
    effects: list[EffectIntent] = []
    for item in projected:
        position, block = (int(piece) for piece in item.item_id.split("."))
        kind = (
            RuntimeEventKind.STANDING_NOTE
            if item.kind == "system_marker" and position in standing_head
            else item_kind(item)
        )
        if kind is None:
            continue
        message = messages[position]
        identity = native_message_identity(message)
        anchor = anchor_digest(message.model_dump(mode="json"))
        if identity.inbound_id is not None:
            entity = f"inbound/{identity.inbound_id}"
        elif identity.message_id is not None:
            entity = f"message/{identity.message_id}"
        else:
            entity = f"position/{context}/{position}"
        key = source_key(agent, f"{epoch}/native", f"{entity}/{block}", kind.value)
        inherited = position < inherited_end
        events.append(
            IndexedEvent(
                epoch=epoch,
                context_id=context,
                turn_id=turn,
                block_id=timeline_id(str(turn), item.item_id),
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
            )
        )
        if (
            emit_publications
            and not inherited
            and kind is RuntimeEventKind.REPLY
            and identity.message_id is not None
        ):
            intent = publication_intent(
                item, key, f"assistant:{identity.message_id}:0.{block}", scope
            )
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
            )
        )
    return fresh, [effect for effect in effects if effect.source_key in admitted]
