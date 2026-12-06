import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from psycopg import AsyncConnection

from base.agents.history.runtime_locators import anchor_digest, source_key
from base.agents.history.timeline_item import TimelineItem
from base.agents.incarnation.write_lease import lock_runtime_writer
from base.agents.runtime_events.boundaries import repair_turn_boundaries
from base.agents.runtime_events.model import (
    MAX_SEAL_EVENTS,
    EffectIntent,
    EffectKind,
    IndexedEvent,
    SealBatch,
    SealEvent,
    UntimedRecoveredEvent,
    key_bytes,
    publication_receipt_digest,
)
from base.agents.runtime_events.pending_publication import (
    remember_observed_record_reply,
    resolve_pending_publications,
    warn_unattributed_publications,
)
from base.agents.runtime_events.record_publication import (
    REQUIRED_RECORD_INPUT,
    record_publication_start,
)
from base.agents.runtime_events.reply_order import (
    ObservedReplyOrder,
    remember_replies_before_pickup,
)
from base.agents.runtime_events.store import append_seal, append_under_owner_lock
from base.agents.runtime_events.timing import (
    MAX_TIMELINE_OBSERVATIONS,
    BlockIdentity,
    BlockObservation,
    ObservationLedger,
)
from base.api_contracts.runtime_event import RuntimeEventKind, RuntimeProvenance
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import aquery_one
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.deploy.schema.forward_markers import RUNTIME_PUBLICATION_REFERENCE, RUNTIME_TIMELINE_INDEX
from base.events.live.bus import EventBus
from base.events.live.projection import TimelineHead
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation

type SealTimeline = Callable[
    [AsyncConnection, RuntimeIncarnation, SealBatch], Awaitable[int | None]
]

_ITEM_KINDS: dict[str, RuntimeEventKind] = {
    "inbound_chat": RuntimeEventKind.INPUT,
    "inbound_compact_summary": RuntimeEventKind.COMPACT,
    "inbound_compact_request": RuntimeEventKind.COMPACT,
    "attach": RuntimeEventKind.ATTACHMENT,
    "agent_chat": RuntimeEventKind.REPLY,
    "agent_code": RuntimeEventKind.TOOL_CALL,
    "agent_reasoning": RuntimeEventKind.REASONING,
    "code_output": RuntimeEventKind.TOOL_RESULT,
    "system_prompt": RuntimeEventKind.PROMPT,
    "system_marker": RuntimeEventKind.SYSTEM_RETURN,
}


@dataclass(frozen=True)
class TimelineScope:
    epoch: int
    context_id: UUID
    mode: str
    reference_ready: bool


async def active_scope[Row](
    conn: AsyncConnection[Row], agent_id: int, default_mode: UserDeliveryMode
) -> TimelineScope | None:
    if not await timeline_schema(conn):
        return None
    return await aquery_one(
        conn,
        TimelineScope,
        """
        SELECT s.epoch,s.context_id,COALESCE(a.config_overlay->>'user_delivery_mode',
               a.birth_config->>'user_delivery_mode',%s) AS mode,
               EXISTS(SELECT 1 FROM schema_migrations WHERE name=%s) AS reference_ready
        FROM agent_runtime_streams s JOIN agents_meta a ON a.id=s.agent_id
        WHERE s.agent_id=%s AND s.active
        """,
        (default_mode.value, RUNTIME_PUBLICATION_REFERENCE, agent_id),
    )


async def timeline_schema[Row](conn: AsyncConnection[Row]) -> bool:
    return (
        await (
            await conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name=%s", (RUNTIME_TIMELINE_INDEX,)
            )
        ).fetchone()
        is not None
    )


_PICKUP_SOURCE = "external-inbox-pickup"


def external_input_pickup_key(agent: int, inbound_id: int) -> str:
    return source_key(agent, _PICKUP_SOURCE, str(inbound_id), RuntimeEventKind.INPUT_ACK.value)


# meiva:link agent/graph/docs/harness-foreground.md
def external_input_pickup_event(
    agent: int, scope: TimelineScope, inbound_id: int, at: datetime | None
) -> SealEvent:
    fields = {
        "epoch": scope.epoch,
        "context_id": scope.context_id,
        "kind": RuntimeEventKind.INPUT_ACK,
        "source_key": external_input_pickup_key(agent, inbound_id),
        "semantic_digest": anchor_digest({"inbound_id": inbound_id, "phase": "pickup"}),
        "provenance": RuntimeProvenance.INBOUND,
        "visible": True,
        "block_id": timeline_id(_PICKUP_SOURCE, f"{agent}/{inbound_id}"),
        "fact_ref": inbound_id,
    }
    if at is None:
        return UntimedRecoveredEvent.model_validate(fields)
    return IndexedEvent.model_validate({**fields, "started_at": at, "ended_at": at})


@dataclass(frozen=True)
class CompletedReplies:
    origin: str
    generation: int
    turn_id: UUID
    observations: Mapping[UUID, ObservedReplyOrder]


async def seal_external_pickup(
    conn: AsyncConnection,
    incarnation: RuntimeIncarnation,
    scope: TimelineScope,
    inbound_ids: Sequence[int],
    at: datetime | None,
    completed: CompletedReplies | None,
) -> int | None:
    agent = incarnation.agent_id
    events = [
        external_input_pickup_event(agent, scope, inbound_id, at) for inbound_id in inbound_ids
    ]
    head = await append_batches(conn, incarnation, scope.epoch, scope.context_id, events, ())
    if head is not None and at is not None and completed is not None:
        await remember_replies_before_pickup(
            conn,
            agent,
            scope.epoch,
            scope.context_id,
            completed.origin,
            completed.generation,
            completed.turn_id,
            [key_bytes(event.source_key) for event in events],
            completed.observations,
        )
    return head


def external_timeline_origin(epoch: int, harness: str, session_id: str) -> str:
    return f"{epoch}/{harness}/{session_id}"


@dataclass(frozen=True)
class _BindingGeneration:
    process_generation: int


async def binding_generation(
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


def timeline_id(source: str, entity: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"meiva:runtime:{source}:{entity}")


def native_block_id(turn_id: str, context_version: int, item_id: str) -> UUID:
    return timeline_id(turn_id, f"{context_version}/{item_id}")


def external_input_turn_id(origin: str, generation: int, input_key: str) -> UUID:
    return timeline_id(origin, f"input/{generation}/{input_key}")


def item_kind(item: TimelineItem) -> RuntimeEventKind | None:
    return _ITEM_KINDS.get(item.kind)


async def close_dangling_turn(
    pool: AsyncConnectionSource, incarnation: RuntimeIncarnation, mode: UserDeliveryMode
) -> int | None:
    lease = incarnation.write_lease
    if lease is None or lease.epoch is None:
        return None
    agent = incarnation.agent_id
    async with async_write_transaction(pool) as conn:
        _ = await lock_runtime_writer(conn, incarnation)
        scope = await active_scope(conn, agent, mode)
        if scope is None or scope.epoch != lease.epoch:
            return None
        return await repair_turn_boundaries(conn, agent)


def timeline_observation(
    ledger: ObservationLedger | None, identity: BlockIdentity
) -> BlockObservation | None:
    return None if ledger is None else ledger.get(identity)


def publication_intent(
    item: TimelineItem,
    key: str,
    business_key: str,
    scope: TimelineScope,
) -> EffectIntent | None:
    mode = UserDeliveryMode(scope.mode)
    if not scope.reference_ready or mode is UserDeliveryMode.SDK:
        return None
    if (
        item.kind != "agent_chat"
        or not item.user_facing
        or item.activity_pending
        or not item.payload.strip()
    ):
        return None
    return EffectIntent(
        kind=EffectKind.PUBLICATION,
        business_key=business_key,
        source_key=key,
        receipt_digest=publication_receipt_digest(business_key, key_bytes(key), mode.value).hex(),
        delivery_mode=mode,
    )


async def append_batches[Row](
    conn: AsyncConnection[Row],
    incarnation: RuntimeIncarnation,
    epoch: int,
    context: UUID,
    events: Sequence[SealEvent],
    effects: Sequence[EffectIntent],
) -> int | None:
    if not events and not effects:
        return None
    head = None
    if len(events) <= MAX_SEAL_EVENTS and len(effects) <= MAX_SEAL_EVENTS:
        return await append_under_owner_lock(
            conn,
            incarnation,
            SealBatch(
                epoch=epoch, context_id=context, events=tuple(events), effects=tuple(effects)
            ),
        )
    for start in range(0, len(events), MAX_SEAL_EVENTS):
        head = await append_under_owner_lock(
            conn,
            incarnation,
            SealBatch(
                epoch=epoch,
                context_id=context,
                events=tuple(events[start : start + MAX_SEAL_EVENTS]),
            ),
        )
    for start in range(0, len(effects), MAX_SEAL_EVENTS):
        head = await append_under_owner_lock(
            conn,
            incarnation,
            SealBatch(
                epoch=epoch,
                context_id=context,
                events=(),
                effects=tuple(effects[start : start + MAX_SEAL_EVENTS]),
            ),
        )
    return head


@dataclass(frozen=True)
class _ActiveRecordBinding:
    binding_id: UUID
    legacy_settled_cut: int
    process_generation: int


@dataclass(frozen=True)
class ObservedRecordReply:
    block_id: UUID
    turn_id: UUID
    offset: int
    digest: str
    process_generation: int


async def reconcile_record_publications(
    pool: AsyncConnectionSource,
    incarnation: RuntimeIncarnation,
    scope: TimelineScope,
    origin: str,
    observations: ObservationLedger,
    *,
    ended_turn: UUID | None,
    observed_reply: ObservedRecordReply | None = None,
) -> None:
    agent_id = incarnation.agent_id
    mode = UserDeliveryMode(scope.mode)
    if not scope.reference_ready or mode is UserDeliveryMode.SDK:
        return
    async with async_write_transaction(pool) as conn:
        _ = await lock_runtime_writer(conn, incarnation)
        binding = await aquery_one(
            conn,
            _ActiveRecordBinding,
            """
            SELECT b.binding_id, w.legacy_settled_cut, b.process_generation
            FROM runtime_record_bindings b
            JOIN runtime_source_watermarks w USING (binding_id)
            WHERE b.agent_id=%s AND b.epoch=%s AND b.state='active' AND w.source_kind='record'
              AND concat(b.epoch, '/', b.harness, '/', b.session_id)=%s
              AND EXISTS (
                  SELECT 1 FROM agent_runtime_streams s WHERE s.agent_id=b.agent_id
                  AND s.epoch=b.epoch AND s.context_id=%s AND s.active
              )
              AND EXISTS (
                  SELECT 1 FROM runtime_source_facts f
                  WHERE f.binding_id=b.binding_id AND f.source_kind='record'
                    AND (f.fact_key LIKE 'timeline-publication-pending:%%'
                         OR (%s AND f.fact_key=%s))
              )
            """,
            (
                agent_id,
                scope.epoch,
                origin,
                scope.context_id,
                observed_reply is not None,
                REQUIRED_RECORD_INPUT,
            ),
        )
        if binding is None:
            return
        boundary = await record_publication_start(
            conn, binding.binding_id, binding.legacy_settled_cut, ()
        )
        if (
            observed_reply is not None
            and boundary.admission
            and observed_reply.process_generation == binding.process_generation
            and observed_reply.offset >= binding.legacy_settled_cut
        ):
            _ = await remember_observed_record_reply(
                conn,
                binding.binding_id,
                observed_reply.block_id,
                str(observed_reply.turn_id),
                observed_reply.offset,
                observed_reply.digest,
            )
        resolution = await resolve_pending_publications(
            conn,
            binding.binding_id,
            agent_id,
            mode,
            observations,
            boundary=boundary,
            ended_turn=ended_turn,
        )
        _ = await append_batches(
            conn, incarnation, scope.epoch, scope.context_id, (), resolution.effects
        )
    warn_unattributed_publications(agent_id, resolution.unresolved, reason="missing_evidence")


class PendingTurnEnds:
    def __init__(self) -> None:
        self._events: OrderedDict[tuple[int, str], SealEvent] = OrderedDict()

    def remember(self, agent: int, event: SealEvent) -> None:
        self._events.setdefault((agent, event.source_key), event)
        if len(self._events) > MAX_TIMELINE_OBSERVATIONS:
            (evicted_agent, _), evicted = self._events.popitem(last=False)
            logger.warning(
                "Could not retain a pending turn end for agent {} turn {}",
                evicted_agent,
                evicted.turn_id,
            )

    async def flush_locked[Row](
        self, conn: AsyncConnection[Row], owner: RuntimeIncarnation, scope: TimelineScope
    ) -> tuple[int | None, tuple[SealEvent, ...]]:
        agent = owner.agent_id
        pending = tuple(
            event
            for (aid, _), event in self._events.items()
            if aid == agent and event.epoch == scope.epoch
        )
        head = await append_batches(conn, owner, scope.epoch, scope.context_id, pending, ())
        return head, pending

    def committed(self, agent: int, events: Sequence[SealEvent]) -> None:
        for event in events:
            self._events.pop((agent, event.source_key), None)


class PostCommitHeads:
    def __init__(self, bus: EventBus, *, capacity: int) -> None:
        self._bus = bus
        self._capacity = capacity
        self._heads: dict[int, int] = {}
        self._ready = asyncio.Event()

    async def offer(self, agent: int, head: int) -> None:
        if agent not in self._heads and len(self._heads) >= self._capacity:
            del self._heads[next(iter(self._heads))]
        self._heads[agent] = max(self._heads.get(agent, 0), head)
        self._ready.set()

    async def run(self) -> None:
        while True:
            await self._ready.wait()
            pending, self._heads = self._heads, {}
            self._ready.clear()
            for agent, head in pending.items():
                hint = TimelineHead(agent_id=agent, head_seq=str(head), freshness="fresh")
                _ = await self._bus.publish_best_effort(
                    hint.model_dump_json(), context="runtime_timeline"
                )


async def seal_record_timeline(
    conn: AsyncConnection, incarnation: RuntimeIncarnation, batch: SealBatch
) -> int | None:
    if not await timeline_schema(conn):
        return None
    return await append_under_owner_lock(conn, incarnation, batch)


class NativeTimelineSeal:
    def __init__(self, pool: AsyncConnectionSource) -> None:
        self.pool = pool

    async def __call__(self, incarnation: RuntimeIncarnation, batch: SealBatch) -> int | None:
        async with self.pool.connection() as conn:
            if not await timeline_schema(conn):
                return None
        return await append_seal(self.pool, incarnation, batch)
