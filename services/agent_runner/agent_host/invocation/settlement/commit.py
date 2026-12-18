from dataclasses import replace
from datetime import datetime
from sqlite3 import Connection
from uuid import UUID

from base.agents.to_user.delivery.sqlite_store import append_publication_reference

from ..host_local import HostLocalWrites
from ..host_turn_facts import end_turn_timing
from ..host_turn_store import (
    publication_key,
    publication_source_key,
    record_directory_activity,
    settle_turn,
)
from ..host_turn_types import HostTurnInput, HostTurnRecord, HostTurnStatus
from .recovery import stage_reply_correction


def with_delivered_handoff(record: HostTurnRecord, request: HostTurnInput) -> HostTurnRecord:
    if record.result is None or request.handoff is None:
        return record
    return replace(
        record,
        result=record.result.model_copy(
            update={"handoff_inbox_id": request.handoff.receipt.inbox_id}
        ),
    )


def finish_turn(
    conn: Connection,
    claim: HostTurnRecord,
    record: HostTurnRecord,
    *,
    writes: HostLocalWrites,
    agent: UUID,
    now: datetime,
) -> HostTurnRecord:
    if record.status is not HostTurnStatus.RECONCILIATION_REQUIRED:
        end_turn_timing(conn, claim.inbox_id, now)
    record_directory_activity(conn, now)
    if record.result is not None and record.result.reply_ref is not None:
        publication = append_publication_reference(
            conn,
            publication_source_key(record),
            publication_key(record),
            mode=record.result.reply_mode or "naive",
            created_at=now,
        )
        record = replace(record, publication_id=publication.id)
    settled = settle_turn(conn, claim, record)
    if settled.result is not None and settled.result.invalid_visibility:
        stage_reply_correction(conn, writes, agent, settled)
    return settled
