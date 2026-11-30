# meiva:link agent/db/docs/db.md

from datetime import datetime

from psycopg.rows import tuple_row
from psycopg_pool import AsyncConnectionPool

from agent.ownership.inbound import lock_inbound_owner
from base.db.protocols import AsyncConnectionLike, AsyncCursor
from base.db.transaction import async_write_transaction
from base.native_process.runtime_incarnation import (
    NATIVE_CHECKPOINT_METADATA,
    CheckpointSeal,
    ClaimAttempt,
    RowDisposition,
    RowVerdict,
    RuntimeIncarnation,
)

NATIVE_CLAIM_LEASE = "native_claim_lease"


async def _apply_attempt(
    cursor: AsyncCursor[tuple[object, ...]],
    agent_id: int,
    lease_id: str,
    verdict: RowVerdict,
) -> None:
    disposition = verdict.disposition
    _ = await cursor.execute(
        "UPDATE inbound_messages SET "
        "status = CASE %s WHEN 'consume' THEN 'done' WHEN 'defer' THEN 'pending' ELSE status END, "
        "claimed_at = CASE WHEN %s = 'defer' THEN NULL ELSE claimed_at END, "
        "payload = CASE WHEN %s = 'unknown' THEN payload || '{\"native_execution_unknown\":true}' "
        "ELSE NULLIF(payload - 'native_claim_lease', '{}'::jsonb) END "
        "WHERE agent_id=%s AND id=%s AND kind='chat' AND status='claimed' "
        "AND claimed_at=%s AND payload->>'native_claim_lease'=%s RETURNING id",
        (
            disposition,
            disposition,
            disposition,
            agent_id,
            verdict.attempt.row_id,
            verdict.attempt.claimed_at,
            lease_id,
        ),
    )
    if await cursor.fetchone() is None:
        raise RuntimeError(
            f"Native verdict {disposition} has no matching claimed attempt for row "
            f"{verdict.attempt.row_id}"
        )


async def defer_native_attempts(
    pool: AsyncConnectionPool,
    incarnation: RuntimeIncarnation,
    attempts: tuple[ClaimAttempt, ...],
) -> None:
    lease = incarnation.write_lease
    if lease is None:
        raise ValueError("Native deferral requires a write lease")
    async with async_write_transaction(pool) as conn, conn.cursor(row_factory=tuple_row) as cursor:
        await lock_inbound_owner(conn, incarnation.agent_id, incarnation=incarnation)
        for attempt in sorted(attempts, key=lambda entry: entry.row_id):
            await _apply_attempt(
                cursor,
                incarnation.agent_id,
                str(lease.id),
                RowVerdict(attempt=attempt, disposition=RowDisposition.DEFER),
            )


async def apply_checkpoint_seal(
    cursor: AsyncCursor[tuple[object, ...]], seal: CheckpointSeal
) -> None:
    attempts = [verdict.attempt for verdict in seal.verdicts]
    if len(set(attempts)) != len(attempts):
        raise ValueError("Native checkpoint contains duplicate attempt verdicts")
    for verdict in sorted(seal.verdicts, key=lambda entry: entry.attempt.row_id):
        # meiva:link services/docs/agent_runner_side/checkpoint-writes.md
        if verdict.disposition is not RowDisposition.DEFER:
            await _apply_attempt(cursor, seal.agent_id, str(seal.lease_id), verdict)


async def recover_native_attempts(
    pool: AsyncConnectionPool,
    incarnation: RuntimeIncarnation,
) -> None:
    lease = incarnation.write_lease
    if lease is None or lease.harness != "meiva":
        return
    agent_id = incarnation.agent_id
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=incarnation)
        checkpoint_id, proof = await _retired_checkpoint(conn, agent_id, str(lease.id))
        async with conn.cursor(row_factory=tuple_row) as cursor:
            _ = await cursor.execute(
                "SELECT id, claimed_at, payload->>'native_claim_lease' AS lease "
                "FROM inbound_messages WHERE agent_id=%s AND kind='chat' AND status='claimed' "
                "AND payload->>'native_claim_lease' <> %s "
                "AND payload->'native_execution_unknown' IS DISTINCT FROM 'true'::jsonb "
                "ORDER BY id FOR UPDATE",
                (agent_id, str(lease.id)),
            )
            recovered = [
                await _recover_attempt(cursor, agent_id, row, proof)
                for row in await cursor.fetchall()
            ]
        if checkpoint_id is not None and RowDisposition.CONSUME in recovered:
            _ = await conn.execute(
                "UPDATE checkpoints SET metadata=metadata || "
                "jsonb_build_object('native_recovered_by', %s::text) "
                "WHERE thread_id=%s AND checkpoint_ns='' AND checkpoint_id=%s",
                (str(lease.id), str(agent_id), checkpoint_id),
            )


async def _recover_attempt(
    cursor: AsyncCursor[tuple[object, ...]],
    agent_id: int,
    row: tuple[object, ...],
    proof: CheckpointSeal | None,
) -> RowDisposition:
    match row:
        case int() as row_id, datetime() as claimed_at, str() as retired_lease:
            attempt = ClaimAttempt(row_id=row_id, claimed_at=claimed_at)
        case _:
            raise ValueError("invalid retired Native reservation")
    disposition = RowDisposition.UNKNOWN
    if proof is not None and str(proof.lease_id) == retired_lease:
        disposition = next(
            (entry.disposition for entry in proof.verdicts if entry.attempt == attempt),
            disposition,
        )
    await _apply_attempt(
        cursor, agent_id, retired_lease, RowVerdict(attempt=attempt, disposition=disposition)
    )
    return disposition


async def _retired_checkpoint(
    conn: AsyncConnectionLike, agent_id: int, lease_id: str
) -> tuple[str | None, CheckpointSeal | None]:
    cursor = await conn.execute(
        "SELECT checkpoint_id, metadata->%s FROM checkpoints WHERE thread_id=%s AND checkpoint_ns='' "
        "AND metadata->%s->>'agent_id'=%s AND metadata->%s->>'lease_id'<>%s "
        "ORDER BY checkpoint_id DESC LIMIT 1 FOR UPDATE",
        (
            NATIVE_CHECKPOINT_METADATA,
            str(agent_id),
            NATIVE_CHECKPOINT_METADATA,
            str(agent_id),
            NATIVE_CHECKPOINT_METADATA,
            lease_id,
        ),
    )
    row = await cursor.fetchone()
    match row:
        case None:
            return None, None
        case str() as checkpoint_id, evidence:
            return checkpoint_id, CheckpointSeal.model_validate(evidence)
        case _:
            raise ValueError("invalid retired Native checkpoint evidence")
