# meiva:link agent/db/docs/db.md

from datetime import datetime, timedelta
from typing import Literal, LiteralString
from uuid import UUID

from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from agent.db.lifecycle_sql import LIFECYCLE_COMMAND_HEAD
from agent.ownership.inbound import lock_inbound_owner
from base.agents.messages.inbound import InterruptReason
from base.db.protocols import AsyncCursor
from base.db.transaction import async_write_transaction
from base.native_process.runtime_incarnation import (
    CheckpointSeal,
    RuntimeIncarnation,
    StopKind,
    StopReceipt,
    StopRequest,
)
from base.native_process.stop_timing import CANCEL_UNWIND_TIMEOUT_S, RESTART_INTERRUPT_GRACE_S

_STOP_ELIGIBLE: LiteralString = (
    "SELECT i.id, i.kind, i.source, statement_timestamp(), am.last_admission_at, "
    "i.payload->'native_stop_request' "
    "FROM inbound_messages i JOIN agents_meta am ON am.id=i.agent_id "
    "WHERE i.agent_id=%s AND i.status IN ('pending','claimed') "
    "AND i.payload->'native_stop_result' IS NULL AND ("
    "(%s::text IS NOT NULL AND i.kind='restart' AND i.source='self') OR "
    "(%s::text IS NULL AND i.source<>'self' AND (i.kind='interrupt' OR "
    "(i.kind='restart' AND i.created_at <= statement_timestamp() - make_interval(secs => %s))))) "
    "AND (i.kind='interrupt' OR i.id=(" + LIFECYCLE_COMMAND_HEAD + ")) "
    "AND (i.payload->'native_stop_target' IS NULL OR ("
    "i.payload->'native_stop_target'->>'lease_id'=am.write_lease_id::text AND "
    "i.payload->'native_stop_target'->>'generation'=am.runtime_generation::text AND "
    "(i.payload->'native_stop_target'->>'admission_at')::timestamptz=am.last_admission_at)) "
    "AND (i.payload->'native_stop_request' IS NULL OR ("
    "i.payload->'native_stop_request'->>'lease_id'=am.write_lease_id::text AND "
    "i.payload->'native_stop_request'->>'generation'=am.runtime_generation::text AND "
    "(i.payload->'native_stop_request'->>'admission_at')::timestamptz=am.last_admission_at "
    "AND i.payload->'native_stop_request'->>'turn'=%s::text)) "
    "ORDER BY i.id LIMIT 1 FOR UPDATE OF i"
)


async def claim_stop_request(
    pool: AsyncConnectionPool,
    incarnation: RuntimeIncarnation,
    turn: int,
    self_exit: Literal["restart"] | None,
) -> StopRequest | None:
    lease = incarnation.write_lease
    if lease is None or lease.harness != "meiva":
        raise ValueError("stop request requires the original Native lease")
    async with async_write_transaction(pool) as conn, conn.cursor(row_factory=tuple_row) as cursor:
        await lock_inbound_owner(conn, incarnation.agent_id, incarnation=incarnation)
        _ = await cursor.execute(
            _STOP_ELIGIBLE,
            (
                incarnation.agent_id,
                self_exit,
                self_exit,
                RESTART_INTERRUPT_GRACE_S,
                incarnation.agent_id,
                turn,
            ),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        request, existing = _request_from_row(row, incarnation, turn, lease.id)
        if not existing:
            await _assign_stop(cursor, incarnation.agent_id, request)
        return request


def _request_from_row(
    row: tuple[object, ...], incarnation: RuntimeIncarnation, turn: int, lease_id: UUID
) -> tuple[StopRequest, bool]:
    match row:
        case (
            int() as command_id,
            str() as kind,
            str() as source,
            datetime() as now,
            datetime() as admission,
            existing,
        ):
            pass
        case _:
            raise ValueError("invalid Native stop command")
    if kind not in ("restart", "interrupt"):
        raise ValueError("invalid Native stop kind")
    if existing is not None:
        request = StopRequest.model_validate(existing)
        if (request.command_id, request.generation) != (command_id, incarnation.generation):
            raise ValueError("Native stop command identity changed")
        return request, True
    request_kind: StopKind = "self_restart" if source == "self" and kind == "restart" else kind
    return StopRequest(
        command_id=command_id,
        kind=request_kind,
        reason=InterruptReason.for_control(kind, source),
        source=source,
        lease_id=lease_id,
        generation=incarnation.generation,
        admission_at=admission,
        turn=turn,
        scope="foreground" if kind == "interrupt" else "session",
        deadline=now + timedelta(seconds=CANCEL_UNWIND_TIMEOUT_S),
    ), False


async def _assign_stop(
    cursor: AsyncCursor[tuple[object, ...]], agent_id: int, request: StopRequest
) -> None:
    _ = await cursor.execute(
        "UPDATE inbound_messages SET "
        "payload=COALESCE(payload, '{}'::jsonb) || jsonb_build_object('native_stop_request', %s::jsonb), "
        "status=CASE WHEN kind='interrupt' THEN 'claimed' ELSE status END, "
        "claimed_at=CASE WHEN kind='interrupt' THEN COALESCE(claimed_at, statement_timestamp()) "
        "ELSE claimed_at END WHERE agent_id=%s AND id=%s",
        (Jsonb(request.model_dump(mode="json")), agent_id, request.command_id),
    )


async def apply_stop_receipts(
    cursor: AsyncCursor[tuple[object, ...]], seal: CheckpointSeal
) -> None:
    for receipt in sorted(seal.stop_receipts, key=lambda value: value.request.command_id):
        await _settle_claimed_stop(cursor, seal.agent_id, receipt)


async def _settle_claimed_stop(
    cursor: AsyncCursor[tuple[object, ...]], agent_id: int, receipt: StopReceipt
) -> None:
    _ = await cursor.execute(
        "UPDATE inbound_messages SET "
        "payload=payload || jsonb_build_object('native_stop_result', %s::text), "
        "status=CASE WHEN kind='interrupt' THEN 'done' ELSE status END "
        "WHERE agent_id=%s AND id=%s AND payload->'native_stop_request'=%s::jsonb "
        "AND (payload->>'native_stop_result' IS NULL OR payload->>'native_stop_result'=%s) "
        "RETURNING id",
        (
            receipt.state,
            agent_id,
            receipt.request.command_id,
            Jsonb(receipt.request.model_dump(mode="json")),
            receipt.state,
        ),
    )
    if await cursor.fetchone() is None:
        raise RuntimeError(f"Native stop receipt changed for command {receipt.request.command_id}")


async def fence_retired_stops(
    pool: AsyncConnectionPool, incarnation: RuntimeIncarnation, turn: int
) -> None:
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, incarnation.agent_id, incarnation=incarnation)
        _ = await conn.execute(
            "UPDATE inbound_messages i SET "
            "payload=i.payload || jsonb_build_object('native_stop_result', "
            "CASE WHEN %s>1 AND i.kind='interrupt' AND i.payload->'native_stop_request' IS NULL "
            "AND (i.payload->'native_stop_target'->>'admission_at')::timestamptz=am.last_admission_at "
            "THEN 'target_gone' ELSE 'fenced' END), "
            "status=CASE WHEN i.kind='interrupt' THEN 'done' ELSE i.status END "
            "FROM agents_meta am WHERE i.agent_id=%s AND am.id=i.agent_id "
            "AND i.kind IN ('interrupt','restart') AND i.status IN ('pending','claimed') "
            "AND i.payload->'native_stop_result' IS NULL "
            "AND ((i.payload->'native_stop_request' IS NOT NULL AND ("
            "i.payload->'native_stop_request'->>'lease_id'<>am.write_lease_id::text OR "
            "i.payload->'native_stop_request'->>'generation'<>am.runtime_generation::text OR "
            "(i.payload->'native_stop_request'->>'admission_at')::timestamptz<>am.last_admission_at "
            "OR i.payload->'native_stop_request'->>'turn'<>%s::text)) "
            "OR (i.payload->'native_stop_target' IS NOT NULL AND ("
            "i.payload->'native_stop_target'->>'lease_id'<>am.write_lease_id::text OR "
            "i.payload->'native_stop_target'->>'generation'<>am.runtime_generation::text OR "
            "(i.payload->'native_stop_target'->>'admission_at')::timestamptz<>am.last_admission_at)) "
            "OR (%s>1 AND i.kind='interrupt' AND i.payload->'native_stop_target' IS NOT NULL "
            "AND i.payload->'native_stop_request' IS NULL))",
            (turn, incarnation.agent_id, turn, turn),
        )


async def claim_stall_request(
    pool: AsyncConnectionPool, incarnation: RuntimeIncarnation, turn: int, unwind_timeout_s: float
) -> StopRequest:
    lease = incarnation.write_lease
    if lease is None or lease.harness != "meiva":
        raise ValueError("stall requires the admitted Native lease")
    async with async_write_transaction(pool) as conn, conn.cursor(row_factory=tuple_row) as cursor:
        await lock_inbound_owner(conn, incarnation.agent_id, incarnation=incarnation)
        _ = await cursor.execute(
            "INSERT INTO inbound_messages (agent_id, kind, source, content, status, claimed_at) "
            "VALUES (%s, 'interrupt', 'system:stall_guard', '', 'claimed', statement_timestamp()) "
            "RETURNING id, claimed_at, "
            "(SELECT last_admission_at FROM agents_meta WHERE id=%s)",
            (incarnation.agent_id, incarnation.agent_id),
        )
        row = await cursor.fetchone()
        match row:
            case int() as command_id, datetime() as claimed_at, datetime() as admission:
                pass
            case _:
                raise RuntimeError("stall claim did not return its target")
        request = StopRequest(
            command_id=command_id,
            kind="stall",
            reason=InterruptReason.SYSTEM,
            source="system:stall_guard",
            lease_id=lease.id,
            generation=incarnation.generation,
            admission_at=admission,
            turn=turn,
            scope="foreground",
            deadline=claimed_at + timedelta(seconds=unwind_timeout_s),
        )
        await _assign_stop(cursor, incarnation.agent_id, request)
        return request


async def seal_unwound_stop(
    pool: AsyncConnectionPool,
    incarnation: RuntimeIncarnation,
    receipt: StopReceipt,
    first_stop: StopRequest | None,
) -> None:
    lease = incarnation.write_lease
    if lease is None or not receipt.request.target.matches_owner(incarnation.generation, lease.id):
        return
    if first_stop is not None and not receipt.request.target.matches_turn(first_stop.target):
        raise ValueError("Native first stop targets a different turn")
    agent_id = incarnation.agent_id
    async with async_write_transaction(pool) as conn, conn.cursor(row_factory=tuple_row) as cursor:
        await lock_inbound_owner(conn, agent_id, incarnation=incarnation)
        if first_stop is not None:
            _ = await conn.execute(
                "WITH cut AS (SELECT checkpoint_id FROM checkpoints WHERE thread_id=%s "
                "AND checkpoint_ns='' ORDER BY checkpoint_id DESC LIMIT 1) "
                "UPDATE checkpoints AS p SET metadata=p.metadata || "
                "jsonb_build_object('native_terminal_stop', %s::jsonb) FROM cut "
                "WHERE p.thread_id=%s AND p.checkpoint_ns='' AND p.checkpoint_id=cut.checkpoint_id",
                (str(agent_id), Jsonb(first_stop.model_dump(mode="json")), str(agent_id)),
            )
        await _settle_claimed_stop(cursor, agent_id, receipt)
