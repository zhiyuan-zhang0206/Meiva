import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from loguru import logger
from psycopg import DatabaseError

from base.agents.epochs.write import birth_epoch
from base.agents.incarnation.write_lease import LockedOwner, read_write_lease
from base.api_contracts.agent_contract import Harness
from base.db.protocols import AsyncConnectionLike
from base.deploy.schema.forward_markers import RUNTIME_STREAM_ADMISSION, RUNTIME_TIMELINE_INDEX
from base.native_process.runtime_incarnation import RuntimeWriteLease


class AdmittedRecordChangedError(ValueError):
    pass


class ResidentAdmissionNeedsPreflightError(ValueError):
    pass


@dataclass(frozen=True)
class PreparedRecordActivation:
    bind: Callable[[AsyncConnectionLike, int, RuntimeWriteLease], Awaitable[None]]
    verify: Callable[[], None]
    check_stamps: Callable[[], None]


async def verify_prepared_record(prepared: PreparedRecordActivation | None) -> None:
    if prepared is not None:
        await asyncio.to_thread(prepared.verify)


async def activate_admitted_stream(
    conn: AsyncConnectionLike,
    agent_id: int,
    row: LockedOwner,
    lease: RuntimeWriteLease,
    prepared_record: PreparedRecordActivation | None,
    *,
    require_active_epoch: bool = False,
) -> RuntimeWriteLease:
    try:
        return await _activate_admitted_stream(
            conn, agent_id, row, lease, prepared_record, require_active_epoch=require_active_epoch
        )
    except (AdmittedRecordChangedError, ResidentAdmissionNeedsPreflightError):
        raise
    except (DatabaseError, OSError, TypeError, ValueError) as exc:
        logger.warning("Agent {} runtime stream admission failed: {}", agent_id, exc)
        raise


async def _activate_admitted_stream(
    conn: AsyncConnectionLike,
    agent_id: int,
    row: LockedOwner,
    lease: RuntimeWriteLease,
    prepared_record: PreparedRecordActivation | None,
    *,
    require_active_epoch: bool,
) -> RuntimeWriteLease:
    marker = await conn.execute(
        "SELECT name FROM schema_migrations WHERE name IN (%s, %s)",
        (RUNTIME_STREAM_ADMISSION, RUNTIME_TIMELINE_INDEX),
    )
    if len(await marker.fetchall()) != 2:
        if require_active_epoch:
            raise ResidentAdmissionNeedsPreflightError
        return lease
    stream = await conn.execute(
        "SELECT epoch FROM agent_runtime_streams WHERE agent_id=%s AND active", (agent_id,)
    )
    active = await stream.fetchone()
    if require_active_epoch and (lease.epoch is None or active != (lease.epoch,)):
        raise ResidentAdmissionNeedsPreflightError
    if active is not None:
        return lease
    return await _activate_missing_stream(conn, agent_id, row, lease, prepared_record)


async def _activate_missing_stream(
    conn: AsyncConnectionLike,
    agent_id: int,
    row: LockedOwner,
    lease: RuntimeWriteLease,
    prepared_record: PreparedRecordActivation | None,
) -> RuntimeWriteLease:
    native = lease.harness == Harness.MEIVA.value
    if not native and prepared_record is None:
        return lease
    if lease.epoch is None:
        epochs = await conn.execute(
            "SELECT 1 FROM agent_harness_epochs WHERE agent_id=%s LIMIT 1", (agent_id,)
        )
        if await epochs.fetchone() is not None:
            raise ValueError(f"agent {agent_id} has harness history but no open epoch")
        stmt, params = birth_epoch(agent_id, harness=lease.harness, model=None)
        _ = await conn.execute(stmt, params)
        lease = await read_write_lease(conn, agent_id, row, lease.id, lease.activation_version)
    if lease.epoch is None:
        raise ValueError(f"agent {agent_id} does not have an open epoch after activation")

    checkpoint_id = None
    if native:
        checkpoint = await conn.execute(
            "SELECT checkpoint_id FROM checkpoints WHERE thread_id=%s AND checkpoint_ns='' "
            "ORDER BY checkpoint_id DESC LIMIT 1",
            (str(agent_id),),
        )
        saved = await checkpoint.fetchone()
        checkpoint_id = saved[0] if saved is not None else None
    elif prepared_record is not None:
        await prepared_record.bind(conn, agent_id, lease)

    _ = await conn.execute(
        """
        INSERT INTO agent_runtime_streams
            (agent_id, epoch, context_id, active, native_history_checkpoint_id)
        VALUES (%s, %s, gen_random_uuid(), TRUE, %s)
        ON CONFLICT (agent_id) DO UPDATE SET
            epoch=EXCLUDED.epoch, active=TRUE,
            native_history_checkpoint_id=EXCLUDED.native_history_checkpoint_id
        WHERE NOT agent_runtime_streams.active
        """,
        (agent_id, lease.epoch, checkpoint_id),
    )
    return lease
