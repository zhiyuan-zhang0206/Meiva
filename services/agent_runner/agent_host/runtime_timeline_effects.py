import asyncio
from collections.abc import Awaitable, Callable

from psycopg.rows import class_row

from base.agents.runtime_events.model import (
    MAX_SEAL_EFFECTS,
    EffectKind,
    TimelineConflictError,
    publication_receipt_digest,
)
from base.agents.runtime_events.store import PendingEffect, acknowledge
from base.agents.to_user.delivery.reference import record_reference
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import Clock
from base.db.transaction import (
    AsyncConnectionSource,
    ConnectionSource,
    async_write_transaction,
    write_transaction,
)
from base.events.live.announce import publish_agent_updated
from base.events.live.bus import EventBus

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
        receipt = await settle(agent_id, row)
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
