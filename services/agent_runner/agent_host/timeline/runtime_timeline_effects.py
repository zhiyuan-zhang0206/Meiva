import asyncio
from collections.abc import Awaitable, Callable

from psycopg import Error as DatabaseError
from psycopg.rows import class_row, scalar_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from base.agents.runtime_events.model import (
    MAX_SEAL_EFFECTS,
    EffectKind,
    TimelineConflictError,
    publication_receipt_digest,
)
from base.agents.runtime_events.store import (
    PendingEffect,
    acknowledge,
    mark_publication_missing_evidence,
)
from base.agents.to_user.delivery.reference import PublicationKeyConflictError, record_reference
from base.agents.to_user.delivery.store import DeliveryConflictError
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import Clock
from base.db import Database
from base.db.transaction import (
    AsyncConnectionSource,
    ConnectionSource,
    async_write_transaction,
    write_transaction,
)
from base.events.live.announce import publish_agent_updated
from base.events.live.bus import EventBus
from base.log import logger
from services.agent_runner.agent_host.runtime_timeline import timeline_schema

# meiva:link base/deploy/schema/docs/migrations.md
type SettleEffect = Callable[[int, PendingEffect], Awaitable[bytes | None]]


async def reconcile_effects(
    pool: AsyncConnectionSource, agent_id: int, kind: EffectKind, settle: SettleEffect
) -> int:
    async with pool.connection() as conn, conn.cursor(row_factory=class_row(PendingEffect)) as cur:
        await cur.execute(
            """
            SELECT e.effect_no,e.business_key,e.receipt_ref,e.receipt_digest,
                   e.source_key,e.delivery_mode
            FROM agent_runtime_effects e
            JOIN agent_runtime_streams s USING (agent_id)
            WHERE e.agent_id=%s AND e.kind=%s AND e.state='pending' AND s.active
            ORDER BY e.effect_no LIMIT %s
            """,
            (agent_id, kind.value, MAX_SEAL_EFFECTS),
        )
        rows = await cur.fetchall()
    verified: list[tuple[int, bytes]] = []
    for row in rows:
        try:
            receipt = await settle(agent_id, row)
        except PublicationKeyConflictError as exc:
            async with async_write_transaction(pool) as conn:
                await mark_publication_missing_evidence(conn, agent_id, row)
            logger.warning(
                "Timeline publication for agent {} effect {} conflicts with publication {}",
                agent_id,
                row.effect_no,
                exc.publication_id,
            )
            continue
        if receipt is not None:
            verified.append((row.effect_no, receipt))
    if verified:
        async with async_write_transaction(pool) as conn:
            for effect_no, digest in verified:
                await acknowledge(conn, agent_id, kind, effect_no, digest)
    return len(verified)


def publication_settler(pool: ConnectionSource, clock: Clock, bus: EventBus) -> SettleEffect:
    async def settle(agent_id: int, effect: PendingEffect) -> bytes:
        key, mode = effect.source_key, effect.delivery_mode
        if key is None or mode is None:
            raise ValueError("An automatic publication effect needs a reference and delivery mode")
        digest = publication_receipt_digest(effect.business_key, key, mode)
        if digest != effect.receipt_digest:
            raise TimelineConflictError("Publication intent disagrees with its sealed identity")

        def deliver() -> None:
            with write_transaction(pool) as conn:
                record_reference(
                    conn,
                    agent_id,
                    effect.business_key,
                    key,
                    mode=UserDeliveryMode(mode),
                    created_at=clock.now(),
                )

        await asyncio.to_thread(deliver)
        await publish_agent_updated(bus, agent_id)
        return digest

    return settle


async def _pending_agents(
    pool: AsyncConnectionSource, machine: str, after: int, limit: int
) -> list[int]:
    async with pool.connection() as conn, conn.cursor(row_factory=scalar_row) as cur:
        if not await timeline_schema(conn):
            return []
        await cur.execute(
            """
            SELECT a.id FROM agents_meta a JOIN agent_runtime_streams s ON s.agent_id=a.id
            WHERE a.machine=%s AND a.id>%s AND s.active AND EXISTS (
                SELECT FROM agent_runtime_effects e WHERE e.agent_id=a.id
                AND e.kind='publication' AND e.state='pending'
            )
            ORDER BY a.id LIMIT %s
            """,
            (machine, after, limit),
        )
        return await cur.fetchall()


async def run_publication_worker(
    db: Database, clock: Clock, bus: EventBus, machine: str, *, interval: float, budget: int
) -> None:
    publish_pool = db.pool(min_size=0, max_size=1, timeout=interval)
    try:
        async with db.async_pool(
            AsyncConnectionPool, min_size=0, max_size=1, timeout=interval
        ) as timeline_pool:
            settle = publication_settler(publish_pool, clock, bus)
            after = 0
            while True:
                try:
                    agents = await _pending_agents(timeline_pool, machine, after, budget)
                    after = agents[-1] if agents and len(agents) == budget else 0
                    await _reconcile_agents(timeline_pool, agents, settle)
                except (DatabaseError, PoolTimeout) as exc:
                    logger.warning("Timeline publication scan deferred: {}", type(exc).__name__)
                await asyncio.sleep(interval)
    finally:
        await asyncio.to_thread(publish_pool.close)


async def _reconcile_agents(
    pool: AsyncConnectionSource, agents: list[int], settle: SettleEffect
) -> None:
    for agent in agents:
        try:
            _ = await reconcile_effects(pool, agent, EffectKind.PUBLICATION, settle)
        except (DeliveryConflictError, TimelineConflictError) as exc:
            logger.warning(
                "Timeline publication for agent {} awaits reconciliation: {}",
                agent,
                type(exc).__name__,
            )
