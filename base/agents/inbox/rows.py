"""Inbox read surface: the pending-chat strip and the FYI notice lifetime."""

from datetime import datetime
from typing import NamedTuple

import psycopg
from psycopg import sql

from base.agents.messages.inbound import EXTERNAL_DEFERRED, business_inbound_payload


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


# meiva:note
# Pending chats stay in the composer strip. A claimed chat for the native
# harness moves to the conversation at claim. External chats remain visible
# here during pickup and leave when provider acceptance is committed or delivery
# uncertainty is recorded.
# The strip also needs the payload for attachments.
# meiva:link base/agents/inbox/README.md
def list_pending_inbounds(db: psycopg.Connection, agent_id: int) -> list[InboundRow]:
    with db.cursor() as cur:
        cur.execute(
            sql.SQL(
                "SELECT ib.id, ib.content, ib.kind, ib.source, ib.status, ib.created_at, "
                "       ib.claimed_at, {payload} "
                "FROM inbound_messages ib "
                "WHERE ib.agent_id = %s AND ib.kind = 'chat' "
                "AND (ib.status = 'pending' OR (ib.status = 'claimed' "
                "  AND ib.payload->>'native_claim_lease' IS NULL "
                "  AND NOT COALESCE(ib.payload ? %s, false) AND EXISTS ("
                "    SELECT 1 FROM agents_meta am WHERE am.id = ib.agent_id AND am.harness <> 'meiva'"
                "))) "
                "ORDER BY ib.created_at ASC, ib.id ASC"
            ).format(payload=sql.SQL(business_inbound_payload("ib.payload"))),
            (agent_id, EXTERNAL_DEFERRED),
        )
        return [InboundRow(*row) for row in cur.fetchall()]
