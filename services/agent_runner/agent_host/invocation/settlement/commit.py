from dataclasses import replace
from datetime import datetime
from sqlite3 import Connection
from uuid import UUID

from base.agents.inbox.host_write import InboundRequest, OriginPrincipal
from base.agents.to_user.delivery.sqlite_store import append_publication_reference

from ..host_local import (
    HARNESS_HANDOFF_DELIVERED_KIND,
    HostLocalWrites,
)
from ..host_turn_claims import handoff_delivery_key, pending_handoff
from ..host_turn_facts import end_turn_timing, read_turn_timings
from ..host_turn_store import (
    publication_key,
    publication_source_key,
    read_work_steps,
    record_directory_activity,
    settle_turn,
)
from ..host_turn_types import (
    HostTurnFailure,
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    result_turn_key,
)
from .projection_store import read_projected_turn, write_projected_turn
from .recovery import stage_reply_correction


def _projected_result(result: HostTurnResult) -> ProjectedTurnResult | None:
    if result.harness == "meiva":
        return None
    try:
        return ProjectedTurnResult(
            harness=result.harness,
            session_id=result.session_id,
            provider_turn_id=result.provider_turn_id,
            provider_status=result.provider_status,
        )
    except ValueError:
        return None


def _write_projected_turn(conn: Connection, record: HostTurnRecord) -> None:
    result = record.result
    if result is None:
        return
    identity = _projected_result(result)
    if identity is None:
        return
    timing = read_turn_timings(conn, (record.inbox_id,)).get(record.inbox_id)
    work = read_work_steps(conn, (record.inbox_id,)).get(record.inbox_id, ())
    status = ProjectedTurnStatus.COMPLETED
    failure = None
    if record.status is not HostTurnStatus.COMPLETED:
        status = ProjectedTurnStatus.FAILED
        failure = ProjectedTurnFailure.PROVIDER_FAILED
    turn = ProjectedTurn(
        result_turn_key(identity),
        status,
        identity,
        record.publication_id,
        failure,
        record.failure_detail,
        None if timing is None else timing[0],
        None if timing is None else timing[1],
    )
    existing = read_projected_turn(conn, turn.turn_key)
    if (
        existing is not None
        and existing.publication_id is None
        and record.publication_id is not None
    ):
        # A steered cohort shares one projected turn; the answering input owns the reply
        # publication after an earlier input already wrote the completed turn row.
        _ = conn.execute(
            "UPDATE host_projected_turns SET publication_id = ? "
            "WHERE turn_key = ? AND publication_id IS NULL",
            (record.publication_id, turn.turn_key),
        )
    _ = write_projected_turn(conn, turn, inbox_ids=(record.inbox_id,), work_steps=work)


def _record_handoff_delivery(
    conn: Connection, writes: HostLocalWrites, agent: UUID, record: HostTurnRecord, inbox_id: int
) -> HostTurnRecord:
    if record.result is None and record.failure_reason is not HostTurnFailure.INTERRUPTED:
        return record
    if pending_handoff(conn, agent, inbox_id, existing=True) is None:
        return record
    if record.result is not None:
        return replace(
            record, result=record.result.model_copy(update={"handoff_inbox_id": inbox_id})
        )
    # A confirmed submission that ended interrupted has no result JSON. Its receipt shares
    # the settlement transaction and carries only the handoff identity.
    _ = writes.stage_inbound(
        conn,
        InboundRequest(
            agent,
            OriginPrincipal("system"),
            handoff_delivery_key(inbox_id),
            HARNESS_HANDOFF_DELIVERED_KIND,
            "Harness handoff delivered before interruption.",
        ),
        target=agent,
    )
    return record


def finish_turn(
    conn: Connection,
    claim: HostTurnRecord,
    record: HostTurnRecord,
    *,
    writes: HostLocalWrites,
    agent: UUID,
    now: datetime,
    handoff_id: int | None = None,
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
    if handoff_id is not None:
        record = _record_handoff_delivery(conn, writes, agent, record, handoff_id)
    result = record.result
    if result is not None:
        persisted = result.model_copy(
            update={"recommended_skills": (), "invalid_visibility": False}
        )
        record = replace(record, result=persisted)
    settled = settle_turn(conn, claim, record)
    _write_projected_turn(conn, settled)
    if result is not None and result.invalid_visibility:
        stage_reply_correction(conn, writes, agent, settled)
    return settled
