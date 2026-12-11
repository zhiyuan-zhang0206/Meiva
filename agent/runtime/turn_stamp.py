# meiva:note
# The completed-turn stamp: `last_active_at`, `last_message_text`, the corpse marker and
# the permanent-reject streak move together, and both turn drivers write them — the
# native `llm` node and the external-harness `harness_turn` node. It lives here rather
# than in either node because `agent/graph/llm` already reaches `claim`, so a claim ->
# llm import would close a package cycle (#5511).
# meiva:link agent/graph/llm/docs/turn-records.md

from __future__ import annotations

from psycopg import sql
from psycopg.errors import LockNotAvailable

from base.agents.context import MeivaContext
from base.agents.incarnation.write_lease import (
    execute_runtime_owner_batch,
    runtime_writer_condition,
)
from base.agents.messages.reply_intent import normalize_last_message_text
from base.agents.recovery.breaker import retryable_halt_clear_assignments
from base.log import logger

# meiva:note
# Flags and the reply preview describe the same completed turn. The breaker
# supplies the assignments that preserve an active authentication halt.
_STAMP_SQL = sql.SQL(
    "UPDATE agents_meta m SET last_active_at=now(), "
    "last_message_text=COALESCE(%(text)s,m.last_message_text), "
    "last_turn_fatal_at=NULL, last_turn_fatal_reason=NULL, {clear_halt} "
    "WHERE m.id={agent} AND {current} RETURNING m.id"
)


async def persist_last_active(ctx: MeivaContext, agent_id: int, text: str) -> None:
    if ctx.ops_pool is None:
        ctx.turn_progress.mark(agent_id)
        return
    clean_text = normalize_last_message_text(text)
    try:
        owner = ctx.original_incarnation
        if owner is not None:
            _ = owner.require_agent(agent_id)
        condition, params = runtime_writer_condition(owner, nowait=True)
        statement = _STAMP_SQL.format(
            agent=sql.Literal(agent_id),
            current=condition,
            clear_halt=retryable_halt_clear_assignments(),
        )
        async with ctx.ops_pool.connection() as conn:
            applied = await execute_runtime_owner_batch(
                conn, agent_id, statement, params | {"text": clean_text or None}, nowait=True
            )
        if applied:
            ctx.turn_progress.mark(agent_id)
    except LockNotAvailable:
        return
    except Exception:
        logger.warning(
            "[{label}] {body}",
            label="last-msg",
            event="last_msg",
            body=f"failed to persist last_active_at / last_message_text for agent {agent_id}",
        )
