"""Inbox read surface: the pending-chat strip and the FYI notice lifetime."""

from collections.abc import Sequence
from datetime import datetime
from typing import NamedTuple

import psycopg
from psycopg import sql

from base.agents.messages.inbound import (
    EXTERNAL_DEFERRED,
    EXTERNAL_TIMELINE_PENDING,
    EXTERNAL_TIMELINE_PICKUP,
    business_inbound_payload,
)


class InboundRow(NamedTuple):
    """One row of inbound_messages (for timeline reads)."""

    id: int
    content: str
    kind: str
    source: str | None
    status: str
    created_at: datetime
    claimed_at: datetime | None = None
    # JSONB sidecar, None when the column is NULL. Only readers that need it
    # select the column (list_pending_inbounds — the multimodal
    # `{"content_blocks": [...]}` shape); the rest leave it defaulted.
    payload: dict[str, object] | None = None


# meiva:link base/agents/inbox/README.md
def list_pending_inbounds(
    db: psycopg.Connection,
    agent_id: int,
    *,
    pickup_shadow_ids: Sequence[int] = (),
    pickup_shadow_limit: int = 0,
) -> list[InboundRow]:
    shadow = (
        sql.SQL(
            "OR (ib.payload->{picked_up}='true'::jsonb AND ib.id=ANY({ids}::bigint[]) AND ib.id IN ("
            "    SELECT event.fact_ref FROM agent_runtime_streams stream "
            "    JOIN agent_runtime_events event ON event.agent_id=stream.agent_id "
            "    AND event.context_id=stream.context_id AND event.epoch=stream.epoch "
            "    WHERE stream.agent_id={agent} AND stream.active "
            "      AND event.kind='input_ack' AND event.provenance='inbound' "
            "      AND event.block_id IS NOT NULL AND event.visible "
            "      AND event.seq > stream.retention_floor AND event.seq > stream.last_seq-{limit} "
            "  ))"
        ).format(
            agent=sql.Literal(agent_id),
            limit=sql.Literal(pickup_shadow_limit),
            picked_up=sql.Literal(EXTERNAL_TIMELINE_PICKUP),
            ids=sql.Literal(list(pickup_shadow_ids)),
        )
        if pickup_shadow_ids and pickup_shadow_limit > 0
        else sql.SQL("")
    )
    with db.cursor() as cur:
        cur.execute(
            sql.SQL(
                "SELECT ib.id, ib.content, ib.kind, ib.source, ib.status, ib.created_at, "
                "       ib.claimed_at, {payload} "
                "FROM inbound_messages ib "
                "WHERE ib.agent_id = %s AND ib.kind = 'chat' "
                "AND ((NOT COALESCE(ib.payload->{picked_up}='true'::jsonb, false) "
                "AND (ib.status = 'pending' OR (ib.status = 'claimed' "
                "  AND ib.payload->>'native_claim_lease' IS NULL "
                "  AND NOT COALESCE(ib.payload ? %s, false) AND EXISTS ("
                "    SELECT 1 FROM agents_meta am WHERE am.id = ib.agent_id AND am.harness <> 'meiva'"
                "  )) OR (ib.status = 'done' "
                "  AND (ib.payload ? {timeline_pending}) AND EXISTS ("
                "    SELECT 1 FROM agents_meta am WHERE am.id = ib.agent_id AND am.harness <> 'meiva'"
                "  ) AND ("
                "    ib.payload->>'external_attempt_epoch' IS NULL "
                "    OR EXISTS ("
                "      SELECT 1 FROM agent_harness_epochs e "
                "      WHERE e.agent_id = ib.agent_id AND e.ended_at IS NULL "
                "        AND e.seq = (ib.payload->>'external_attempt_epoch')::int"
                "    )"
                "  )))) {pickup_shadow}) "
                "ORDER BY ib.created_at ASC, ib.id ASC"
            ).format(
                payload=sql.SQL(business_inbound_payload("ib.payload")),
                timeline_pending=sql.Literal(EXTERNAL_TIMELINE_PENDING),
                picked_up=sql.Literal(EXTERNAL_TIMELINE_PICKUP),
                pickup_shadow=shadow,
            ),
            (agent_id, EXTERNAL_DEFERRED),
        )
        return [InboundRow(*row) for row in cur.fetchall()]
