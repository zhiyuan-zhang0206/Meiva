"""SQL for the hosted runner's pending wake scan and lane classification."""

from __future__ import annotations

import psycopg
from psycopg import sql as pgsql
from psycopg_pool import AsyncConnectionPool

from base.agents.incarnation.lifecycle_commands import after_external_terminate
from base.agents.messages.inbound import (
    EXTERNAL_DEFERRED,
    EXTERNAL_INBOUND_KINDS,
    EXTERNAL_LATE_RECORD_CHECK,
    external_continuation_ready,
    not_passive_inbound,
)
from base.agents.recovery.breaker import PENDING_WAKE_RETRIES_HALT
from services.agent_runner.agent_host.scheduling.record_recovery.owner import (
    OwnerRecordRecovery,
    merge_wakes,
)


# meiva:note
# Scan new inputs and explicit controls; never revive an expired turn, and never wake an idle
# agent for a passive lifecycle note. An idling agent on an external harness whose inbox still holds
# a row claimed for the harness is woken too: no invocation is running to settle it, so a crash or a
# restart left it handed over and unacknowledged, and the turn this wake starts reconciles it against
# the harness's record and delivers it again only when the record has no trace of it.
# meiva:link agent/graph/docs/harness-foreground.md
async def scan_rows(
    pool: AsyncConnectionPool[psycopg.AsyncConnection],
    machine: str,
    *,
    recovery: OwnerRecordRecovery | None = None,
) -> list[int]:
    async with pool.connection() as conn:
        rows = await (
            await conn.execute(
                pgsql.SQL(
                    "SELECT agents_meta.id FROM agents_meta WHERE machine=%s "
                    "AND ({recovery}) IS NOT NULL "
                    "AND (EXISTS (SELECT 1 FROM inbound_messages pending "
                    "WHERE pending.agent_id=agents_meta.id AND pending.status='pending' "
                    "AND {not_passive} AND {after_terminate}) "
                    "OR EXISTS (SELECT 1 FROM inbound_messages claimed "
                    "WHERE claimed.agent_id=agents_meta.id AND claimed.kind IN ('restart','terminate') "
                    "AND claimed.status='claimed') "
                    "OR (agents_meta.status IN ('idling','terminated') AND agents_meta.harness <> 'meiva' AND EXISTS ("
                    "SELECT 1 FROM inbound_messages handed "
                    "WHERE handed.agent_id=agents_meta.id AND handed.kind = ANY(%s) "
                    "AND ((handed.status='claimed' "
                    "AND handed.payload->>'native_claim_lease' IS NULL "
                    "AND {handed_not_passive} "
                    "AND (NOT COALESCE(handed.payload ? %s, false) "
                    "OR handed.payload ? %s)) OR ({continuation_ready})))))"
                ).format(
                    not_passive=pgsql.SQL(not_passive_inbound("pending")),
                    after_terminate=pgsql.SQL(after_external_terminate("pending")),
                    handed_not_passive=pgsql.SQL(not_passive_inbound("handed")),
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
    return await merge_wakes([row[0] for row in rows], machine, recovery)
