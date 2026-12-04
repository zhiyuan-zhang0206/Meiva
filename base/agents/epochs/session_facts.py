from dataclasses import dataclass

from psycopg import AsyncConnection

from base.agents.incarnation.write_lease import lock_runtime_writer
from base.db.rows import aquery_one
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.native_process.runtime_incarnation import RuntimeIncarnation


@dataclass(frozen=True, slots=True)
class SessionFacts:
    created_epoch: int | None = None
    blocked_epoch: int | None = None


async def read_session_facts(
    conn: AsyncConnection, agent: int, harness: str, session: str
) -> SessionFacts:
    row = await aquery_one(
        conn,
        SessionFacts,
        """
        SELECT created_epoch, blocked_epoch FROM runtime_harness_session_facts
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
    pool: AsyncConnectionSource, owner: RuntimeIncarnation, session: str
) -> None:
    lease = owner.write_lease
    if lease is None or lease.epoch is None:
        return
    async with async_write_transaction(pool) as conn:
        _ = await lock_runtime_writer(conn, owner)
        _ = await conn.execute(
            """
            INSERT INTO runtime_harness_session_facts (agent_id,harness,session_id,created_epoch)
            VALUES (%s,%s,%s,%s) ON CONFLICT (agent_id,harness,session_id) DO NOTHING
            """,
            (owner.agent_id, lease.harness, session, lease.epoch),
        )


async def block_session_resume(
    pool: AsyncConnectionSource, owner: RuntimeIncarnation, session: str
) -> None:
    lease = owner.write_lease
    if lease is None or lease.epoch is None:
        return
    async with async_write_transaction(pool) as conn:
        _ = await lock_runtime_writer(conn, owner)
        _ = await conn.execute(
            """
            INSERT INTO runtime_harness_session_facts (agent_id,harness,session_id,blocked_epoch)
            VALUES (%s,%s,%s,%s) ON CONFLICT (agent_id,harness,session_id) DO UPDATE
            SET blocked_epoch=COALESCE(runtime_harness_session_facts.blocked_epoch,EXCLUDED.blocked_epoch)
            """,
            (owner.agent_id, lease.harness, session, lease.epoch),
        )
