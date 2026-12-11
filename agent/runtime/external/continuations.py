# meiva:link agent/graph/docs/harness-foreground.md

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

from agent.ownership.inbound import lock_inbound_owner
from agent.preparation.external import confirmation_journal
from base.agents.context import MeivaContext
from base.agents.messages.harness_input_key import INPUT_KEY_FIELD
from base.agents.messages.inbound import (
    EXTERNAL_CONTINUATION_WORK,
    EXTERNAL_DEFERRED,
    EXTERNAL_LATE_RECORD_CHECK,
    EXTERNAL_STDIN_CONTINUATION,
)
from base.db.rows import aquery_all
from base.db.transaction import async_write_transaction
from base.lm.harness.session.evidence import (
    ContinuationState,
    continuation_key_from_attempts,
)

from .harness_foreground import Handed
from .harness_inbox import (
    CommitNotification,
    DeferredRow,
    due_continuation_row,
    newly_deferred_chat_ids,
)
from .submission import commit_handed_locked, handed_preparation_attempts


@dataclass(frozen=True, slots=True)
class ContinuationWork:
    key: str
    attempt_id: str
    leader: int
    cohort: tuple[Handed, ...]
    epoch: int
    session: str | None
    deadline: datetime
    state: ContinuationState
    dispatch_generation: UUID | None = None
    dispatch_lease: UUID | None = None
    receipt_turn: str | None = None
    receipt_generation: int | None = None
    recheck_seal: str | None = None
    origin: str = "continuation"


_CODEC = TypeAdapter(ContinuationWork)


async def due_continuation(
    ctx: MeivaContext, agent_id: int
) -> tuple[ContinuationWork, bool] | None:
    row = await due_continuation_row(ctx, agent_id)
    return (_CODEC.validate_python(row[0]), row[1] is True) if row else None


async def reserve_continuation(
    ctx: MeivaContext,
    agent_id: int,
    cohort: Sequence[Handed],
    *,
    timeout_seconds: float,
    on_commit: CommitNotification | None = None,
) -> ContinuationWork:
    pool = ctx.ops_pool
    if pool is None or not cohort:
        raise ValueError("a continuation requires an owned, claimed cohort")
    ids = [row_id for item in cohort for row_id in item.row_ids]
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        epoch = await (
            await conn.execute(
                "SELECT seq,session_id,statement_timestamp()+make_interval(secs=>%s) "
                "FROM agent_harness_epochs WHERE agent_id=%s AND ended_at IS NULL",
                (timeout_seconds, agent_id),
            )
        ).fetchone()
        if epoch is None or not isinstance(epoch[0], int) or not isinstance(epoch[2], datetime):
            raise RuntimeError(f"continuation has no active epoch for agent {agent_id}")
        session = epoch[1] if isinstance(epoch[1], str) else None
        key = continuation_key_from_attempts(entry.key for entry in cohort)
        work = ContinuationWork(
            key, f"stdin:{key}", ids[0], tuple(cohort), epoch[0], session, epoch[2], "planned"
        )
        rows = await aquery_all(
            conn,
            DeferredRow,
            "WITH prior AS ("
            "  SELECT id, kind, COALESCE(payload ? %s, false) AS was_deferred "
            "  FROM inbound_messages "
            "  WHERE agent_id=%s AND id=ANY(%s) AND status='claimed' "
            "  AND NOT COALESCE(payload ? %s, false) "
            "  FOR UPDATE"
            ") "
            "UPDATE inbound_messages m "
            "SET payload = COALESCE(m.payload, '{}'::jsonb) - %s || "
            "jsonb_build_object(%s::text, %s::text, %s::text, true) || "
            "CASE WHEN m.id=%s THEN jsonb_build_object(%s::text, %s::jsonb) ELSE '{}'::jsonb END "
            "FROM prior "
            "WHERE m.id = prior.id "
            "RETURNING m.id, prior.kind, prior.was_deferred",
            (
                EXTERNAL_DEFERRED,
                agent_id,
                ids,
                EXTERNAL_STDIN_CONTINUATION,
                EXTERNAL_LATE_RECORD_CHECK,
                EXTERNAL_STDIN_CONTINUATION,
                key,
                EXTERNAL_DEFERRED,
                work.leader,
                EXTERNAL_CONTINUATION_WORK,
                Jsonb(_CODEC.dump_python(work, mode="json")),
            ),
        )
        if len(rows) != len(ids):
            raise RuntimeError(f"continuation custody changed for agent {agent_id}")
    cleared = newly_deferred_chat_ids(rows)
    if cleared and on_commit is not None:
        on_commit(cleared=cleared)
    return work


async def dispatch_continuation(ctx: MeivaContext, agent_id: int, work: ContinuationWork) -> bool:
    if (pool := ctx.ops_pool) is None:
        return False
    owner = ctx.require_original_incarnation(agent_id)
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=owner)
        updated = await conn.execute(
            "UPDATE inbound_messages SET payload=jsonb_set(payload, ARRAY[%s], "
            "payload->%s || jsonb_build_object('state','dispatching', "
            "'dispatch_generation',%s::uuid,'dispatch_lease',%s::uuid)) "
            "WHERE agent_id=%s AND id=%s AND payload->%s->>'attempt_id'=%s "
            "AND payload->%s->>'state'='planned' "
            "AND (payload->%s->>'deadline')::timestamptz > statement_timestamp()",
            (
                EXTERNAL_CONTINUATION_WORK,
                EXTERNAL_CONTINUATION_WORK,
                owner.generation,
                owner.write_lease.id if owner.write_lease else None,
                agent_id,
                work.leader,
                EXTERNAL_CONTINUATION_WORK,
                work.attempt_id,
                EXTERNAL_CONTINUATION_WORK,
                EXTERNAL_CONTINUATION_WORK,
            ),
        )
        return updated.rowcount == 1


async def record_continuation_receipt(
    ctx: MeivaContext,
    agent_id: int,
    work: ContinuationWork,
    *,
    turn: str | None,
    generation: int,
    not_written: bool = False,
) -> None:
    if (pool := ctx.ops_pool) is None:
        return
    state = "planned" if not_written else "receipt" if turn is not None else "unknown"
    owner = ctx.require_original_incarnation(agent_id)
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=owner)
        _ = await conn.execute(
            "UPDATE inbound_messages SET payload=jsonb_set(payload, ARRAY[%s], payload->%s || "
            "jsonb_build_object('state',%s::text,'receipt_turn',%s::text,'receipt_generation',%s::int)) "
            "WHERE agent_id=%s AND id=%s AND payload->%s->>'attempt_id'=%s "
            "AND payload->%s->>'state'='dispatching' "
            "AND (payload->%s->>'dispatch_generation')::uuid=%s "
            "AND (payload->%s->>'dispatch_lease')::uuid IS NOT DISTINCT FROM %s",
            (
                EXTERNAL_CONTINUATION_WORK,
                EXTERNAL_CONTINUATION_WORK,
                state,
                turn,
                generation,
                agent_id,
                work.leader,
                EXTERNAL_CONTINUATION_WORK,
                work.attempt_id,
                EXTERNAL_CONTINUATION_WORK,
                EXTERNAL_CONTINUATION_WORK,
                owner.generation,
                EXTERNAL_CONTINUATION_WORK,
                owner.write_lease.id if owner.write_lease else None,
            ),
        )


async def seal_continuation(
    ctx: MeivaContext,
    agent_id: int,
    work: ContinuationWork,
    confirmed: tuple[Handed, ...],
    verdicts: dict[str, str],
    on_commit: CommitNotification,
) -> None:
    if (pool := ctx.ops_pool) is None:
        return
    async with (
        confirmation_journal(ctx, agent_id, handed_preparation_attempts(confirmed)) as journal,
        async_write_transaction(pool) as conn,
    ):
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        updated = await conn.execute(
            "UPDATE inbound_messages SET payload=jsonb_set(payload,ARRAY[%s], payload->%s || "
            "jsonb_build_object('state','checked','recheck_seal',%s::text,'verdicts',"
            "%s::jsonb || CASE WHEN payload->%s->>'state'='receipt' "
            "THEN jsonb_build_object(%s::text,'in_context') ELSE '{}'::jsonb END)) "
            "WHERE agent_id=%s AND id=%s AND payload->%s->>'attempt_id'=%s "
            "AND payload->%s->>'state' <> 'checked'",
            (
                EXTERNAL_CONTINUATION_WORK,
                EXTERNAL_CONTINUATION_WORK,
                f"{work.attempt_id}:recheck",
                Jsonb(verdicts),
                EXTERNAL_CONTINUATION_WORK,
                work.key,
                agent_id,
                work.leader,
                EXTERNAL_CONTINUATION_WORK,
                work.attempt_id,
                EXTERNAL_CONTINUATION_WORK,
            ),
        )
        if updated.rowcount != 1:
            return
        accepted = await commit_handed_locked(
            conn, ctx, agent_id, confirmed, direct=True, journal=journal
        )
        deferred_rows: list[DeferredRow] = []
        for item in work.cohort:
            deferred_rows.extend(
                await aquery_all(
                    conn,
                    DeferredRow,
                    "WITH prior AS ("
                    "  SELECT id, kind, COALESCE(payload ? %s, false) AS was_deferred "
                    "  FROM inbound_messages "
                    "  WHERE agent_id=%s AND id=ANY(%s) AND status='claimed' "
                    "  AND payload->>%s=%s AND payload->>%s=%s "
                    "  FOR UPDATE"
                    ") "
                    "UPDATE inbound_messages m "
                    "SET payload = COALESCE(m.payload, '{}'::jsonb) "
                    "- %s || jsonb_build_object(%s::text, true) "
                    "FROM prior "
                    "WHERE m.id = prior.id "
                    "RETURNING m.id, prior.kind, prior.was_deferred",
                    (
                        EXTERNAL_DEFERRED,
                        agent_id,
                        list(item.row_ids),
                        INPUT_KEY_FIELD,
                        item.key,
                        EXTERNAL_STDIN_CONTINUATION,
                        work.key,
                        EXTERNAL_LATE_RECORD_CHECK,
                        EXTERNAL_DEFERRED,
                    ),
                )
            )
    for entry in confirmed:
        if accepted.intersection(entry.row_ids):
            on_commit(human_input=entry.human)
    if cleared := newly_deferred_chat_ids(deferred_rows):
        on_commit(cleared=cleared)
