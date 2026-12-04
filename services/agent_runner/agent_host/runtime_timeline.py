import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from psycopg import AsyncConnection

from base.agents.history.runtime_locators import source_key
from base.agents.history.timeline_item import TimelineItem
from base.agents.incarnation.write_lease import lock_runtime_writer
from base.agents.runtime_events.model import (
    MAX_SEAL_EVENTS,
    EffectIntent,
    EffectKind,
    IndexedEvent,
    SealBatch,
    SealEvent,
    TurnAnchor,
    key_bytes,
    publication_receipt_digest,
)
from base.agents.runtime_events.store import append_seal, append_under_owner_lock
from base.agents.runtime_events.timing import ObservationLedger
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


def external_timeline_origin(epoch: int, harness: str, session_id: str) -> str:
    return f"{epoch}/{harness}/{session_id}"


def timeline_id(source: str, entity: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"meiva:runtime:{source}:{entity}")


def external_input_turn_id(origin: str, generation: int, input_key: str) -> UUID:
    return timeline_id(origin, f"input/{generation}/{input_key}")


def item_kind(item: TimelineItem) -> RuntimeEventKind | None:
    return _ITEM_KINDS.get(item.kind)


def turn_event(
    agent: int,
    epoch: int,
    context: UUID,
    turn: UUID,
    *,
    boundary: Literal["opened", "ended"],
    at: datetime,
    anchor: TurnAnchor | None = None,
) -> IndexedEvent:
    kind = RuntimeEventKind(f"turn_{boundary}")
    key = source_key(agent, str(context), str(turn), kind.value)
    return IndexedEvent(
        epoch=epoch,
        context_id=context,
        turn_id=turn,
        kind=kind,
        source_key=key,
        semantic_digest=sha256(key.encode()).hexdigest(),
        visible=True,
        provenance=RuntimeProvenance.HOST,
        started_at=at,
        ended_at=at,
        turn_anchor=anchor,
    )


@dataclass(frozen=True)
class _OpenBoundary:
    turn_id: UUID
    started_at: datetime | None


@dataclass(frozen=True)
class _LastKnownEnd:
    ended_at: datetime | None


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
        opened = await aquery_one(
            conn,
            _OpenBoundary,
            """
            SELECT turn_id, started_at FROM agent_runtime_events
            WHERE agent_id=%s AND context_id=%s AND kind='turn_opened' AND turn_id IS NOT NULL
            ORDER BY seq DESC LIMIT 1
            """,
            (agent, scope.context_id),
        )
        if opened is None or opened.started_at is None:
            return None
        closing = turn_event(
            agent,
            scope.epoch,
            scope.context_id,
            opened.turn_id,
            boundary="ended",
            at=opened.started_at,
        )
        row = await aquery_one(
            conn,
            _LastKnownEnd,
            """
            SELECT (SELECT max(ended_at) FROM agent_runtime_events
                    WHERE agent_id=%s AND turn_id=%s AND block_id IS NOT NULL) AS ended_at
            WHERE NOT EXISTS (
                SELECT 1 FROM agent_runtime_events WHERE agent_id=%s AND source_key=%s
            )
            """,
            (agent, opened.turn_id, agent, key_bytes(closing.source_key)),
        )
        if row is None:
            return None
        if row.ended_at is not None:
            closing = turn_event(
                agent,
                scope.epoch,
                scope.context_id,
                opened.turn_id,
                boundary="ended",
                at=max(opened.started_at, row.ended_at),
            )
        return await append_batches(
            conn, incarnation, scope.epoch, scope.context_id, (closing,), ()
        )


def report_timing_coverage(
    observations: ObservationLedger, agent_id: int, harness: str, turn_id: UUID
) -> None:
    coverage = observations.take_coverage(str(turn_id))
    log = logger.warning if coverage.unmatched else logger.info
    log(
        "Runtime timeline timing coverage for agent {} on {}",
        agent_id,
        harness,
        event="runtime_timeline_timing_coverage",
        agent_id=agent_id,
        harness=harness,
        turn_id=str(turn_id),
        observed=coverage.observed,
        matched=coverage.matched,
        file_derived=coverage.file_derived,
        unmatched=coverage.unmatched,
    )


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
