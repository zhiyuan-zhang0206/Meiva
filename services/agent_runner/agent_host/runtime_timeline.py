import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from uuid import NAMESPACE_URL, UUID, uuid5

from psycopg import AsyncConnection

from base.agents.history.timeline_item import TimelineItem
from base.agents.incarnation.write_lease import lock_runtime_writer
from base.agents.runtime_events.boundaries import dangling_turns
from base.agents.runtime_events.model import (
    MAX_SEAL_EVENTS,
    EffectIntent,
    EffectKind,
    SealBatch,
    SealEvent,
    key_bytes,
    publication_receipt_digest,
)
from base.agents.runtime_events.pending_publication import (
    PendingPublication,
    mark_unattributed_publications,
    pending_publications,
    warn_unattributed_publications,
)
from base.agents.runtime_events.store import append_seal, append_under_owner_lock
from base.agents.runtime_events.timing import BlockIdentity, BlockObservation, ObservationLedger
from base.api_contracts.runtime_event import RuntimeEventKind
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import aquery_one
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.deploy.schema.forward_markers import RUNTIME_PUBLICATION_REFERENCE, RUNTIME_TIMELINE_INDEX
from base.events.live.bus import EventBus
from base.events.live.projection import TimelineHead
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


def external_timeline_origin(epoch: int, harness: str, session_id: str) -> str:
    return f"{epoch}/{harness}/{session_id}"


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
        scope = await active_scope(conn, agent, mode)
        if scope is None or scope.epoch != lease.epoch:
            return None
        _ = await lock_runtime_writer(conn, incarnation)
        turns = await dangling_turns(conn, agent_id=agent, include_running=True)
        if not turns:
            return None
        turn = turns[0]
        if (turn.epoch, turn.context_id) != (scope.epoch, scope.context_id):
            return None
        return await append_batches(
            conn, incarnation, turn.epoch, turn.context_id, (turn.end_event(),), ()
        )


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


async def reconcile_record_publications(
    pool: AsyncConnectionSource,
    incarnation: RuntimeIncarnation,
    scope: TimelineScope,
    origin: str,
    turn_id: UUID,
    observations: ObservationLedger,
    *,
    turn_ended: bool,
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
            SELECT b.binding_id FROM runtime_record_bindings b
            WHERE b.agent_id=%s AND b.epoch=%s AND b.state='active'
              AND concat(b.epoch, '/', b.harness, '/', b.session_id)=%s
              AND EXISTS (
                  SELECT 1 FROM runtime_source_facts f
                  WHERE f.binding_id=b.binding_id AND f.source_kind='record'
                    AND f.fact_key LIKE 'timeline-publication-pending:%%'
              )
            """,
            (agent_id, scope.epoch, origin),
        )
        if binding is None:
            return
        binding_id = binding.binding_id
        pending = await pending_publications(conn, binding_id)
        ready: list[PendingPublication] = []
        waiting: list[PendingPublication] = []
        for row in pending:
            observation = observations.get(BlockIdentity(str(turn_id), "reply", str(row.block_id)))
            if observation is not None and observation.ended_at is not None:
                ready.append(row)
            else:
                waiting.append(row)
        if ready:
            _ = await append_batches(
                conn,
                incarnation,
                scope.epoch,
                scope.context_id,
                (),
                [row.effect(mode) for row in ready],
            )
        reported = (
            await mark_unattributed_publications(conn, binding_id, waiting) if turn_ended else []
        )
    warn_unattributed_publications(agent_id, reported)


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
