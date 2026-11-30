# meiva:link agent/db/docs/db.md

from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from psycopg.rows import tuple_row
from psycopg_pool import AsyncConnectionPool

from agent.ownership.inbound import lock_inbound_owner
from base.agents.messages.inbound import InterruptReason
from base.db.transaction import async_write_transaction
from base.native_process.runtime_incarnation import RuntimeIncarnation, StopKind, StopRequest
from base.native_process.stop_timing import CANCEL_UNWIND_TIMEOUT_S, RESTART_INTERRUPT_GRACE_S


async def read_stop_request(
    pool: AsyncConnectionPool,
    incarnation: RuntimeIncarnation,
    turn: int,
    self_exit: Literal["restart", "terminate"] | None,
) -> StopRequest | None:
    lease = incarnation.write_lease
    if lease is None or lease.harness != "meiva":
        raise ValueError("stop request requires the original Native lease")
    async with async_write_transaction(pool) as conn, conn.cursor(row_factory=tuple_row) as cursor:
        await lock_inbound_owner(conn, incarnation.agent_id, incarnation=incarnation)
        _ = await cursor.execute(
            "SELECT id, kind, source, clock_timestamp() FROM inbound_messages WHERE agent_id=%s "
            "AND status IN ('pending','claimed') AND ("
            "(%s::text IS NOT NULL AND kind=%s AND source='self') OR "
            "(%s::text IS NULL AND source<>'self' AND (kind IN ('interrupt','terminate') OR "
            "(kind='restart' AND created_at <= clock_timestamp() - make_interval(secs => %s))))) "
            "ORDER BY id LIMIT 1",
            (incarnation.agent_id, self_exit, self_exit, self_exit, RESTART_INTERRUPT_GRACE_S),
        )
        row = await cursor.fetchone()
    return _stop_request_from_row(row, incarnation, turn, lease.id)


def _stop_request_from_row(
    row: tuple[object, ...] | None, incarnation: RuntimeIncarnation, turn: int, lease_id: UUID
) -> StopRequest | None:
    if row is None:
        return None
    command_id, kind, source, observed_at = row
    if (
        not isinstance(command_id, int)
        or kind not in ("restart", "interrupt", "terminate")
        or not isinstance(source, str)
        or not isinstance(observed_at, datetime)
    ):
        raise ValueError("invalid Native stop command")
    request_kind: StopKind = "self_restart" if source == "self" and kind == "restart" else kind
    return StopRequest(
        command_id=command_id,
        kind=request_kind,
        reason=InterruptReason.for_control(kind, source),
        source=source,
        lease_id=lease_id,
        generation=incarnation.generation,
        turn=turn,
        scope="foreground" if kind == "interrupt" else "session",
        deadline=observed_at + timedelta(seconds=CANCEL_UNWIND_TIMEOUT_S),
    )
