from dataclasses import dataclass

from psycopg import AsyncConnection
from psycopg.rows import class_row

from base.agents.incarnation.write_lease import lock_runtime_writer
from base.db.rows import aquery_one
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.native_process.runtime_incarnation import RuntimeIncarnation


@dataclass(frozen=True, slots=True)
class SessionFacts:
    created_epoch: int | None = None
    blocked_epoch: int | None = None


async def _available(conn: AsyncConnection) -> bool:
    result = await conn.execute(
        "SELECT EXISTS (SELECT FROM pg_attribute "
        "WHERE attrelid=to_regclass('public.runtime_harness_session_facts') "
        "AND attname='released_at' AND NOT attisdropped)"
    )
    return await result.fetchone() == (True,)


async def read_session_facts(
    conn: AsyncConnection, agent: int, harness: str, session: str
) -> SessionFacts:
    if not await _available(conn):
        return SessionFacts()
    row = await aquery_one(
        conn,
        SessionFacts,
        """
        SELECT created_epoch, CASE WHEN released_at IS NULL THEN blocked_epoch END AS blocked_epoch
        FROM runtime_harness_session_facts
        WHERE agent_id=%s AND harness=%s AND session_id=%s
        """,
        (agent, harness, session),
    )
    return row if row is not None else SessionFacts()


async def session_is_blocked(
    pool: AsyncConnectionSource, agent: int, harness: str, session: str
) -> bool:
    async with pool.connection() as conn:
        return (await read_session_facts(conn, agent, harness, session)).blocked_epoch is not None


async def record_session_creation(
    pool: AsyncConnectionSource,
    owner: RuntimeIncarnation,
    session: str,
    creation_epoch: int | None = None,
) -> None:
    lease = owner.write_lease
    if lease is None or lease.epoch is None:
        return
    epoch = lease.epoch if creation_epoch is None else creation_epoch
    if not 0 <= epoch <= lease.epoch:
        raise ValueError("session creation epoch is outside the admitted lifetime")
    async with async_write_transaction(pool) as conn:
        if not await _available(conn):
            return
        _ = await lock_runtime_writer(conn, owner)
        _ = await conn.execute(
            """
            INSERT INTO runtime_harness_session_facts (agent_id,harness,session_id,created_epoch)
            VALUES (%s,%s,%s,%s) ON CONFLICT (agent_id,harness,session_id) DO NOTHING
            """,
            (owner.agent_id, lease.harness, session, epoch),
        )


@dataclass(frozen=True, slots=True)
class _GuardedSession:
    session_id: str


async def _limit_fence_locks(conn: AsyncConnection, seconds: float) -> None:
    _ = await conn.execute("SELECT set_config('lock_timeout', %s, true)", (f"{seconds:g}s",))


async def block_session_resumes(
    pool: AsyncConnectionSource,
    owner: RuntimeIncarnation,
    sessions: tuple[str, ...],
    *,
    lock_timeout: float,
) -> tuple[str, ...] | None:
    lease = owner.write_lease
    if lease is None or lease.epoch is None or not sessions:
        return ()
    async with async_write_transaction(pool) as conn:
        await _limit_fence_locks(conn, lock_timeout)
        if not await _available(conn):
            return None
        _ = await lock_runtime_writer(conn, owner)
        async with conn.cursor(row_factory=class_row(_GuardedSession)) as cur:
            _ = await cur.execute(
                """
                INSERT INTO runtime_harness_session_facts (agent_id,harness,session_id,blocked_epoch)
            SELECT %s,%s,session_id,%s FROM unnest(%s::text[]) AS source(session_id)
            ON CONFLICT (agent_id,harness,session_id) DO UPDATE
                SET blocked_epoch=EXCLUDED.blocked_epoch, released_at=NULL
            WHERE runtime_harness_session_facts.blocked_epoch IS NULL
               OR runtime_harness_session_facts.released_at IS NOT NULL
            RETURNING session_id
            """,
                (owner.agent_id, lease.harness, lease.epoch, list(sessions)),
            )
            return tuple(row.session_id for row in await cur.fetchall())


async def release_session_resumes(
    pool: AsyncConnectionSource,
    owner: RuntimeIncarnation,
    sessions: tuple[str, ...],
    *,
    lock_timeout: float,
) -> None:
    lease = owner.write_lease
    if lease is None or lease.epoch is None:
        raise ValueError("releasing session resume fences requires the departing epoch")
    async with async_write_transaction(pool) as conn:
        await _limit_fence_locks(conn, lock_timeout)
        _ = await lock_runtime_writer(conn, owner)
        _ = await conn.execute(
            """
            UPDATE runtime_harness_session_facts SET released_at=statement_timestamp()
            WHERE agent_id=%s AND harness=%s AND session_id=ANY(%s) AND blocked_epoch=%s
              AND released_at IS NULL
            """,
            (owner.agent_id, lease.harness, list(sessions), lease.epoch),
        )
