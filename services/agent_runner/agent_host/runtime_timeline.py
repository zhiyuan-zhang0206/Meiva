from collections.abc import Awaitable, Callable

from psycopg import AsyncConnection

from base.agents.runtime_events.model import SealBatch
from base.agents.runtime_events.store import append_seal, append_under_owner_lock
from base.db.transaction import AsyncConnectionSource
from base.deploy.schema.forward_markers import RUNTIME_TIMELINE_INDEX
from base.native_process.runtime_incarnation import RuntimeIncarnation

type SealTimeline = Callable[
    [AsyncConnection, RuntimeIncarnation, SealBatch], Awaitable[int | None]
]


async def seal_record_timeline(
    conn: AsyncConnection, incarnation: RuntimeIncarnation, batch: SealBatch
) -> int | None:
    if (
        await (
            await conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name=%s", (RUNTIME_TIMELINE_INDEX,)
            )
        ).fetchone()
        is None
    ):
        return None
    return await append_under_owner_lock(conn, incarnation, batch)


class NativeTimelineSeal:
    def __init__(self, pool: AsyncConnectionSource) -> None:
        self.pool = pool

    async def __call__(self, incarnation: RuntimeIncarnation, batch: SealBatch) -> int | None:
        async with self.pool.connection() as conn:
            if (
                await (
                    await conn.execute(
                        "SELECT 1 FROM schema_migrations WHERE name=%s", (RUNTIME_TIMELINE_INDEX,)
                    )
                ).fetchone()
                is None
            ):
                return None
        return await append_seal(self.pool, incarnation, batch)
