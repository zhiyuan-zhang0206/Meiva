# meiva:link agent/graph/docs/harness-foreground.md

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import LiteralString

from psycopg import AsyncConnection

from agent.ownership.inbound import lock_inbound_owner
from agent.preparation.external import (
    PreparationJournal,
    confirm_external_locked,
    confirmation_journal,
)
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
    EXTERNAL_TIMELINE_PICKUP,
    ClaimedInbound,
    InboundKind,
)
from base.agents.runtime_events.record_publication import record_submitted_input_keys
from base.api_contracts.agent_contract import SubmissionBatch
from base.db.protocols import AsyncConnectionLike
from base.db.rows import IdRow, aquery_all
from base.db.transaction import async_write_transaction
from base.deploy.schema.forward_markers import RUNTIME_STREAM_ADMISSION, RUNTIME_TIMELINE_INDEX
from base.lm.harness import HarnessInput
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


async def commit_handed(
    ctx: MeivaContext,
    agent_id: int,
    handed: Sequence[Handed],
    *,
    direct: bool = False,
) -> frozenset[int]:
    if not any(entry.row_ids for entry in handed) or (pool := ctx.ops_pool) is None:
        return frozenset()
    attempts = handed_preparation_attempts(handed) if direct else ()
    async with (
        confirmation_journal(ctx, agent_id, attempts) as journal,
        async_write_transaction(pool) as conn,
    ):
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        return await commit_handed_locked(
            conn, ctx, agent_id, handed, direct=direct, journal=journal
        )


def handed_preparation_attempts(handed: Sequence[Handed]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(external_preparation_key(entry.key) for entry in handed))


# meiva:link agent/graph/docs/harness-foreground.md
async def commit_handed_locked(
    conn: AsyncConnection,
    ctx: MeivaContext,
    agent_id: int,
    handed: Sequence[Handed],
    *,
    direct: bool,
    journal: PreparationJournal | None,
) -> frozenset[int]:
    ids, claims = claim_columns(handed)
    if not ids:
        return frozenset()
    requested = [(index, entry.key) for index, entry in enumerate(handed) for _ in entry.row_ids]
    if len(ids) != len(requested):
        raise ValueError("external acceptance contains duplicate inbox rows")
    cohort, keys = zip(*requested, strict=True)
    owner = ctx.original_incarnation
    epoch = owner.write_lease.epoch if owner and owner.write_lease else None
    rows = await aquery_all(
        conn,
        _AcceptedRow,
        f"""
        WITH requested AS (
            SELECT receipt.cohort, receipt.id, receipt.key, receipt.claimed_at
            FROM unnest(%(cohort)s::int[], %(ids)s::bigint[], %(keys)s::text[], %(claims)s::timestamptz[])
                AS receipt(cohort, id, key, claimed_at)
        ), matched AS (
            SELECT r.cohort, r.id, r.key, m.status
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
            SELECT m.id, m.key, m.status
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
                payload=(COALESCE(m.payload, '{{}}'::jsonb)
                    - %(late_check)s::text - %(deferred)s::text)
                || CASE WHEN %(direct)s THEN jsonb_build_object(
                        %(accepted)s::text,
                        COALESCE(m.payload->%(accepted)s::text, '{{}}'::jsonb) ||
                        jsonb_build_object(w.key, COALESCE(
                            NULLIF(m.payload->%(epoch)s::text, 'null'::jsonb),
                            to_jsonb(%(writer_epoch)s::int)
                        ))
                    ) ELSE '{{}}'::jsonb END
            FROM whole w
            WHERE m.id=w.id AND w.status='claimed'
            RETURNING m.id, w.key
        )
        SELECT id, key, true AS changed FROM updated
        UNION ALL
        SELECT id, key, false AS changed FROM whole WHERE status='done'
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
        },
    )
    if len(rows) != len(ids):
        logger.info(
            "external input acceptance no longer owns its full claim",
            event="external_acceptance_claim_changed",
            agent_id=agent_id,
            unmatched=len(ids) - len(rows),
        )
    if journal is not None:
        attempts = tuple(
            dict.fromkeys(external_preparation_key(row.key) for row in rows if row.changed)
        )
        if attempts:
            await confirm_external_locked(ctx, conn, journal, attempts)
    return frozenset(row.id for row in rows)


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


_RESTART_PENDING_SQL: LiteralString = (
    "SELECT 1 FROM inbound_messages WHERE agent_id=%s "
    "AND kind='restart' AND status IN ('pending','claimed')"
)


async def _restart_queued(conn: AsyncConnectionLike, agent_id: int) -> bool:
    cursor = await conn.execute("SELECT EXISTS (" + _RESTART_PENDING_SQL + ")", (agent_id,))
    return await cursor.fetchone() == (True,)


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
    seal_pickup = ctx.seal_external_input_pickup if direct else None
    head = None
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        watermark = await _submission_watermark(conn, agent_id) if direct else 0
        if watermark is None:
            return None
        picked_up = await _bind_claimed_input(
            conn,
            agent_id,
            row_ids,
            claimed_at,
            key,
            direct=direct,
            watermark=watermark,
            indexed_pickup=seal_pickup is not None,
        )
        if direct:
            await _remember_record_inputs_locked(conn, ctx, agent_id, [key])
        if seal_pickup is not None and picked_up:
            head = await seal_pickup(conn, picked_up, "live")
    await _publish_pickup(ctx, head)
    return watermark


async def _publish_pickup(ctx: MeivaContext, head: int | None) -> None:
    if head is not None and ctx.publish_external_input_pickup is not None:
        await ctx.publish_external_input_pickup(head)


async def _submission_watermark(conn: AsyncConnection, agent_id: int) -> int | None:
    cursor = await conn.execute(
        "SELECT CASE WHEN EXISTS ("
        + _RESTART_PENDING_SQL
        + ") THEN NULL ELSE pg_current_xact_id()::text::bigint END",
        (agent_id,),
    )
    row = await cursor.fetchone()
    if row == (None,):
        return None
    if row is None or not isinstance(row[0], int):
        raise RuntimeError("could not allocate an external input watermark")
    return row[0]


@dataclass(frozen=True, slots=True)
class _BoundInput:
    id: int
    first_pickup: bool


async def _bind_claimed_input(
    conn: AsyncConnection,
    agent_id: int,
    row_ids: Sequence[int],
    claimed_at: dict[int, datetime],
    key: str,
    *,
    direct: bool,
    watermark: int,
    indexed_pickup: bool,
) -> list[int]:
    keep_legacy_pending = (
        direct and not indexed_pickup and await _runtime_timeline_active(conn, agent_id)
    )
    bound = await aquery_all(
        conn,
        _BoundInput,
        """
        WITH requested AS (
            SELECT r.id, %(pickup)s AND m.kind=%(chat)s
                AND NOT COALESCE(m.payload->%(picked_flag)s::text='true'::jsonb, false)
                AS first_pickup
            FROM unnest(%(ids)s::bigint[], %(claims)s::timestamptz[]) AS r(id, claimed_at)
            JOIN inbound_messages m ON m.id=r.id
            WHERE m.agent_id=%(agent)s AND m.status='claimed'
                AND (m.claimed_at=r.claimed_at OR r.claimed_at IS NULL)
        )
        UPDATE inbound_messages m
        SET payload = (COALESCE(m.payload, '{}'::jsonb)
             - %(reservation)s::text
             - CASE WHEN %(pickup)s THEN ARRAY[%(pending_flag)s::text] ELSE ARRAY[]::text[] END)
            || jsonb_build_object(%(input_key)s::text, %(key)s::text)
            || CASE WHEN %(direct)s THEN jsonb_build_object(
                %(watermark_field)s::text, %(watermark)s::bigint,
                %(epoch_field)s::text,
                (SELECT seq FROM agent_harness_epochs WHERE agent_id=%(agent)s AND ended_at IS NULL),
                %(accepted)s::text, COALESCE(m.payload->%(accepted)s::text, '{}'::jsonb)
            ) ELSE '{}'::jsonb END
            || CASE WHEN %(legacy)s AND m.kind=%(chat)s
                THEN jsonb_build_object(%(pending_flag)s::text, true) ELSE '{}'::jsonb END
            || CASE WHEN r.first_pickup
                THEN jsonb_build_object(%(picked_flag)s::text, true) ELSE '{}'::jsonb END
        FROM requested r WHERE m.id=r.id
        RETURNING m.id, r.first_pickup
        """,
        {
            "pickup": indexed_pickup,
            "chat": InboundKind.CHAT.value,
            "picked_flag": EXTERNAL_TIMELINE_PICKUP,
            "pending_flag": EXTERNAL_TIMELINE_PENDING,
            "ids": list(row_ids),
            "claims": [claimed_at.get(row_id) for row_id in row_ids],
            "agent": agent_id,
            "reservation": EXTERNAL_RESERVATION_FIELD,
            "input_key": INPUT_KEY_FIELD,
            "key": key,
            "direct": direct,
            "watermark_field": INPUT_WATERMARK_FIELD,
            "watermark": watermark,
            "epoch_field": EXTERNAL_ATTEMPT_EPOCH,
            "accepted": EXTERNAL_ACCEPTED_INPUTS,
            "legacy": keep_legacy_pending,
        },
    )
    if len(bound) != len(row_ids):
        raise RuntimeError(f"input group claim changed for agent {agent_id}")
    picked = {row.id for row in bound if row.first_pickup}
    return [row_id for row_id in row_ids if row_id in picked]


# meiva:link agent/graph/docs/harness-foreground.md
async def repair_legacy_pickups(
    ctx: MeivaContext, agent_id: int, claims: Sequence[ClaimedInbound]
) -> None:
    seal = ctx.seal_external_input_pickup
    if seal is None or (pool := ctx.ops_pool) is None:
        return
    old = [row for row in claims if (row.payload or {}).get(EXTERNAL_TIMELINE_PENDING) is True]
    if not old:
        return
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        picked = await aquery_all(
            conn,
            IdRow,
            """
            UPDATE inbound_messages m SET payload=(m.payload-%s::text) || jsonb_build_object(%s::text,true)
            FROM unnest(%s::bigint[], %s::timestamptz[]) AS r(id, claimed_at)
            WHERE m.agent_id=%s AND m.id=r.id AND m.claimed_at=r.claimed_at
                AND m.status IN ('claimed', 'done') AND m.kind='chat'
                AND m.payload->%s::text='true'::jsonb AND m.payload ? %s
                AND m.payload ? %s AND NOT COALESCE(m.payload ? %s, false)
            RETURNING m.id
            """,
            (
                EXTERNAL_TIMELINE_PENDING,
                EXTERNAL_TIMELINE_PICKUP,
                [row.id for row in old],
                [row.claimed_at for row in old],
                agent_id,
                EXTERNAL_TIMELINE_PENDING,
                INPUT_KEY_FIELD,
                INPUT_WATERMARK_FIELD,
                EXTERNAL_TIMELINE_PICKUP,
            ),
        )
        picked_ids = {row.id for row in picked}
        head = (
            await seal(conn, [row.id for row in old if row.id in picked_ids], "recovery")
            if picked
            else None
        )
    await _publish_pickup(ctx, head)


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
