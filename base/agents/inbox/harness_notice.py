# meiva:note
# One inbound for work a harness session reports after its turn ended — a background
# command finishing, an answer the CLI wrote on its own. The session holds no inbox,
# so the host writes the row; this module owns its shape, beside the other shapes one
# inbound can take.
# meiva:note
# `system:harness` reads as a framework note in the envelope the claim node wraps it
# in, which is what this is: neither the user nor a peer agent sent it, and the agent
# may not mistake it for either. It is a `chat` inbound — not `system_note` — because
# the point is to run a turn: the report is work the agent asked for, and a note
# nobody must answer would leave the agent exactly as unaware as before (#5663). The
# host publishes the wake after the authorized insert commits.
# meiva:link base/lm/harness/docs/attribution.md
from __future__ import annotations

from base.agents.inbox.insert import (
    emit_prepared_event,
    insert_inbound_message_in_transaction,
)
from base.agents.inbox.wake import publish_inbound_wake
from base.agents.incarnation.write_lease import runtime_write_is_current_sync
from base.db import Database
from base.events.live.bus import EventBus
from base.native_process.runtime_incarnation import RuntimeIncarnation

HARNESS_NOTICE_SOURCE = "system:harness"


def insert_harness_notice(
    db: Database, bus: EventBus, incarnation: RuntimeIncarnation, text: str
) -> int | None:
    agent_id = incarnation.agent_id
    with db.write_transaction() as conn, conn.cursor() as cur:
        if not runtime_write_is_current_sync(conn, incarnation):
            return None
        inbound_id, event = insert_inbound_message_in_transaction(
            cur, agent_id, text, HARNESS_NOTICE_SOURCE
        )
    emit_prepared_event(event)
    publish_inbound_wake(db, bus, agent_id, str(inbound_id))
    return inbound_id
