# meiva:note
# The completed-turn stamp: `last_active_at`, `last_message_text`, the corpse marker and
# the permanent-reject streak move together, and both turn drivers write them — the
# native `llm` node and the external-harness `harness_turn` node. It lives here rather
# than in either node because `agent/graph/llm` already reaches `claim`, so a claim ->
# llm import would close a package cycle (#5511).
# meiva:link agent/graph/llm/docs/turn-records.md

from __future__ import annotations

from base.agents.context import MeivaContext
from base.agents.incarnation.write_lease import runtime_write_is_current
from base.agents.messages.reply_intent import normalize_last_message_text
from base.agents.recovery.breaker import clear_permanent_reject_halt
from base.db.transaction import async_write_transaction
from base.log import logger


async def persist_last_active(ctx: MeivaContext, agent_id: int, text: str) -> None:
    if ctx.ops_pool is None:
        ctx.turn_progress.mark(agent_id)
        return
    clean_text = normalize_last_message_text(text)
    try:
        async with async_write_transaction(ctx.ops_pool) as conn, conn.cursor() as cur:
            if not await runtime_write_is_current(agent_id, ctx.original_incarnation, conn):
                return
            # meiva:note
            # A completed turn clears the halt through its one owner (`breaker.py::
            # clear_permanent_reject_halt`), so the streak, its reason and the "until human"
            # window leave together — a cleared streak beside a 3650-day window is exactly the
            # residue #5667 removes.
            if clean_text:
                await cur.execute(
                    "UPDATE agents_meta SET last_active_at = now(), last_message_text = %s, "
                    "last_turn_fatal_at = NULL, last_turn_fatal_reason = NULL WHERE id = %s",
                    (clean_text, agent_id),
                )
            else:
                await cur.execute(
                    "UPDATE agents_meta SET last_active_at = now(), "
                    "last_turn_fatal_at = NULL, last_turn_fatal_reason = NULL "
                    "WHERE id = %s",
                    (agent_id,),
                )
            await clear_permanent_reject_halt(cur, agent_id)
        ctx.turn_progress.mark(agent_id)
    except Exception:
        logger.warning(
            "[{label}] {body}",
            label="last-msg",
            event="last_msg",
            body=f"failed to persist last_active_at / last_message_text for agent {agent_id}",
        )
