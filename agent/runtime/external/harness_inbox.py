# meiva:note
# The inbox side of external-harness delivery: reserve the head batch, settle it, give it back. One
# state expresses "handed to the harness, not settled": `status='claimed'`, for every deliverable kind.
# A row leaves it only through the harness's own facts: in the context (done), or refused or lost (back
# to `pending` at its original queue position).
# meiva:link agent/graph/docs/harness-turn.md

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import LiteralString, Protocol

from psycopg import sql

from agent.db import CLAIM_ACQUIRE_TIMEOUT_CAP_S, ClaimedInbound
from agent.llm.errors import FatalLLMStreamError
from agent.llm.user_delivery import delivery_end_reminder
from agent.messages.reply_visibility import empty_reply_note, reply_visibility_note
from agent.ownership.inbound import lock_inbound_owner
from agent.preparation.external import confirm_external
from agent.runtime.external.harness_foreground import Handed, Reconciled, plan_reconciliation
from agent.runtime.external.harness_render import render_message
from base.agents.context import MeivaContext
from base.agents.incarnation.lifecycle_commands import after_external_terminate
from base.agents.messages.harness_input_key import (
    HANDBACK_COUNT_FIELD,
    HANDED_KEYS_FIELD,
    INPUT_KEY_FIELD,
)
from base.agents.messages.inbound import (
    DELIVERABLE_INBOUND_KINDS,
    EXTERNAL_ATTEMPT_EPOCH,
    EXTERNAL_CONTINUATION_WORK,
    EXTERNAL_DEFERRED,
    EXTERNAL_INBOUND_KINDS,
    EXTERNAL_LATE_RECORD_CHECK,
    EXTERNAL_TIMELINE_PENDING,
    PASSIVE_INBOUND_KEY,
    InboundKind,
    external_continuation_ready,
    not_passive_inbound,
)
from base.agents.messages.kwargs import NoteTag
from base.agents.recovery.breaker import record_harness_halt
from base.agents.runtime_events.record_publication import record_submitted_input_keys
from base.db.protocols import AsyncConnectionLike
from base.db.rows import IdRow, aquery_all
from base.db.transaction import async_write_transaction
from base.deploy.schema.forward_markers import RUNTIME_STREAM_ADMISSION, RUNTIME_TIMELINE_INDEX
from base.lm.harness import ReconciliationUnavailableError
from base.lm.harness.engine import TurnEngine
from base.log import logger

RESERVATION_FIELD = "external_reserved_before_send"
INPUT_WATERMARK_FIELD = "external_input_watermark"


def delivery_kinds(*, direct: bool) -> list[str]:
    return list(EXTERNAL_INBOUND_KINDS if direct else DELIVERABLE_INBOUND_KINDS)


_COLUMNS: LiteralString = (
    "id,agent_id,content,kind,source,payload,created_at,claimed_at,trace_context"
)

# meiva:note
# The contiguous FIFO batch of pending deliverable rows at the head of the inbox. Any other pending kind
# is a barrier for the rows behind it, by the same (created_at, id) order the claim uses to take control
# rows, so each side waits only for what is in front of it: an interrupt queued behind a message lets the message
# go and is claimed once it is out of the way. Nothing is handed over while a restart or terminate is pending
# or claimed: the claim takes it first and alone. A batch of passive notes alone is not handed over: a
# delivery would start a turn of the harness's own for notes that asked for none, so they wait and go
# along with the next input that is not passive.
# meiva:link agent/graph/docs/harness-turn.md
_HEAD_ROWS: LiteralString = (
    "SELECT m.id, m.payload FROM inbound_messages m "  # noqa: S608
    "WHERE m.agent_id=%(agent)s AND m.status='pending' AND m.kind = ANY(%(kinds)s) "
    f"  AND {after_external_terminate('m')} "
    "  AND NOT EXISTS ("
    "    SELECT 1 FROM inbound_messages b WHERE b.agent_id=%(agent)s AND b.status='pending' "
    f"      AND {after_external_terminate('b')} "
    "      AND NOT (b.kind = ANY(%(kinds)s)) AND (b.created_at, b.id) <= (m.created_at, m.id)"
    "  ) "
    "  AND NOT EXISTS ("
    "    SELECT 1 FROM inbound_messages control WHERE control.agent_id=%(agent)s "
    "    AND control.status IN ('pending','claimed') "
    "    AND control.kind IN ('restart','terminate') "
    f"    AND (control.status='claimed' OR {after_external_terminate('control')})"
    "  )"
)

# meiva:note
# The head batch, or nothing when every row in it is passive. Composed from literal fragments only.
# A single CTE avoids scanning `_HEAD_ROWS` (and its control-row barrier check) twice per query.
_HEAD_IDS: LiteralString = (
    f"WITH head AS ({_HEAD_ROWS}) "  # noqa: S608
    f"SELECT h.id FROM head h "
    f"WHERE EXISTS (SELECT 1 FROM head x WHERE {not_passive_inbound('x')})"
)


# meiva:note
# Settle the interrupt requests still pending when an invocation starts. The claim takes an interrupt that
# stands in front of the inbox before the invocation begins, so one left behind a note or a message was
# aimed at a turn that has since ended by itself. Left pending it would fire at the first turn of this
# invocation, the one that is answering the message, and cut it short.
async def settle_stale_interrupts(ctx: MeivaContext, agent_id: int) -> None:
    pool = ctx.ops_pool
    if pool is None:
        return
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        _ = await conn.execute(
            "UPDATE inbound_messages SET status='done' "
            "WHERE agent_id=%s AND kind=%s AND status='pending'",
            (agent_id, InboundKind.INTERRUPT.value),
        )


async def restart_owed(ctx: MeivaContext, agent_id: int) -> bool:
    pool = ctx.ops_pool
    if pool is None:
        return False
    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT EXISTS (SELECT 1 FROM inbound_messages m WHERE agent_id=%s "  # noqa: S608
                "AND kind='restart' AND status IN ('pending','claimed') "
                f"AND (status='claimed' OR {after_external_terminate('m')}))",
                (agent_id,),
            )
        ).fetchone()
    return row is not None and row[0] is True


async def peek_head_batch(
    ctx: MeivaContext, agent_id: int, *, direct: bool = False
) -> list[ClaimedInbound]:
    pool = ctx.ops_pool
    if pool is None:
        return []
    async with pool.connection() as conn:
        cursor = await conn.execute(
            sql.SQL(
                "SELECT {columns} FROM inbound_messages WHERE id IN ({head}) "
                "ORDER BY created_at ASC, id ASC"
            ).format(columns=sql.SQL(_COLUMNS), head=sql.SQL(_HEAD_IDS)),
            {"agent": agent_id, "kinds": delivery_kinds(direct=direct)},
        )
        return [ClaimedInbound.from_row(row) for row in await cursor.fetchall()]


# meiva:note
# The deliverable rows an earlier invocation or process handed to the harness and left claimed: this run
# did not hand them, so nothing settles them unless they are reconciled against the harness's own
# record (`ForegroundRun` does, before it delivers anything).
# meiva:link agent/graph/docs/harness-foreground.md
async def claimed_deliverable(
    ctx: MeivaContext, agent_id: int, *, include_deferred: bool, direct: bool = False
) -> list[ClaimedInbound]:
    pool = ctx.ops_pool
    if pool is None:
        return []
    async with pool.connection() as conn:
        cursor = await conn.execute(
            sql.SQL(
                "SELECT {columns} FROM inbound_messages "
                "WHERE agent_id=%(agent)s AND status='claimed' AND kind = ANY(%(kinds)s) "
                "AND payload->>'native_claim_lease' IS NULL "
                "AND (%(include_deferred)s OR NOT COALESCE(payload ? %(deferred)s, false) "
                "OR (%(direct)s AND payload ? %(late_check)s)) "
                "ORDER BY created_at ASC, id ASC"
            ).format(columns=sql.SQL(_COLUMNS)),
            {
                "agent": agent_id,
                "kinds": delivery_kinds(direct=direct),
                "include_deferred": include_deferred,
                "direct": direct,
                "deferred": EXTERNAL_DEFERRED,
                "late_check": EXTERNAL_LATE_RECORD_CHECK,
            },
        )
        return [ClaimedInbound.from_row(row) for row in await cursor.fetchall()]


async def due_continuation_row(ctx: MeivaContext, agent_id: int) -> tuple[object, ...] | None:
    if (pool := ctx.ops_pool) is None:
        return None
    async with pool.connection() as conn:
        cursor = await conn.execute(
            sql.SQL(
                "SELECT m.payload->%s, (m.payload->%s->>'deadline')::timestamptz "
                "<= statement_timestamp() FROM inbound_messages m "
                "WHERE m.agent_id=%s AND {ready} ORDER BY m.id LIMIT 1"
            ).format(ready=sql.SQL(external_continuation_ready("m"))),
            (EXTERNAL_CONTINUATION_WORK, EXTERNAL_CONTINUATION_WORK, agent_id),
        )
        return await cursor.fetchone()


async def reserve_head_batch(
    ctx: MeivaContext, agent_id: int, *, direct: bool = False
) -> list[ClaimedInbound]:
    pool = ctx.ops_pool
    if pool is None:
        return []
    timeout = min(CLAIM_ACQUIRE_TIMEOUT_CAP_S, pool.timeout)
    async with async_write_transaction(pool, timeout=timeout) as conn:
        _ = await conn.execute("SELECT set_config('lock_timeout', %s, true)", (f"{timeout:g}s",))
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        cursor = await conn.execute(
            sql.SQL(
                "UPDATE inbound_messages SET status='claimed', claimed_at=clock_timestamp(), "
                "payload = CASE WHEN %(direct)s THEN "
                "COALESCE(payload, '{{}}'::jsonb) || jsonb_build_object(%(reserved)s::text, true) "
                "ELSE payload END "
                "WHERE id IN ({head}) RETURNING {columns}"
            ).format(columns=sql.SQL(_COLUMNS), head=sql.SQL(_HEAD_IDS)),
            {
                "agent": agent_id,
                "kinds": delivery_kinds(direct=direct),
                "direct": direct,
                "reserved": RESERVATION_FIELD,
            },
        )
        rows = await cursor.fetchall()
        if rows:
            _ = await conn.execute(
                "UPDATE agents_meta SET wake_suppressed_until=NULL, wake_suppress_reason=NULL "
                "WHERE id=%s AND wake_suppressed_until IS NOT NULL",
                (agent_id,),
            )
    claimed = [ClaimedInbound.from_row(row) for row in rows]
    claimed.sort(key=lambda item: (item.created_at, item.id))
    return claimed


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


# meiva:note
# ACK 2: the rows become done once the harness reports the input in its context.
async def commit_handed(
    ctx: MeivaContext, agent_id: int, handed: Sequence[Handed], *, direct: bool = False
) -> None:
    pool = ctx.ops_pool
    ids = [i for h in handed for i in h.row_ids]
    if pool is None or not ids:
        return
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        mark_timeline_pending = direct and await _runtime_timeline_active(conn, agent_id)
        rows = await aquery_all(
            conn,
            IdRow,
            "UPDATE inbound_messages SET status='done', "
            "payload = CASE WHEN %s AND kind=%s THEN "
            "(COALESCE(payload, '{}'::jsonb) - %s - %s) || jsonb_build_object(%s::text, true) "
            "ELSE payload - %s - %s - %s END "
            "WHERE agent_id=%s AND id=ANY(%s) AND kind=ANY(%s) AND status='claimed' "
            "RETURNING id",
            (
                mark_timeline_pending,
                InboundKind.CHAT.value,
                EXTERNAL_LATE_RECORD_CHECK,
                EXTERNAL_DEFERRED,
                EXTERNAL_TIMELINE_PENDING,
                EXTERNAL_LATE_RECORD_CHECK,
                EXTERNAL_DEFERRED,
                EXTERNAL_TIMELINE_PENDING,
                agent_id,
                ids,
                list(EXTERNAL_INBOUND_KINDS),
            ),
        )
        if len(rows) != len(ids):
            raise RuntimeError(f"harness delivery claim changed for agent {agent_id}: {ids}")
        if direct:
            for entry in handed:
                await confirm_external(ctx, agent_id, attempt_id=entry.key, connection=conn)


# meiva:note
# The harness's own record puts the input in the model's context, so it settles like an
# acknowledgement. The row may already have been settled by the run that was failing (a write that
# finished as the failure struck), so only a row still claimed is updated.
async def commit_reconciled(
    ctx: MeivaContext,
    agent_id: int,
    handed: Sequence[Handed],
    *,
    direct: bool = False,
    connection: AsyncConnectionLike | None = None,
) -> None:
    pool = ctx.ops_pool
    if not any(entry.row_ids for entry in handed):
        return
    if connection is not None:
        await _commit_reconciled(connection, ctx, agent_id, handed, direct=direct)
    elif pool is not None:
        async with async_write_transaction(pool) as conn:
            await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
            await _commit_reconciled(conn, ctx, agent_id, handed, direct=direct)


async def _commit_reconciled(
    conn: AsyncConnectionLike,
    ctx: MeivaContext,
    agent_id: int,
    handed: Sequence[Handed],
    *,
    direct: bool,
) -> None:
    mark_timeline_pending = direct and await _runtime_timeline_active(conn, agent_id)
    for entry in handed:
        rows = await conn.execute(
            "UPDATE inbound_messages SET status='done', "
            "payload = CASE WHEN %s AND kind=%s THEN "
            "(COALESCE(payload, '{}'::jsonb) - %s - %s) || jsonb_build_object(%s::text, true) "
            "ELSE payload - %s - %s - %s END "
            "WHERE agent_id=%s AND id=ANY(%s) AND kind=ANY(%s) AND status='claimed' "
            "AND (NOT %s OR payload->>%s=%s) RETURNING id",
            (
                mark_timeline_pending,
                InboundKind.CHAT.value,
                EXTERNAL_LATE_RECORD_CHECK,
                EXTERNAL_DEFERRED,
                EXTERNAL_TIMELINE_PENDING,
                EXTERNAL_LATE_RECORD_CHECK,
                EXTERNAL_DEFERRED,
                EXTERNAL_TIMELINE_PENDING,
                agent_id,
                list(entry.row_ids),
                list(EXTERNAL_INBOUND_KINDS),
                direct,
                INPUT_KEY_FIELD,
                entry.key,
            ),
        )
        if direct and await rows.fetchone() is not None:
            await confirm_external(ctx, agent_id, attempt_id=entry.key, connection=conn)


# meiva:note
# A returned input loses its claim time and keeps its queue position. Hosted callers return
# a reservation or an input with explicit evidence that the transport did not take it.
async def requeue_handed(ctx: MeivaContext, agent_id: int, handed: Sequence[Handed]) -> None:
    pool = ctx.ops_pool
    ids = [i for h in handed for i in h.row_ids]
    if pool is None or not ids:
        return
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        _ = await conn.execute(
            "UPDATE inbound_messages SET status='pending', claimed_at=NULL, "
            "payload = payload - %s - %s - %s - %s - %s "
            "WHERE agent_id=%s AND id=ANY(%s) AND kind=ANY(%s) AND status='claimed'",
            (
                INPUT_KEY_FIELD,
                RESERVATION_FIELD,
                EXTERNAL_DEFERRED,
                EXTERNAL_LATE_RECORD_CHECK,
                EXTERNAL_TIMELINE_PENDING,
                agent_id,
                ids,
                list(EXTERNAL_INBOUND_KINDS),
            ),
        )


# meiva:note
# Return the attempts selected by the halt reducer and optionally record the breaker
# in the same transaction. A handback keeps the previous input key and advances the
# retry number used to construct a new one. The result preserves handed order.
async def settle_halted_turn(
    ctx: MeivaContext,
    agent_id: int,
    handed: Sequence[Handed],
    *,
    reason: str,
    record_breaker: bool = True,
) -> tuple[int, ...]:
    pool = ctx.ops_pool
    if pool is None:
        return ()
    keys: dict[int, str] = {}
    for entry in handed:
        for row_id in entry.row_ids:
            _ = keys.setdefault(row_id, entry.key)
    ids = list(keys)
    requeued_ids: tuple[int, ...] = ()
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        if ids:
            rows = await aquery_all(
                conn,
                IdRow,
                "UPDATE inbound_messages m SET status='pending', claimed_at=NULL, "
                "payload = (COALESCE(m.payload, '{}'::jsonb) - %s - %s - %s - %s) || jsonb_build_object("
                "  %s::text, "
                "  CASE WHEN COALESCE(m.payload->>%s, '') ~ '^[0-9]+$' "
                "  THEN (m.payload->>%s)::int + 1 ELSE 1 END, "
                "  %s::text, "
                "  CASE WHEN jsonb_typeof(m.payload->%s) = 'array' "
                "  THEN m.payload->%s ELSE '[]'::jsonb END || to_jsonb(k.key)"
                ") "
                "FROM unnest(%s::bigint[], %s::text[]) AS k(id, key) "
                "WHERE m.id=k.id AND m.agent_id=%s AND m.kind=ANY(%s) "
                "AND m.status IN ('pending', 'claimed', 'done') "
                "RETURNING m.id",
                (
                    INPUT_KEY_FIELD,
                    EXTERNAL_DEFERRED,
                    EXTERNAL_LATE_RECORD_CHECK,
                    EXTERNAL_TIMELINE_PENDING,
                    HANDBACK_COUNT_FIELD,
                    HANDBACK_COUNT_FIELD,
                    HANDBACK_COUNT_FIELD,
                    HANDED_KEYS_FIELD,
                    HANDED_KEYS_FIELD,
                    HANDED_KEYS_FIELD,
                    ids,
                    [keys[i] for i in ids],
                    agent_id,
                    list(EXTERNAL_INBOUND_KINDS),
                ),
            )
            requeued_set = {row.id for row in rows}
            requeued_ids = tuple(row_id for row_id in ids if row_id in requeued_set)
        if record_breaker:
            await record_harness_halt(conn, agent_id, reason)
    return requeued_ids


async def remember_record_inputs(ctx: MeivaContext, agent_id: int, keys: Sequence[str]) -> None:
    pool = ctx.ops_pool
    incarnation = ctx.original_incarnation
    lease = incarnation.write_lease if incarnation is not None else None
    if pool is None or lease is None or lease.harness == "meiva" or lease.epoch is None or not keys:
        return
    async with async_write_transaction(pool) as conn:
        marker = await conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name=%s", (RUNTIME_STREAM_ADMISSION,)
        )
        if await marker.fetchone() is None:
            return
        await lock_inbound_owner(conn, agent_id, incarnation=incarnation)
        await record_submitted_input_keys(conn, agent_id, lease, keys)


async def mark_input_group(
    ctx: MeivaContext, agent_id: int, row_ids: Sequence[int], key: str, *, direct: bool = False
) -> int:
    pool = ctx.ops_pool
    if pool is None or not row_ids:
        return 0
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        watermark = 0
        if direct:
            # meiva:link agent/graph/docs/harness-foreground.md
            row = await (await conn.execute("SELECT pg_current_xact_id()::text::bigint")).fetchone()
            if row is None or not isinstance(row[0], int):
                raise RuntimeError("could not allocate an external input watermark")
            watermark = row[0]
        updated = await conn.execute(
            "UPDATE inbound_messages SET payload = COALESCE(payload, '{}'::jsonb) "
            "- %s || jsonb_build_object(%s::text, %s::text) "
            "|| CASE WHEN %s THEN jsonb_build_object(%s::text, %s::bigint, %s::text, "
            "(SELECT seq FROM agent_harness_epochs WHERE agent_id=%s AND ended_at IS NULL)) "
            "ELSE '{}'::jsonb END "
            "WHERE agent_id=%s AND id=ANY(%s) AND status='claimed'",
            (
                RESERVATION_FIELD,
                INPUT_KEY_FIELD,
                key,
                direct,
                INPUT_WATERMARK_FIELD,
                watermark,
                EXTERNAL_ATTEMPT_EPOCH,
                agent_id,
                agent_id,
                list(row_ids),
            ),
        )
        if updated.rowcount != len(row_ids):
            raise RuntimeError(f"input group claim changed for agent {agent_id}")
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


@dataclass(frozen=True, slots=True)
class _RetiredRow:
    id: int
    kind: str


@dataclass(frozen=True, slots=True)
class DeferredRow:
    id: int
    kind: str
    was_deferred: bool


def newly_deferred_chat_ids(rows: Sequence[DeferredRow]) -> list[int]:
    return sorted(
        row.id for row in rows if row.kind == InboundKind.CHAT.value and not row.was_deferred
    )


async def _retire_unconfirmed_rows(
    ctx: MeivaContext, agent_id: int, handed: Sequence[Handed]
) -> list[_RetiredRow]:
    pool = ctx.ops_pool
    ids = [i for h in handed for i in h.row_ids]
    if pool is None or not ids:
        return []
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        return await aquery_all(
            conn,
            _RetiredRow,
            "UPDATE inbound_messages SET status='done', payload=payload-%s-%s-%s "
            "WHERE agent_id=%s AND id=ANY(%s) AND kind=ANY(%s) AND status='claimed' "
            "RETURNING id, kind",
            (
                EXTERNAL_LATE_RECORD_CHECK,
                EXTERNAL_DEFERRED,
                EXTERNAL_TIMELINE_PENDING,
                agent_id,
                ids,
                list(EXTERNAL_INBOUND_KINDS),
            ),
        )


# meiva:note
# Inputs in flight whose fate cannot be established: the harness's durable record could not be asked
# (or its session could not be retired first), so they are consumed and marked rather than sent a
# second time. When the record can be asked, `reconcile_handed` decides each input instead and
# this is only the fallback.
# meiva:link agent/graph/docs/harness-turn.md
async def retire_unconfirmed(
    ctx: MeivaContext, agent_id: int, handed: Sequence[Handed]
) -> list[int]:
    rows = await _retire_unconfirmed_rows(ctx, agent_id, handed)
    return sorted(row.id for row in rows)


# meiva:note
# Ask the harness's own durable record what became of inputs that were handed over and never
# acknowledged: the effect half of reconciliation (the decision is `plan_reconciliation`). An answer that
# cannot be had (no session record, a record that is gone or unreadable) is a failure, never a guess: the
# caller then falls back to the uncertainty marker, because only a record that exists and lacks the input
# may let it be delivered again.
# meiva:link agent/graph/docs/harness-foreground.md
async def reconcile_handed(
    bridge: TurnEngine,
    agent_id: int,
    handed: Sequence[Handed],
    *,
    where: str,
    direct: bool = False,
) -> Reconciled | None:
    keys = [h.key for h in handed]
    try:
        plan = plan_reconciliation(handed, await bridge.reconcile(keys), direct=direct)
    except (ReconciliationUnavailableError, ValueError, OSError) as exc:
        if not direct and not isinstance(exc, ReconciliationUnavailableError):
            raise
        logger.warning(
            "the harness has no durable record to reconcile its inputs against",
            event="harness_reconcile_failed",
            agent_id=agent_id,
            keys=keys,
            where=where,
            error=str(exc),
        )
        return None
    for outcome, entries in (
        ("in_context", plan.commit),
        ("not_found", plan.requeue),
        ("persisted_undelivered", plan.keep),
        ("unknown", plan.unknown),
    ):
        for entry in entries:
            logger.info(
                "reconciled an input handed to the harness",
                event="harness_input_reconciled",
                agent_id=agent_id,
                key=entry.key,
                outcome=outcome,
                where=where,
            )
    return plan


class CommitNotification(Protocol):
    def __call__(self, *, human_input: bool = False, cleared: Sequence[int] = ()) -> None: ...


# meiva:note
# Notify the foreground after retiring an uncertain input so record readers can
# see the committed settlement.
async def mark_unconfirmed(
    ctx: MeivaContext, agent_id: int, handed: Sequence[Handed], on_commit: CommitNotification
) -> list[int]:
    rows = await _retire_unconfirmed_rows(ctx, agent_id, handed)
    cleared = sorted(row.id for row in rows if row.kind == InboundKind.CHAT.value)
    on_commit(cleared=cleared)
    return sorted(row.id for row in rows)


# meiva:note
# Reconciled inputs enter the same settlement path as acknowledged ones. Notify
# after each write so any earlier successful commit is visible if a later one fails.
async def apply_reconciled(
    ctx: MeivaContext,
    agent_id: int,
    plan: Reconciled,
    on_commit: CommitNotification,
    *,
    direct: bool = False,
) -> list[int]:
    for entry in plan.commit:
        await commit_reconciled(ctx, agent_id, [entry], direct=direct)
        on_commit(human_input=entry.human)
    if plan.requeue:
        await requeue_handed(ctx, agent_id, plan.requeue)
    if plan.unknown:
        if direct:
            _ = await defer_reconciliation(ctx, agent_id, plan.unknown, on_commit)
        else:
            return await mark_unconfirmed(ctx, agent_id, plan.unknown, on_commit)
    return []


# meiva:note
# A row whose delivery fate is still uncertain stays claimed with `harness_reconcile_deferred` set,
# so neither the pending strip nor the wake scan treats it as queued pickup. Notify once for each
# chat row newly transitioning into deferred so live pending-strip readers clear immediately; a
# subsequent run that starts for another reason reconciles it again.
async def defer_reconciliation(
    ctx: MeivaContext,
    agent_id: int,
    handed: Sequence[Handed],
    on_commit: CommitNotification | None = None,
) -> list[int]:
    pool = ctx.ops_pool
    ids = [i for h in handed for i in h.row_ids]
    if pool is None or not ids:
        return []
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        rows = await aquery_all(
            conn,
            DeferredRow,
            "WITH prior AS ("
            "  SELECT id, kind, COALESCE(payload ? %s, false) AS was_deferred "
            "  FROM inbound_messages "
            "  WHERE agent_id=%s AND id=ANY(%s) AND status='claimed' "
            "  FOR UPDATE"
            ") "
            "UPDATE inbound_messages m "
            "SET payload = COALESCE(m.payload, '{}'::jsonb) "
            "- %s - %s || jsonb_build_object(%s::text, true) "
            "FROM prior "
            "WHERE m.id = prior.id "
            "RETURNING m.id, prior.kind, prior.was_deferred",
            (
                EXTERNAL_DEFERRED,
                agent_id,
                ids,
                EXTERNAL_LATE_RECORD_CHECK,
                EXTERNAL_TIMELINE_PENDING,
                EXTERNAL_DEFERRED,
            ),
        )
    cleared = newly_deferred_chat_ids(rows)
    if cleared and on_commit is not None:
        on_commit(cleared=cleared)
    return cleared


# meiva:note
# A restart or resurrect note is a pending row like any other, so a row returned to the queue by a
# reconciliation sorts ahead of it by its original position. The agent has to learn that it was
# restarted before it sees the messages that are delivered again, so within a batch the lifecycle
# notes go first (stable: everything else keeps its queue order).
def recovery_notes_first(rows: Sequence[ClaimedInbound]) -> list[ClaimedInbound]:
    def is_note(row: ClaimedInbound) -> bool:
        return row.kind == InboundKind.SYSTEM_NOTE.value and bool(
            row.payload
            and row.payload.get("note_tag")
            in (
                NoteTag.LIFECYCLE_RESTART.value,
                NoteTag.LIFECYCLE_RESURRECT.value,
                NoteTag.LIFECYCLE_INTERRUPT.value,
            )
        )

    return [*(r for r in rows if is_note(r)), *(r for r in rows if not is_note(r))]


def is_passive(row: ClaimedInbound) -> bool:
    return bool(row.payload and row.payload.get(PASSIVE_INBOUND_KEY) is True)


# meiva:note
# The correction input for a reply that broke the delivery contract, or None.
#
# The correction is a synthetic input like any other. Asking twice would loop, so a second
# visibility-prefix violation stays folded in Details, while a second empty reply fails the turn
# loudly instead of settling silently to idle.
async def harness_reply_correction(
    ctx: MeivaContext,
    agent_id: int,
    baseline: int | None,
    *,
    invalid: bool,
    empty: bool = False,
    key: str,
    correcting: bool,
) -> tuple[Handed, str] | None:
    note = await delivery_end_reminder(ctx, agent_id, baseline, correcting=correcting)
    if note is not None:
        return Handed(f"{key}:visibility-correction", None), render_message(note)
    mode = ctx.require_agent().prompt.user_delivery_mode
    if mode == "sdk":
        return None
    if empty:
        if correcting:
            raise FatalLLMStreamError(
                "Empty assistant reply: the turn ended twice without any response text"
            )
        note = empty_reply_note(
            ctx.require_clock().now(),
            inputs=ctx.timestamp_policy(),
            explicit_visibility=mode == "prefix",
        )
        return Handed(f"{key}:empty-reply-correction", None), render_message(note)
    if not invalid or correcting:
        return None
    note = reply_visibility_note(ctx.require_clock().now(), inputs=ctx.timestamp_policy())
    return Handed(f"{key}:visibility-correction", None), render_message(note)
