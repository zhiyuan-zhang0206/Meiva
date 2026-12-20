from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

import pytest

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    request_digest,
)
from base.agents.inbox.sqlite_store import insert_inbound, install_inbox_schema
from base.agents.to_user.delivery.sqlite_store import ensure_publication_schema
from services.agent_runner.agent_host.invocation.host_turn_projection import (
    ProjectedTurnQuery,
    read_projected_input_timestamp,
    read_projected_reply,
    read_projected_work,
)
from services.agent_runner.agent_host.invocation.projected_turn import (
    PROJECTION_VERSION,
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProjectionGap,
    RecordScan,
    TurnObservation,
    result_turn_key,
)
from services.agent_runner.agent_host.invocation.projected_turn_schema import (
    ensure_projection_schema,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    attach_projected_reply_publication,
    has_projected_reply,
    has_projection_schema,
    persist_record_scan,
    projected_reply_created_at,
    read_inbox_operation_ids,
    read_projected_turn,
    read_projected_turn_for_inbox,
    read_projected_turn_for_publication,
    read_projected_turn_inputs,
    read_projected_turns_for_inboxes,
    read_projected_work_steps,
    read_projection_gaps,
    record_projection_gap,
    write_projected_turn,
    write_projected_work_step,
)

_AGENT = UUID("0190a000-0000-7000-8000-000000000305")
_SESSION = "0190a000-0000-7000-8000-000000009999"
_USER = OriginPrincipal("user:cluster")
_NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
_TIMESTAMP = "2026-12-19T12:00:00+00:00"


def _database() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    _ = conn.execute("BEGIN")
    install_inbox_schema(conn)
    ensure_publication_schema(conn)
    ensure_projection_schema(conn)
    return conn


def _fact(conn: sqlite3.Connection, key: str, text: str = "hello") -> tuple[int, str]:
    request = InboundRequest(_AGENT, _USER, OperationKey(key), "chat", text)
    receipt = insert_inbound(conn, request, digest=request_digest(request))
    return receipt.inbox_id, receipt.inbox_operation_id


def _result(turn: str = "turn-1", session: str = _SESSION) -> ProjectedTurnResult:
    return ProjectedTurnResult(
        harness="claude_code",
        session_id=session,
        provider_turn_id=turn,
    )


def test_projected_turn_roundtrip_is_immutable_and_attributes_merged_inputs() -> None:
    conn = _database()
    first, _ = _fact(conn, "first")
    second, _ = _fact(conn, "second")
    result = _result()
    turn = ProjectedTurn(
        result_turn_key(result),
        ProjectedTurnStatus.COMPLETED,
        result,
        started_at="2026-12-19T12:00:00Z",
        ended_at="2026-12-19T12:00:05Z",
    )
    work = (
        TimelineItem(item_id="call", kind="agent_code", payload="ls", activity_pending=True),
        TimelineItem(item_id="out", kind="code_output", payload="ok"),
    )
    stored = write_projected_turn(conn, turn, inbox_ids=(first, second), work_steps=work)
    assert stored.started_at == _TIMESTAMP
    assert write_projected_turn(conn, turn, inbox_ids=(first, second)) == stored
    assert read_projected_turn(conn, stored.turn_key) == stored
    assert read_projected_turn_for_inbox(conn, first) == stored
    assert read_projected_turn_for_inbox(conn, second) == stored
    assert read_projected_turns_for_inboxes(conn, (first, second)) == {
        first: stored,
        second: stored,
    }
    assert read_projected_turn_inputs(conn, stored.turn_key) == (first, second)
    assert read_projected_work_steps(conn, (stored.turn_key,)) == {stored.turn_key: work}
    assert stored.projection_version == PROJECTION_VERSION

    with pytest.raises(ValueError, match="immutable"):
        _ = write_projected_turn(
            conn,
            replace(
                stored,
                status=ProjectedTurnStatus.FAILED,
                failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
            ),
            inbox_ids=(first, second),
        )
    third, _ = _fact(conn, "third")
    with pytest.raises(ValueError, match="two projected turns"):
        _ = write_projected_turn(
            conn,
            ProjectedTurn(
                result_turn_key(_result("other")),
                ProjectedTurnStatus.FAILED,
                _result("other"),
                failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
            ),
            inbox_ids=(first, third),
        )
    with pytest.raises(ValueError, match="same inbox input twice"):
        _ = write_projected_turn(conn, stored, inbox_ids=(first, first))


def test_work_step_requires_its_transaction_and_updates_by_ordinal() -> None:
    conn = _database()
    inbox_id, _ = _fact(conn, "work")
    result = _result("work-turn")
    turn = ProjectedTurn(result_turn_key(result), ProjectedTurnStatus.COMPLETED, result)
    _ = write_projected_turn(conn, turn, inbox_ids=(inbox_id,))
    call = TimelineItem(item_id="tool", kind="agent_code", payload="ls", activity_pending=True)
    done = call.model_copy(update={"activity_pending": None})
    conn.commit()
    with pytest.raises(ValueError, match="transaction"):
        _ = write_projected_work_step(conn, turn.turn_key, call)
    _ = conn.execute("BEGIN")
    assert write_projected_work_step(conn, turn.turn_key, call, ordinal=0)
    assert write_projected_work_step(conn, turn.turn_key, done, ordinal=1)
    assert not write_projected_work_step(conn, turn.turn_key, done, ordinal=1)
    steps = read_projected_work_steps(conn, (turn.turn_key,))[turn.turn_key]
    assert [item.item_id for item in steps] == ["tool"]
    assert steps[0].activity_pending is None


def test_reply_publication_uses_turn_identity_and_binds_once() -> None:
    conn = _database()
    inbox_id, _ = _fact(conn, "reply")
    result = _result("reply-turn")
    turn = write_projected_turn(
        conn,
        ProjectedTurn(result_turn_key(result), ProjectedTurnStatus.COMPLETED, result),
        inbox_ids=(inbox_id,),
    )
    updated = attach_projected_reply_publication(conn, turn, mode="prefix", created_at=_NOW)
    assert updated.publication_id is not None
    source_key = f"meiva.projected-turn-reply.v1:{turn.turn_key}"
    assert conn.execute(
        "SELECT source_key, runtime_source_key FROM agent_publications WHERE id = ?",
        (updated.publication_id,),
    ).fetchone() == (source_key, sha256(source_key.encode()).digest())
    assert read_projected_turn_for_publication(conn, updated.publication_id) == updated
    assert projected_reply_created_at(conn, updated) == _NOW.isoformat()
    assert has_projected_reply(conn, inbox_id)
    assert attach_projected_reply_publication(conn, turn, mode="prefix", created_at=_NOW) == updated
    assert conn.execute("SELECT count(*) FROM agent_publications").fetchone() == (1,)


def test_projection_gap_is_idempotent_and_filterable() -> None:
    conn = _database()
    gap = ProjectionGap("codex", _SESSION, "codex:record:bad", "unsealed", _TIMESTAMP)
    record_projection_gap(conn, gap)
    record_projection_gap(conn, gap)
    assert read_projection_gaps(conn) == (gap,)
    assert read_projection_gaps(conn, harness="codex", session_id=_SESSION) == (gap,)
    assert read_projection_gaps(conn, harness="claude_code") == ()


class _Evidence:
    def __init__(self) -> None:
        self.queries: list[ProjectedTurnQuery] = []

    def read_reply(self, query: ProjectedTurnQuery) -> str | None:
        self.queries.append(query)
        return f"reply:{query.inbox_operation_id}"

    def read_work(
        self, query: ProjectedTurnQuery
    ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
        self.queries.append(query)
        return "reply", (TimelineItem(item_id="w", kind="agent_code", payload="ls"),)

    def read_input_timestamp(self, query: ProjectedTurnQuery) -> str | None:
        self.queries.append(query)
        return query.turn.started_at


def test_read_api_resolves_identity_and_gates_reply_on_publication() -> None:
    conn = _database()
    inbox_id, operation_id = _fact(conn, "read")
    result = _result("read-turn")
    turn = ProjectedTurn(
        result_turn_key(result),
        ProjectedTurnStatus.COMPLETED,
        result,
        started_at=_TIMESTAMP,
    )
    _ = write_projected_turn(conn, turn, inbox_ids=(inbox_id,))
    evidence = _Evidence()
    assert read_projected_reply(conn, inbox_id, evidence) is None
    assert evidence.queries == []
    assert read_projected_reply(conn, inbox_id + 100, evidence) is None
    with pytest.raises(ValueError, match="inbox cursor"):
        _ = read_projected_reply(conn, 0, evidence)

    _ = attach_projected_reply_publication(conn, turn, mode="prefix", created_at=_NOW)
    assert read_projected_reply(conn, inbox_id, evidence) == f"reply:{operation_id}"
    replay = read_projected_work(conn, inbox_id, evidence)
    assert replay is not None and replay[0] == "reply"
    assert read_projected_input_timestamp(conn, inbox_id, evidence) == _TIMESTAMP
    first_query = evidence.queries[0]
    assert first_query.inbox_id == inbox_id
    assert first_query.inputs == ((inbox_id, operation_id),)


def test_persist_record_scan_maps_inputs_skips_cli_turns_and_rebuilds_session() -> None:
    conn = _database()
    inbox_id, operation_id = _fact(conn, "scan")
    other_id, _ = _fact(conn, "other")
    result = _result("scan-turn")
    harness_result = _result("cli-turn")
    gap = ProjectionGap("claude_code", _SESSION, "ref", "detail", _TIMESTAMP)
    scan = RecordScan(
        (
            TurnObservation(result, ProjectedTurnStatus.COMPLETED, (operation_id,)),
            TurnObservation(harness_result, ProjectedTurnStatus.COMPLETED, origin="harness"),
        ),
        (gap,),
    )
    work = {result_turn_key(result): (TimelineItem(item_id="w", kind="agent_code", payload="ls"),)}
    follow = persist_record_scan(
        conn,
        scan,
        work_steps=work,
        inbox_ids=read_inbox_operation_ids(conn),
    )
    assert follow.written == (result_turn_key(result), result_turn_key(harness_result))
    own = read_projected_turn(conn, result_turn_key(harness_result))
    assert own is not None and own.origin == "harness"
    assert follow.gaps == (gap,)
    stored = read_projected_turn_for_inbox(conn, inbox_id)
    assert stored is not None and stored.result == result
    assert stored.turn_key == result_turn_key(result)
    assert read_projected_work_steps(conn, (stored.turn_key,)) == {
        stored.turn_key: work[stored.turn_key]
    }
    assert read_projected_turn_for_inbox(conn, other_id) is None

    other_result = _result("cli-turn", session="0190a000-0000-7000-8000-000000008888")
    other = ProjectedTurn(
        result_turn_key(other_result),
        ProjectedTurnStatus.FAILED,
        other_result,
        failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
    )
    _ = write_projected_turn(conn, other, inbox_ids=(other_id,))
    assert persist_record_scan(
        conn,
        RecordScan(
            (TurnObservation(result, ProjectedTurnStatus.COMPLETED, (operation_id,)),),
            (),
        ),
        inbox_ids=read_inbox_operation_ids(conn),
        rebuild=True,
    ).written == (result_turn_key(result),)
    assert read_projected_turn(conn, result_turn_key(result)) is not None
    assert read_projection_gaps(conn, harness="claude_code", session_id=_SESSION) == ()
    assert read_projected_turn(conn, result_turn_key(other_result)) == other


def test_persist_record_scan_rejects_a_record_input_missing_from_the_inbox() -> None:
    conn = _database()
    result = _result("missing")
    scan = RecordScan((TurnObservation(result, ProjectedTurnStatus.COMPLETED, ("9" * 64,)),))
    with pytest.raises(ValueError, match="host_inbox"):
        _ = persist_record_scan(conn, scan, inbox_ids={})


def test_writers_require_a_transaction_and_rollback_leaves_no_orphan_publications() -> None:
    conn = _database()
    inbox_id, _operation_id = _fact(conn, "transaction")
    result = _result("transaction-turn")
    turn = ProjectedTurn(result_turn_key(result), ProjectedTurnStatus.COMPLETED, result)
    conn.commit()
    with pytest.raises(ValueError, match="transaction"):
        _ = write_projected_turn(conn, turn, inbox_ids=(inbox_id,))
    assert read_projected_turn(conn, turn.turn_key) is None
    with pytest.raises(ValueError, match="transaction"):
        _ = attach_projected_reply_publication(
            conn,
            turn,
            mode="prefix",
            created_at=_NOW,
        )
    assert conn.execute("SELECT count(*) FROM agent_publications").fetchone() == (0,)
    _ = conn.execute("BEGIN")
    stored = write_projected_turn(conn, turn, inbox_ids=(inbox_id,))
    publication = attach_projected_reply_publication(
        conn,
        stored,
        mode="prefix",
        created_at=_NOW,
    )
    assert conn.execute(
        "SELECT count(*) FROM agent_timeline_row WHERE publication_id = ?",
        (publication.publication_id,),
    ).fetchone() == (1,)
    conn.rollback()
    assert read_projected_turn(conn, turn.turn_key) is None
    assert conn.execute("SELECT count(*) FROM agent_publications").fetchone() == (0,)
    assert conn.execute(
        "SELECT count(*) FROM agent_timeline_row WHERE publication_id IS NOT NULL"
    ).fetchone() == (0,)


def test_reply_without_inputs_gets_one_timeline_position() -> None:
    conn = _database()
    first, _ = _fact(conn, "preceding input")
    result = _result("harness-turn")
    turn = ProjectedTurn(
        result_turn_key(result),
        ProjectedTurnStatus.COMPLETED,
        result,
        origin="harness",
    )
    stored = write_projected_turn(conn, turn)
    published = attach_projected_reply_publication(conn, stored, mode="prefix", created_at=_NOW)
    assert published.publication_id is not None
    assert (
        attach_projected_reply_publication(conn, stored, mode="prefix", created_at=_NOW)
        == published
    )
    assert conn.execute(
        "SELECT kind, inbox_id, publication_id FROM agent_timeline_row ORDER BY seq"
    ).fetchall() == [("inbox", first, None), ("reply", None, published.publication_id)]


def test_rebuild_from_the_record_rebinds_the_existing_publication() -> None:
    conn = _database()
    inbox_id, operation_id = _fact(conn, "rebuild")
    result = _result("rebuild-turn")
    turn = ProjectedTurn(result_turn_key(result), ProjectedTurnStatus.COMPLETED, result)
    stored = write_projected_turn(conn, turn, inbox_ids=(inbox_id,))
    publication = attach_projected_reply_publication(
        conn,
        stored,
        mode="prefix",
        created_at=_NOW,
    )
    assert conn.execute("SELECT count(*) FROM agent_timeline_row").fetchone() == (2,)
    scan = RecordScan((TurnObservation(result, ProjectedTurnStatus.COMPLETED, (operation_id,)),))
    follow = persist_record_scan(
        conn,
        scan,
        inbox_ids=read_inbox_operation_ids(conn),
        rebuild=True,
        session=("claude_code", _SESSION),
    )
    assert follow.written == (turn.turn_key,)
    rebound = read_projected_turn(conn, turn.turn_key)
    assert rebound is not None and rebound.publication_id == publication.publication_id
    assert has_projected_reply(conn, inbox_id)
    assert projected_reply_created_at(conn, rebound) == _NOW.isoformat()
    assert conn.execute("SELECT count(*) FROM agent_publications").fetchone() == (1,)
    assert conn.execute(
        "SELECT count(*) FROM agent_timeline_row WHERE publication_id = ?",
        (publication.publication_id,),
    ).fetchone() == (1,)


def test_rebuild_by_session_clears_stale_rows_without_a_scan_turn() -> None:
    conn = _database()
    inbox_id, _operation_id = _fact(conn, "stale")
    result = _result("stale-turn")
    turn = ProjectedTurn(result_turn_key(result), ProjectedTurnStatus.COMPLETED, result)
    _ = write_projected_turn(conn, turn, inbox_ids=(inbox_id,))
    gap = ProjectionGap("claude_code", _SESSION, "claude:record", "unreadable", _TIMESTAMP)
    follow = persist_record_scan(
        conn,
        RecordScan((), (gap,)),
        rebuild=True,
        session=("claude_code", _SESSION),
    )
    assert follow.gaps == (gap,)
    assert read_projected_turn(conn, turn.turn_key) is None
    assert read_projected_turn_for_inbox(conn, inbox_id) is None


def test_persist_record_scan_records_a_mapping_gap_when_now_is_given() -> None:
    conn = _database()
    result = _result("missing")
    scan = RecordScan((TurnObservation(result, ProjectedTurnStatus.COMPLETED, ("9" * 64,)),))
    follow = persist_record_scan(conn, scan, inbox_ids={}, now=_NOW)
    assert follow.written == ()
    assert len(follow.gaps) == 1
    assert follow.gaps[0].source_ref == f"input:{result_turn_key(result)}"
    assert read_projected_turn(conn, result_turn_key(result)) is None


def test_failure_reason_is_strict() -> None:
    result = _result("strict-failure")
    with pytest.raises(ValueError, match="failure reason"):
        _ = ProjectedTurn(
            result_turn_key(result),
            ProjectedTurnStatus.FAILED,
            result,
            failure_reason="failed",  # pyright: ignore[reportArgumentType]
        )


def test_interrupted_turn_is_replaced_by_its_late_close_and_clears_its_gap() -> None:
    conn = _database()
    inbox_id, _operation_id = _fact(conn, "late-close")
    result = _result("late-turn")
    interrupted = ProjectedTurn(
        result_turn_key(result),
        ProjectedTurnStatus.INTERRUPTED,
        result,
        failure_reason=ProjectedTurnFailure.INTERRUPTED,
        started_at="2026-12-19T12:00:00Z",
    )
    stored = write_projected_turn(conn, interrupted, inbox_ids=(inbox_id,))
    gap = ProjectionGap(
        "claude_code", _SESSION, f"input:{stored.turn_key}", "immutable", _TIMESTAMP
    )
    record_projection_gap(conn, gap)
    closed = ProjectedTurn(
        stored.turn_key,
        ProjectedTurnStatus.COMPLETED,
        result,
        started_at="2026-12-19T12:00:00Z",
        ended_at="2026-12-19T12:00:05Z",
    )
    updated = write_projected_turn(conn, closed, inbox_ids=(inbox_id,))
    assert updated.status is ProjectedTurnStatus.COMPLETED
    assert updated.failure_reason is None
    assert updated.ended_at == "2026-12-19T12:00:05+00:00"
    assert read_projected_turn(conn, stored.turn_key) == updated
    assert read_projection_gaps(conn, harness="claude_code", session_id=_SESSION) == ()
    publication = attach_projected_reply_publication(
        conn,
        updated,
        mode="prefix",
        created_at=_NOW,
    )
    replayed = write_projected_turn(conn, closed, inbox_ids=(inbox_id,))
    assert replayed.publication_id == publication.publication_id


def test_partial_projection_schema_reads_as_absent() -> None:
    conn = _database()
    inbox_id, _ = _fact(conn, "partial")
    _ = conn.execute("DROP TABLE host_projected_turn_inputs")
    assert not has_projection_schema(conn)
    assert read_projected_reply(conn, inbox_id, _Evidence()) is None


def test_partial_schema_rebuild_clears_stale_rows() -> None:
    conn = _database()
    inbox_id, _operation_id = _fact(conn, "partial-rebuild")
    result = _result("partial-rebuild-turn")
    turn = ProjectedTurn(result_turn_key(result), ProjectedTurnStatus.COMPLETED, result)
    _ = write_projected_turn(conn, turn, inbox_ids=(inbox_id,))
    _ = conn.execute("DROP TABLE host_projected_turn_inputs")
    assert not has_projection_schema(conn)
    follow = persist_record_scan(
        conn,
        RecordScan(),
        rebuild=True,
        session=("claude_code", _SESSION),
    )
    assert follow.written == ()
    assert read_projected_turn(conn, turn.turn_key) is None
    assert read_projected_turn_for_inbox(conn, inbox_id) is None
