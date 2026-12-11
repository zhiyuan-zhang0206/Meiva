# meiva:note
# The inbox side of external-harness delivery: reserve the head batch, settle it, give it back. One
# state expresses outstanding delivery: `status='claimed'`, for every deliverable kind.
# A hosted reservation is refundable before submission. After submission, the provider's facts
# settle it: in context (done), or refused or lost (back to `pending` at its original queue position).
# meiva:link agent/graph/docs/harness-turn.md

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import LiteralString, Protocol

from psycopg import AsyncConnection, sql

from agent.db import CLAIM_ACQUIRE_TIMEOUT_CAP_S, ClaimedInbound
from agent.llm.errors import FatalLLMStreamError
from agent.llm.user_delivery import delivery_end_reminder
from agent.messages.reply_visibility import empty_reply_note, reply_visibility_note
from agent.ownership.inbound import RuntimeOwnershipLostError, lock_inbound_owner
from agent.runtime.external.harness_foreground import Handed, Reconciled, plan_reconciliation
from agent.runtime.external.harness_render import render_message
from base.agents.context import MeivaContext
from base.agents.incarnation.write_lease import (
    execute_runtime_owner_batch,
    runtime_writer_condition,
)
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
    EXTERNAL_RESERVATION_FIELD,
    EXTERNAL_TIMELINE_PENDING,
    PASSIVE_INBOUND_KEY,
    InboundKind,
    external_claim_epoch_matches,
    external_continuation_ready,
    not_passive_inbound,
)
from base.agents.messages.kwargs import NoteTag
from base.agents.recovery.breaker import record_harness_halt
from base.db.protocols import AsyncConnectionLike
from base.db.rows import IdRow, aquery_all
from base.db.transaction import async_write_transaction
from base.lm.harness import ReconciliationUnavailableError
from base.lm.harness.engine import TurnEngine
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation

from .submission import CLAIM_MATCH, claim_columns, commit_handed


def delivery_kinds(*, direct: bool) -> list[str]:
    return list(EXTERNAL_INBOUND_KINDS if direct else DELIVERABLE_INBOUND_KINDS)


_COLUMNS: LiteralString = (
    "id,agent_id,content,kind,source,payload,created_at,claimed_at,trace_context"
)

# meiva:note
# The contiguous FIFO batch of pending deliverable rows at the head of the inbox. Any other pending kind
# is a barrier for the rows behind it, by the same (created_at, id) order the claim uses to take control
# rows, so each side waits only for what is in front of it: an interrupt queued behind a message lets the message
# go and is claimed once it is out of the way. Nothing is handed over while a restart is pending
# or claimed: the claim takes it first and alone. A batch of passive notes alone is not handed over: a
# delivery would start a turn of the harness's own for notes that asked for none, so they wait and go
# along with the next input that is not passive.
# meiva:link agent/graph/docs/harness-turn.md
_HEAD_ROWS: LiteralString = (
    "SELECT m.id, m.payload FROM inbound_messages m "
    "WHERE m.agent_id=%(agent)s AND m.status='pending' AND m.kind = ANY(%(kinds)s) "
    "  AND NOT EXISTS ("
    "    SELECT 1 FROM inbound_messages b WHERE b.agent_id=%(agent)s AND b.status='pending' "
    "      AND NOT (b.kind = ANY(%(kinds)s)) AND (b.created_at, b.id) <= (m.created_at, m.id)"
    "  ) "
    "  AND NOT EXISTS ("
    "    SELECT 1 FROM inbound_messages control WHERE control.agent_id=%(agent)s "
    "    AND control.status IN ('pending','claimed') "
    "    AND control.kind='restart'"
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


_NONORDINARY_QUEUED: LiteralString = (
    "SELECT 1 FROM inbound_messages other WHERE other.agent_id=%(agent)s "
    "AND (other.status='claimed' OR (other.status='pending' "
    "AND NOT (other.kind=ANY(%(ordinary_kinds)s))))"
)


async def has_only_ordinary_pending(conn: AsyncConnectionLike, agent_id: int) -> bool:
    cursor = await conn.execute(
        "SELECT NOT EXISTS (" + _NONORDINARY_QUEUED + ")",
        {"agent": agent_id, "ordinary_kinds": list(DELIVERABLE_INBOUND_KINDS)},
    )
    return await cursor.fetchone() == (True,)


# meiva:note
# Settle the interrupt requests still pending when an invocation starts. The claim takes an interrupt that
# stands in front of the inbox before the invocation begins, so one left behind a note or a message was
# aimed at a turn that has since ended by itself. Left pending it would fire at the first turn of this
# invocation, the one that is answering the message, and cut it short.
async def settle_stale_interrupts(
    ctx: MeivaContext, agent_id: int, *, check_ordinary_queue: bool = False
) -> bool:
    pool = ctx.ops_pool
    if pool is None:
        return not check_ordinary_queue
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        if check_ordinary_queue:
            return await has_only_ordinary_pending(conn, agent_id)
        _ = await conn.execute(
            "UPDATE inbound_messages SET status='done' "
            "WHERE agent_id=%s AND kind=%s AND status='pending'",
            (agent_id, InboundKind.INTERRUPT.value),
        )

    return True


async def peek_head_batch(
    ctx: MeivaContext,
    agent_id: int,
    *,
    direct: bool = False,
    ordinary_pending_only: bool = False,
) -> list[ClaimedInbound]:
    pool = ctx.ops_pool
    if pool is None:
        return []
    async with pool.connection() as conn:
        cursor = await conn.execute(
            sql.SQL(
                "SELECT {columns} FROM inbound_messages WHERE id IN ({head}) "
                "AND (NOT %(ordinary)s OR NOT EXISTS ({queued})) "
                "ORDER BY created_at ASC, id ASC"
            ).format(
                columns=sql.SQL(_COLUMNS),
                head=sql.SQL(_HEAD_IDS),
                queued=sql.SQL(_NONORDINARY_QUEUED),
            ),
            {
                "agent": agent_id,
                "kinds": delivery_kinds(direct=direct),
                "ordinary": ordinary_pending_only,
                "ordinary_kinds": list(DELIVERABLE_INBOUND_KINDS),
            },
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
    claimed, _ = await delivery_recovery_rows(
        ctx, agent_id, include_deferred=include_deferred, direct=direct
    )
    return claimed


async def delivery_recovery_rows(
    ctx: MeivaContext,
    agent_id: int,
    *,
    include_deferred: bool,
    direct: bool,
    repair_pickups: bool = False,
) -> tuple[list[ClaimedInbound], list[ClaimedInbound]]:
    pool = ctx.ops_pool
    if pool is None:
        return [], []
    owner = ctx.original_incarnation
    epoch = owner.write_lease.epoch if owner and owner.write_lease else None
    async with pool.connection() as conn:
        cursor = await conn.execute(
            sql.SQL(
                "SELECT {columns}, status FROM inbound_messages "
                "WHERE agent_id=%(agent)s AND kind = ANY(%(kinds)s) "
                "AND ((status='claimed' "
                "AND payload->>'native_claim_lease' IS NULL "
                "AND (NOT %(direct)s OR {claim_epoch_matches}) "
                "AND (%(include_deferred)s OR NOT COALESCE(payload ? %(deferred)s, false) "
                "OR (%(direct)s AND payload ? %(late_check)s))) "
                "OR (%(repair)s AND status='done' AND kind='chat' "
                "  AND payload->%(pending)s::text='true'::jsonb "
                "  AND payload->%(attempt_epoch)s::text=to_jsonb(%(epoch)s::int))) "
                "ORDER BY created_at ASC, id ASC"
            ).format(
                columns=sql.SQL(_COLUMNS),
                claim_epoch_matches=sql.SQL(
                    external_claim_epoch_matches("payload", "%(epoch)s::int")
                ),
            ),
            {
                "agent": agent_id,
                "kinds": delivery_kinds(direct=direct),
                "include_deferred": include_deferred,
                "direct": direct,
                "epoch": epoch,
                "attempt_epoch": EXTERNAL_ATTEMPT_EPOCH,
                "deferred": EXTERNAL_DEFERRED,
                "late_check": EXTERNAL_LATE_RECORD_CHECK,
                "repair": repair_pickups,
                "pending": EXTERNAL_TIMELINE_PENDING,
            },
        )
        claimed: list[ClaimedInbound] = []
        accepted: list[ClaimedInbound] = []
        for raw in await cursor.fetchall():
            target = claimed if raw[-1] == "claimed" else accepted
            target.append(ClaimedInbound.from_row(raw[:-1]))
        return claimed, accepted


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


_RESERVE_BATCH_SQL = sql.SQL(
    "WITH {admission}reserved AS ("
    "UPDATE inbound_messages SET status='claimed', claimed_at=clock_timestamp(), "
    "payload = CASE WHEN %(direct)s THEN "
    "COALESCE(payload, '{{}}'::jsonb) || jsonb_build_object(%(reserved)s::text, true) "
    "ELSE payload END "
    "WHERE {authorized}id IN ({head}) RETURNING {columns}"
    "), cleared AS ("
    "UPDATE agents_meta SET wake_suppressed_until=NULL, wake_suppress_reason=NULL "
    "WHERE id=%(agent)s AND wake_suppressed_until IS NOT NULL "
    "AND EXISTS (SELECT 1 FROM reserved)"
    ") {result}"
)


def _reserve_sql(condition: sql.Composable | None = None) -> sql.Composed:
    admission = sql.SQL("")
    authorized = sql.SQL("")
    result: sql.Composable = sql.SQL(
        "SELECT {columns} FROM reserved ORDER BY created_at, id"
    ).format(columns=sql.SQL(_COLUMNS))
    if condition is not None:
        admission = sql.SQL(
            "admitted AS MATERIALIZED (SELECT m.id FROM agents_meta m "
            "WHERE m.id=%(agent)s AND {condition}), "
        ).format(condition=condition)
        authorized = sql.SQL("EXISTS (SELECT 1 FROM admitted) AND ")
        result = sql.SQL(
            "SELECT admitted.id IS NOT NULL, {columns} FROM (VALUES (1)) request(n) "
            "LEFT JOIN admitted ON TRUE LEFT JOIN reserved ON TRUE "
            "ORDER BY reserved.created_at, reserved.id"
        ).format(
            columns=sql.SQL(", ").join(
                sql.Identifier("reserved", column) for column in _COLUMNS.split(",")
            )
        )
    return _RESERVE_BATCH_SQL.format(
        admission=admission,
        authorized=authorized,
        result=result,
        columns=sql.SQL(_COLUMNS),
        head=sql.SQL(_HEAD_IDS),
    )


async def _reserve_hosted_batch(
    conn: AsyncConnection,
    owner: RuntimeIncarnation,
    *,
    timeout: float,
    params: dict[str, object],
) -> list[tuple[object, ...]]:
    condition, ownership = runtime_writer_condition(owner)
    rows = await execute_runtime_owner_batch(
        conn,
        owner.agent_id,
        _reserve_sql(condition),
        params | ownership,
        lock_timeout=f"{timeout:g}s",
    )
    if not rows or rows[0][0] is not True:
        raise RuntimeOwnershipLostError(f"agent {owner.agent_id} no longer owns its runtime row")
    return [row[1:] for row in rows if row[1] is not None]


async def reserve_head_batch(
    ctx: MeivaContext, agent_id: int, *, direct: bool = False
) -> list[ClaimedInbound]:
    pool = ctx.ops_pool
    if pool is None:
        return []
    timeout = min(CLAIM_ACQUIRE_TIMEOUT_CAP_S, pool.timeout)
    params: dict[str, object] = {
        "agent": agent_id,
        "kinds": delivery_kinds(direct=direct),
        "direct": direct,
        "reserved": EXTERNAL_RESERVATION_FIELD,
    }
    owner = ctx.original_incarnation
    async with pool.connection(timeout=timeout) as conn:
        if (
            owner is not None
            and owner.write_lease is not None
            and isinstance(conn, AsyncConnection)
            and conn.autocommit
        ):
            rows = await _reserve_hosted_batch(
                conn, owner.require_agent(agent_id), timeout=timeout, params=params
            )
        else:
            async with conn.transaction():
                _ = await conn.execute("SET TRANSACTION READ WRITE")
                _ = await conn.execute(
                    "SELECT set_config('lock_timeout', %s, true)", (f"{timeout:g}s",)
                )
                await lock_inbound_owner(conn, agent_id, incarnation=owner)
                cursor = await conn.execute(_reserve_sql(), params)
                rows = await cursor.fetchall()
    return [ClaimedInbound.from_row(row) for row in rows]


# meiva:note
# A returned input loses its claim time and keeps its queue position. Hosted callers return
# a reservation or an input with explicit evidence that the transport did not take it.
async def requeue_handed(ctx: MeivaContext, agent_id: int, handed: Sequence[Handed]) -> None:
    pool = ctx.ops_pool
    ids, claims = claim_columns(handed)
    if pool is None or not ids:
        return
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        _ = await conn.execute(
            "UPDATE inbound_messages m SET status='pending', claimed_at=NULL, "  # noqa: S608
            "payload = m.payload - %s - %s - %s - %s - %s "
            "FROM unnest(%s::bigint[], %s::timestamptz[]) AS r(id, claimed_at) "
            "WHERE m.agent_id=%s AND m.id=r.id AND m.kind=ANY(%s) AND m.status='claimed' "
            f"AND {CLAIM_MATCH}",
            (
                INPUT_KEY_FIELD,
                EXTERNAL_RESERVATION_FIELD,
                EXTERNAL_DEFERRED,
                EXTERNAL_LATE_RECORD_CHECK,
                EXTERNAL_TIMELINE_PENDING,
                ids,
                claims,
                agent_id,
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
    ids, claims = claim_columns(handed)
    requeued_ids: tuple[int, ...] = ()
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        if ids:
            rows = await aquery_all(
                conn,
                IdRow,
                "UPDATE inbound_messages m SET status='pending', claimed_at=NULL, "  # noqa: S608
                "payload = (COALESCE(m.payload, '{}'::jsonb) - %s - %s - %s - %s) || jsonb_build_object("
                "  %s::text, "
                "  CASE WHEN COALESCE(m.payload->>%s, '') ~ '^[0-9]+$' "
                "  THEN (m.payload->>%s)::int + 1 ELSE 1 END, "
                "  %s::text, "
                "  CASE WHEN jsonb_typeof(m.payload->%s) = 'array' "
                "  THEN m.payload->%s ELSE '[]'::jsonb END || to_jsonb(r.key)"
                ") "
                "FROM unnest(%s::bigint[], %s::text[], %s::timestamptz[]) AS r(id, key, claimed_at) "
                "WHERE m.id=r.id AND m.agent_id=%s AND m.kind=ANY(%s) "
                "AND m.status IN ('claimed', 'done') "
                f"AND {CLAIM_MATCH} "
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
                    claims,
                    agent_id,
                    list(EXTERNAL_INBOUND_KINDS),
                ),
            )
            requeued_set = {row.id for row in rows}
            requeued_ids = tuple(row_id for row_id in ids if row_id in requeued_set)
        if record_breaker:
            await record_harness_halt(conn, agent_id, reason)
    return requeued_ids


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
    ids, claims = claim_columns(handed)
    if pool is None or not ids:
        return []
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        return await aquery_all(
            conn,
            _RetiredRow,
            "UPDATE inbound_messages m SET status='done', payload=m.payload-%s-%s-%s "  # noqa: S608
            "FROM unnest(%s::bigint[], %s::timestamptz[]) AS r(id, claimed_at) "
            "WHERE m.agent_id=%s AND m.id=r.id AND m.kind=ANY(%s) AND m.status='claimed' "
            f"AND {CLAIM_MATCH} "
            "RETURNING m.id, m.kind",
            (
                EXTERNAL_LATE_RECORD_CHECK,
                EXTERNAL_DEFERRED,
                EXTERNAL_TIMELINE_PENDING,
                ids,
                claims,
                agent_id,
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
        if await commit_handed(ctx, agent_id, [entry], direct=direct):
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
    ids, claims = claim_columns(handed)
    if pool is None or not ids:
        return []
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        rows = await aquery_all(
            conn,
            DeferredRow,
            "WITH prior AS ("  # noqa: S608
            "  SELECT m.id, m.kind, COALESCE(m.payload ? %s, false) AS was_deferred "
            "  FROM unnest(%s::bigint[], %s::timestamptz[]) AS r(id, claimed_at) "
            "  JOIN inbound_messages m ON m.id=r.id "
            "  WHERE m.agent_id=%s AND m.status='claimed' "
            f"  AND {CLAIM_MATCH} "
            "  FOR UPDATE OF m"
            ") "
            "UPDATE inbound_messages m "
            "SET payload = COALESCE(m.payload, '{}'::jsonb) "
            "- %s || jsonb_build_object(%s::text, true) "
            "FROM prior "
            "WHERE m.id = prior.id "
            "RETURNING m.id, prior.kind, prior.was_deferred",
            (
                EXTERNAL_DEFERRED,
                ids,
                claims,
                agent_id,
                EXTERNAL_LATE_RECORD_CHECK,
                EXTERNAL_DEFERRED,
            ),
        )
    cleared = newly_deferred_chat_ids(rows)
    if cleared and on_commit is not None:
        on_commit(cleared=cleared)
    return cleared


# meiva:note
# A restart note is a pending row like any other, so a row returned to the queue by a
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
