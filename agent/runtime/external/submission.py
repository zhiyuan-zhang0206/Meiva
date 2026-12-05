# meiva:link agent/graph/docs/harness-foreground.md

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import LiteralString

from psycopg import AsyncConnection

from agent.ownership.inbound import lock_inbound_owner
from agent.preparation.external import confirm_external
from base.agents.context import MeivaContext
from base.agents.messages.harness_input_key import (
    EXTERNAL_ACCEPTED_INPUTS,
    INPUT_KEY_FIELD,
    INPUT_WATERMARK_FIELD,
    external_preparation_key,
)
from base.agents.messages.inbound import (
    EXTERNAL_ATTEMPT_EPOCH,
    EXTERNAL_DEFERRED,
    EXTERNAL_INBOUND_KINDS,
    EXTERNAL_LATE_RECORD_CHECK,
    EXTERNAL_RESERVATION_FIELD,
    EXTERNAL_TIMELINE_PENDING,
    InboundKind,
)
from base.agents.runtime_events.record_publication import record_submitted_input_keys
from base.api_contracts.agent_contract import SubmissionBatch
from base.db.protocols import AsyncConnectionLike
from base.db.rows import aquery_all
from base.db.transaction import async_write_transaction
from base.deploy.schema.forward_markers import RUNTIME_STREAM_ADMISSION, RUNTIME_TIMELINE_INDEX
from base.lm.harness import HarnessInput, TurnStarted
from base.lm.harness.engine import RuntimeSession, TurnEngine
from base.log import logger
from base.native_process.runtime_incarnation import ClaimAttempt

from .harness_foreground import Handed, WakePlan

# meiva:link agent/graph/docs/harness-foreground.md
CLAIM_MATCH: LiteralString = (
    f"(m.claimed_at=r.claimed_at OR (r.claimed_at IS NULL AND "
    f"NOT COALESCE(m.payload ? '{EXTERNAL_ACCEPTED_INPUTS}', false)))"
)


@dataclass(frozen=True, slots=True)
class _AcceptedRow:
    id: int
    key: str
    changed: bool
    kind: str


async def commit_handed(
    ctx: MeivaContext,
    agent_id: int,
    handed: Sequence[Handed],
    *,
    direct: bool = False,
    input_ack: tuple[str, TurnStarted] | None = None,
) -> frozenset[int]:
    if not any(entry.row_ids for entry in handed) or (pool := ctx.ops_pool) is None:
        return frozenset()
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        accepted, head = await commit_handed_locked(
            conn, ctx, agent_id, handed, direct=direct, input_ack=input_ack
        )
    if head is not None and ctx.publish_external_input_ack is not None:
        await ctx.publish_external_input_ack(head)
    return accepted


# meiva:link agent/graph/docs/harness-foreground.md
async def commit_handed_locked(
    conn: AsyncConnection,
    ctx: MeivaContext,
    agent_id: int,
    handed: Sequence[Handed],
    *,
    direct: bool,
    input_ack: tuple[str, TurnStarted] | None = None,
) -> tuple[frozenset[int], int | None]:
    ids, claims = claim_columns(handed)
    if not ids:
        return frozenset(), None
    requested = [(index, entry.key) for index, entry in enumerate(handed) for _ in entry.row_ids]
    if len(ids) != len(requested):
        raise ValueError("external acceptance contains duplicate inbox rows")
    cohort, keys = zip(*requested, strict=True)
    owner = ctx.original_incarnation
    epoch = owner.write_lease.epoch if owner and owner.write_lease else None
    seal_ack = ctx.seal_external_input_ack if direct else None
    rows = await aquery_all(
        conn,
        _AcceptedRow,
        f"""
        WITH requested AS (
            SELECT receipt.cohort, receipt.id, receipt.key, receipt.claimed_at
            FROM unnest(%(cohort)s::int[], %(ids)s::bigint[], %(keys)s::text[], %(claims)s::timestamptz[])
                AS receipt(cohort, id, key, claimed_at)
        ), matched AS (
            SELECT r.cohort, r.id, r.key, m.status, m.kind
            FROM requested r
            JOIN inbound_messages m ON m.id=r.id
            WHERE m.agent_id=%(agent)s AND m.kind=ANY(%(kinds)s)
                AND {CLAIM_MATCH}
                AND (NOT %(direct)s OR m.payload->>%(key_field)s::text=r.key)
                AND (
                    NOT %(direct)s OR NULLIF(m.payload->%(epoch)s::text, 'null'::jsonb) IS NULL
                    OR m.payload->%(epoch)s::text=to_jsonb(%(writer_epoch)s::int)
                )
                AND (m.status='claimed' OR
                     (m.status='done' AND m.payload->%(accepted)s::text ? r.key))
        ), whole AS (
            SELECT m.id, m.key, m.status, m.kind
            FROM matched m
            WHERE NOT EXISTS (
                SELECT 1 FROM requested r
                WHERE r.cohort=m.cohort AND NOT EXISTS (
                    SELECT 1 FROM matched hit WHERE hit.id=r.id
                )
            )
        ), updated AS (
            UPDATE inbound_messages m
            SET status='done',
                payload=(
                    COALESCE(m.payload, '{{}}'::jsonb)
                    - %(late_check)s::text - %(deferred)s::text
                    - CASE WHEN %(indexed_ack)s AND m.kind=%(chat)s THEN ARRAY[%(pending)s::text]
                      ELSE ARRAY[]::text[] END
                ) || CASE WHEN %(direct)s THEN jsonb_build_object(
                        %(accepted)s::text,
                        COALESCE(m.payload->%(accepted)s::text, '{{}}'::jsonb) ||
                        jsonb_build_object(w.key, COALESCE(
                            NULLIF(m.payload->%(epoch)s::text, 'null'::jsonb),
                            to_jsonb(%(writer_epoch)s::int)
                        ))
                    ) ELSE '{{}}'::jsonb END
            FROM whole w
            WHERE m.id=w.id AND w.status='claimed'
            RETURNING m.id, w.key, m.kind
        )
        SELECT id, key, true AS changed, kind FROM updated
        UNION ALL
        SELECT id, key, false AS changed, kind FROM whole WHERE status='done'
        """,  # noqa: S608
        {
            "cohort": list(cohort),
            "ids": ids,
            "keys": list(keys),
            "claims": claims,
            "agent": agent_id,
            "kinds": list(EXTERNAL_INBOUND_KINDS),
            "direct": direct,
            "key_field": INPUT_KEY_FIELD,
            "accepted": EXTERNAL_ACCEPTED_INPUTS,
            "late_check": EXTERNAL_LATE_RECORD_CHECK,
            "deferred": EXTERNAL_DEFERRED,
            "epoch": EXTERNAL_ATTEMPT_EPOCH,
            "writer_epoch": epoch,
            "indexed_ack": seal_ack is not None,
            "chat": InboundKind.CHAT.value,
            "pending": EXTERNAL_TIMELINE_PENDING,
        },
    )
    if len(rows) != len(ids):
        logger.info(
            "external input acceptance no longer owns its full claim",
            event="external_acceptance_claim_changed",
            agent_id=agent_id,
            unmatched=len(ids) - len(rows),
        )
    head = await _finish_acceptance(conn, ctx, agent_id, ids, rows, input_ack) if direct else None
    return frozenset(row.id for row in rows), head


async def _finish_acceptance(
    conn: AsyncConnection,
    ctx: MeivaContext,
    agent_id: int,
    ids: Sequence[int],
    rows: Sequence[_AcceptedRow],
    input_ack: tuple[str, TurnStarted] | None,
) -> int | None:
    for key in dict.fromkeys(row.key for row in rows if row.changed):
        await confirm_external(
            ctx, agent_id, attempt_id=external_preparation_key(key), connection=conn
        )
    seal_ack = ctx.seal_external_input_ack
    changed_chats = {row.id for row in rows if row.changed and row.kind == InboundKind.CHAT}
    if seal_ack is None or not changed_chats:
        return None
    session, turn = input_ack if input_ack is not None else (None, None)
    return await seal_ack(
        conn, session, turn, [row_id for row_id in ids if row_id in changed_chats]
    )


def claim_columns(handed: Sequence[Handed]) -> tuple[list[int], list[datetime | None]]:
    ids = list(dict.fromkeys(row_id for entry in handed for row_id in entry.row_ids))
    timestamps = {
        attempt.row_id: attempt.claimed_at for entry in handed for attempt in entry.attempts
    }
    return ids, [timestamps.get(row_id) for row_id in ids]


async def restart_owed(ctx: MeivaContext, agent_id: int) -> bool:
    pool = ctx.ops_pool
    if pool is None:
        return False
    async with pool.connection() as conn:
        return await _restart_queued(conn, agent_id)


async def _restart_queued(conn: AsyncConnectionLike, agent_id: int) -> bool:
    row = await (
        await conn.execute(
            "SELECT EXISTS (SELECT 1 FROM inbound_messages WHERE agent_id=%s "
            "AND kind='restart' AND status IN ('pending','claimed'))",
            (agent_id,),
        )
    ).fetchone()
    return row is not None and row[0] is True


async def _runtime_timeline_active(conn: AsyncConnectionLike, agent_id: int) -> bool:
    ready = await (
        await conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name=%s",
            (RUNTIME_TIMELINE_INDEX,),
        )
    ).fetchone()
    if ready is None:
        return False
    row = await (
        await conn.execute(
            "SELECT active FROM agent_runtime_streams WHERE agent_id=%s",
            (agent_id,),
        )
    ).fetchone()
    return row is not None and row[0] is True


async def remember_record_inputs(ctx: MeivaContext, agent_id: int, keys: Sequence[str]) -> None:
    pool = ctx.ops_pool
    incarnation = ctx.original_incarnation
    if pool is None or incarnation is None or incarnation.write_lease is None or not keys:
        return
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=incarnation)
        await _remember_record_inputs_locked(conn, ctx, agent_id, keys)


async def _remember_record_inputs_locked(
    conn: AsyncConnectionLike, ctx: MeivaContext, agent_id: int, keys: Sequence[str]
) -> None:
    incarnation = ctx.original_incarnation
    lease = incarnation.write_lease if incarnation is not None else None
    if lease is None or lease.harness == "meiva" or lease.epoch is None:
        return
    marker = await conn.execute(
        "SELECT 1 FROM schema_migrations WHERE name=%s", (RUNTIME_STREAM_ADMISSION,)
    )
    if await marker.fetchone() is not None:
        await record_submitted_input_keys(conn, agent_id, lease, keys)


# meiva:link agent/graph/docs/harness-foreground.md
async def mark_input_group(
    ctx: MeivaContext,
    agent_id: int,
    row_ids: Sequence[int],
    key: str,
    *,
    direct: bool = False,
    attempts: Sequence[ClaimAttempt] = (),
) -> int | None:
    pool = ctx.ops_pool
    if pool is None or not row_ids:
        return 0
    claimed_at = {attempt.row_id: attempt.claimed_at for attempt in attempts}
    if attempts and claimed_at.keys() != set(row_ids):
        raise ValueError("submission must name the claim attempt of each inbox row")
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        watermark = 0
        if direct:
            if await _restart_queued(conn, agent_id):
                return None
            # meiva:link agent/graph/docs/harness-foreground.md
            row = await (await conn.execute("SELECT pg_current_xact_id()::text::bigint")).fetchone()
            if row is None or not isinstance(row[0], int):
                raise RuntimeError("could not allocate an external input watermark")
            watermark = row[0]
        # meiva:link agent/graph/docs/harness-foreground.md
        updated = await conn.execute(
            "UPDATE inbound_messages m SET payload = COALESCE(m.payload, '{}'::jsonb) "
            "- %s || jsonb_build_object(%s::text, %s::text) "
            "|| CASE WHEN %s THEN jsonb_build_object(%s::text, %s::bigint, %s::text, "
            "(SELECT seq FROM agent_harness_epochs WHERE agent_id=%s AND ended_at IS NULL), "
            "%s::text, COALESCE(payload->%s::text, '{}'::jsonb)) "
            "ELSE '{}'::jsonb END "
            "|| CASE WHEN %s AND kind=%s THEN jsonb_build_object(%s::text, true) "
            "ELSE '{}'::jsonb END "
            "FROM unnest(%s::bigint[], %s::timestamptz[]) AS r(id, claimed_at) "
            "WHERE m.agent_id=%s AND m.id=r.id AND m.status='claimed' "
            "AND (m.claimed_at=r.claimed_at OR r.claimed_at IS NULL)",
            (
                EXTERNAL_RESERVATION_FIELD,
                INPUT_KEY_FIELD,
                key,
                direct,
                INPUT_WATERMARK_FIELD,
                watermark,
                EXTERNAL_ATTEMPT_EPOCH,
                agent_id,
                EXTERNAL_ACCEPTED_INPUTS,
                EXTERNAL_ACCEPTED_INPUTS,
                direct and await _runtime_timeline_active(conn, agent_id),
                InboundKind.CHAT.value,
                EXTERNAL_TIMELINE_PENDING,
                list(row_ids),
                [claimed_at.get(row_id) for row_id in row_ids],
                agent_id,
            ),
        )
        if updated.rowcount != len(row_ids):
            raise RuntimeError(f"input group claim changed for agent {agent_id}")
        if direct:
            await _remember_record_inputs_locked(conn, ctx, agent_id, [key])
    return watermark


async def accepted_watermark(ctx: MeivaContext, agent_id: int) -> int:
    pool = ctx.ops_pool
    if pool is None:
        return 0
    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT COALESCE(MAX((payload->>%s)::bigint),0) "
                "FROM inbound_messages WHERE agent_id=%s AND payload ? %s",
                (INPUT_WATERMARK_FIELD, agent_id, INPUT_WATERMARK_FIELD),
            )
        ).fetchone()
    if row is None or not isinstance(row[0], int):
        raise RuntimeError("could not read the external input watermark")
    return row[0]


async def authorize_wake_input(
    ctx: MeivaContext, agent_id: int, plan: WakePlan, *, direct: bool
) -> int | None:
    entry = plan.handed[0] if direct else plan.group
    if entry is None:
        return 0
    return await mark_input_group(
        ctx, agent_id, entry.row_ids, entry.key, direct=direct, attempts=entry.attempts
    )


async def submit_harness_inputs(
    ctx: MeivaContext,
    agent_id: int,
    bridge: TurnEngine,
    inputs: Sequence[HarnessInput],
    *,
    watermark: int | None,
    compaction_note: str,
    recorded: bool,
) -> None:
    if not recorded:
        await remember_record_inputs(ctx, agent_id, [item.key for item in inputs])
    if watermark is not None and isinstance(bridge, RuntimeSession):
        await bridge.submit(
            SubmissionBatch(tuple(inputs), watermark), compaction_note=compaction_note
        )
    else:
        await bridge.deliver(inputs, compaction_note=compaction_note)
