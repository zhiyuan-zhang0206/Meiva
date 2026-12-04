from loguru import logger
from psycopg import DatabaseError

from base.agents.epochs.write import birth_epoch
from base.agents.incarnation.write_lease import LockedOwner, read_write_lease
from base.db.protocols import AsyncConnectionLike
from base.deploy.schema.forward_markers import RUNTIME_TIMELINE_INDEX
from base.native_process.runtime_incarnation import RuntimeWriteLease


async def activate_admitted_stream(
    conn: AsyncConnectionLike, agent_id: int, row: LockedOwner, lease: RuntimeWriteLease
) -> RuntimeWriteLease:
    try:
        activated = await _activate_admitted_stream(conn, agent_id, lease)
        if activated and lease.epoch is None:
            return await read_write_lease(conn, agent_id, row, lease.id, lease.activation_version)
        return lease
    except (DatabaseError, ValueError) as exc:
        logger.warning("Agent {} runtime stream admission failed: {}", agent_id, type(exc).__name__)
        raise


async def _activate_admitted_stream(
    conn: AsyncConnectionLike, agent_id: int, lease: RuntimeWriteLease
) -> bool:
    marker = await conn.execute(
        "SELECT 1 FROM schema_migrations WHERE name=%s", (RUNTIME_TIMELINE_INDEX,)
    )
    if await marker.fetchone() is None:
        return False
    epoch = lease.epoch
    if epoch is None:
        epochs = await conn.execute(
            "SELECT 1 FROM agent_harness_epochs WHERE agent_id=%s LIMIT 1", (agent_id,)
        )
        if await epochs.fetchone() is not None:
            raise ValueError(f"agent {agent_id} has harness history but no open epoch")
        stmt, params = birth_epoch(agent_id, harness=lease.harness, model=None)
        _ = await conn.execute(stmt, params)
        epoch = 0
    result = await conn.execute(
        """
        INSERT INTO agent_runtime_streams
            (agent_id, epoch, context_id, active, admitted_history_cutoff_at)
        VALUES (%s, %s, gen_random_uuid(), TRUE, date_trunc('milliseconds', clock_timestamp()))
        ON CONFLICT (agent_id) DO UPDATE SET
            active = TRUE,
            admitted_history_cutoff_at = EXCLUDED.admitted_history_cutoff_at
        WHERE NOT agent_runtime_streams.active
        RETURNING agent_id
        """,
        (agent_id, epoch),
    )
    return await result.fetchone() is not None
