"""SQL for the hosted runner's pending wake scan and lane classification."""

from __future__ import annotations

import psycopg
from psycopg import sql as pgsql
from psycopg_pool import AsyncConnectionPool

from base.agents.incarnation.lifecycle_commands import pending_wake_inbound
from base.agents.messages.inbound import (
    EXTERNAL_DEFERRED,
    EXTERNAL_INBOUND_KINDS,
    EXTERNAL_LATE_RECORD_CHECK,
    external_claim_matches_active_epoch,
    external_continuation_ready,
    not_passive_inbound,
)
from base.agents.recovery.breaker import PENDING_WAKE_RETRIES_HALT


# meiva:note
# Scan new inputs and explicit controls; never revive an expired turn, and never wake an idle
# agent for a passive lifecycle note. Wake an idle external harness for a claim its active epoch can
# reconcile or a reservation it can refund. A retired epoch's submitted attempt remains historical
# evidence; its successor cannot verify or replay it.
# meiva:link agent/graph/docs/harness-foreground.md
async def scan_rows(
    pool: AsyncConnectionPool[psycopg.AsyncConnection],
    machine: str,
) -> list[int]:
    async with pool.connection() as conn:
        rows = await (
            await conn.execute(
                pgsql.SQL(
                    "SELECT agents_meta.id FROM agents_meta WHERE machine=%s "
                    "AND ({recovery}) IS NOT NULL "
                    "AND (EXISTS (SELECT 1 FROM inbound_messages pending "
                    "WHERE pending.agent_id=agents_meta.id AND {pending_wake}) "
                    "OR EXISTS (SELECT 1 FROM inbound_messages claimed "
                    "WHERE claimed.agent_id=agents_meta.id AND claimed.kind='restart' "
                    "AND claimed.status='claimed') "
                    "OR (agents_meta.status = 'idling' AND agents_meta.harness <> 'meiva' AND EXISTS ("
                    "SELECT 1 FROM inbound_messages handed "
                    "WHERE handed.agent_id=agents_meta.id AND handed.kind = ANY(%s) "
                    "AND ((handed.status='claimed' "
                    "AND handed.payload->>'native_claim_lease' IS NULL "
                    "AND {handed_not_passive} AND {claim_epoch_matches} "
                    "AND (NOT COALESCE(handed.payload ? %s, false) "
                    "OR handed.payload ? %s)) OR ({continuation_ready})))))"
                ).format(
                    pending_wake=pgsql.SQL(pending_wake_inbound("pending")),
                    handed_not_passive=pgsql.SQL(not_passive_inbound("handed")),
                    claim_epoch_matches=pgsql.SQL(external_claim_matches_active_epoch("handed")),
                    recovery=pgsql.SQL(PENDING_WAKE_RETRIES_HALT),
                    continuation_ready=pgsql.SQL(external_continuation_ready("handed")),
                ),
                (
                    machine,
                    list(EXTERNAL_INBOUND_KINDS),
                    EXTERNAL_DEFERRED,
                    EXTERNAL_LATE_RECORD_CHECK,
                ),
            )
        ).fetchall()
    return [row[0] for row in rows]
