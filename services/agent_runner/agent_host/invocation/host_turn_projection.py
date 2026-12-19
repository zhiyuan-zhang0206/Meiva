"""Projected-turn public door and identity-based read API (step 9, part 2a).

The cache and its writer/reader API live in `settlement.projection_store`; this module re-exports
that public store API and adds the reply/work/timestamp read helpers. The external record follower
and its reader are in `external.host_projection`. Nothing here switches the live `host_turns`
readers or writers; that cutover is S9.2b.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection
from typing import Protocol

from base.agents.history.timeline_item import TimelineItem
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_sequence
from services.agent_runner.agent_host.invocation.host_turn_store import (
    REPLY_PUBLICATION_DOMAIN,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    PROJECTION_VERSION,
    ProjectedHarness,
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProjectionFollow,
    ProjectionGap,
    RecordScan,
    TurnObservation,
    projection_gap,
    result_turn_key,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    attach_projected_reply_publication,
    ensure_projection_schema,
    has_projected_reply,
    has_projection_schema,
    projected_publication_key,
    projected_publication_source_key,
    projected_reply_created_at,
    read_projected_turn,
    read_projected_turn_for_inbox,
    read_projected_turn_for_publication,
    read_projected_turn_inputs,
    read_projected_turns_for_inboxes,
    read_projected_work_steps,
    read_projection_gaps,
    record_projection_gap,
    write_projected_reply_publication,
    write_projected_turn,
    write_projected_work_step,
)

__all__ = [
    "PROJECTION_VERSION",
    "REPLY_PUBLICATION_DOMAIN",
    "ProjectedHarness",
    "ProjectedTurn",
    "ProjectedTurnEvidence",
    "ProjectedTurnFailure",
    "ProjectedTurnQuery",
    "ProjectedTurnResult",
    "ProjectedTurnStatus",
    "ProjectionFollow",
    "ProjectionGap",
    "RecordScan",
    "TurnObservation",
    "attach_projected_reply_publication",
    "clear_projected_session",
    "ensure_projection_schema",
    "has_projected_reply",
    "has_projection_schema",
    "persist_record_scan",
    "projected_publication_key",
    "projected_publication_source_key",
    "projected_reply_created_at",
    "projection_gap",
    "read_inbox_operation_ids",
    "read_projected_input_timestamp",
    "read_projected_query",
    "read_projected_reply",
    "read_projected_turn",
    "read_projected_turn_for_inbox",
    "read_projected_turn_for_publication",
    "read_projected_turn_inputs",
    "read_projected_turns_for_inboxes",
    "read_projected_work",
    "read_projected_work_steps",
    "read_projection_gaps",
    "record_projection_gap",
    "result_turn_key",
    "write_projected_reply_publication",
    "write_projected_turn",
    "write_projected_work_step",
]


def _table_exists(conn: Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


@dataclass(frozen=True, slots=True)
class ProjectedTurnQuery:
    turn: ProjectedTurn
    inbox_id: int
    inbox_operation_id: str
    inputs: tuple[tuple[int, str], ...]


class ProjectedTurnEvidence(Protocol):
    """Reads the reply, work and input timestamp behind a projected turn's identity."""

    def read_reply(self, query: ProjectedTurnQuery) -> str | None: ...

    def read_work(
        self, query: ProjectedTurnQuery
    ) -> tuple[str | None, tuple[TimelineItem, ...]] | None: ...

    def read_input_timestamp(self, query: ProjectedTurnQuery) -> str | None: ...


def read_projected_query(conn: Connection, inbox_id: int) -> ProjectedTurnQuery | None:
    if type(inbox_id) is not int or not 0 < inbox_id <= MAX_SEQ:
        raise ValueError("invalid numeric inbox cursor")
    turn = read_projected_turn_for_inbox(conn, inbox_id)
    if turn is None:
        return None
    rows = object_sequence(
        conn.execute(
            """
            SELECT i.inbox_id, inbox.inbox_operation_id
            FROM host_projected_turn_inputs AS i
            JOIN host_inbox AS inbox ON inbox.id = i.inbox_id
            WHERE i.turn_key = ?
            ORDER BY i.ordinal, i.inbox_id
            """,
            (turn.turn_key,),
        ).fetchall()
    )
    inputs: list[tuple[int, str]] = []
    for row in rows:
        match row:
            case (int() as input_inbox_id, str() as operation_id):
                inputs.append((input_inbox_id, operation_id))
            case _:
                raise ValueError("Malformed projected turn input row")
    current = next((op for input_id, op in inputs if input_id == inbox_id), None)
    if current is None:
        raise ValueError("Projected turn does not map its requested inbox input")
    return ProjectedTurnQuery(turn, inbox_id, current, tuple(inputs))


def read_projected_reply(
    conn: Connection, inbox_id: int, evidence: ProjectedTurnEvidence
) -> str | None:
    query = read_projected_query(conn, inbox_id)
    if (
        query is None
        or query.turn.status is not ProjectedTurnStatus.COMPLETED
        or query.turn.publication_id is None
    ):
        return None
    try:
        return evidence.read_reply(query)
    except (OSError, RuntimeError, ValueError):
        return None


def read_projected_work(
    conn: Connection, inbox_id: int, evidence: ProjectedTurnEvidence
) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
    query = read_projected_query(conn, inbox_id)
    if query is None or query.turn.status is not ProjectedTurnStatus.COMPLETED:
        return None
    try:
        return evidence.read_work(query)
    except (OSError, RuntimeError, ValueError):
        return None


def read_projected_input_timestamp(
    conn: Connection, inbox_id: int, evidence: ProjectedTurnEvidence
) -> str | None:
    query = read_projected_query(conn, inbox_id)
    if query is None:
        return None
    try:
        return evidence.read_input_timestamp(query)
    except (OSError, RuntimeError, ValueError):
        return None


def read_inbox_operation_ids(conn: Connection) -> dict[str, int]:
    if not _table_exists(conn, "host_inbox"):
        return {}
    rows = object_sequence(conn.execute("SELECT id, inbox_operation_id FROM host_inbox").fetchall())
    result: dict[str, int] = {}
    for row in rows:
        match row:
            case (int() as inbox_id, str() as operation_id):
                result[operation_id] = inbox_id
            case _:
                raise ValueError("Malformed inbox operation row")
    return result


def clear_projected_session(conn: Connection, harness: ProjectedHarness, session_id: str) -> None:
    """Drop a session's cached projections before a rebuild from its record or checkpoint."""
    _require_transaction(conn, "Clearing projected turns")
    if not has_projection_schema(conn):
        return
    rows = object_sequence(
        conn.execute(
            """
            SELECT turn_key FROM host_projected_turns
            WHERE result_json IS NULL
               OR (json_extract(result_json, '$.harness') = ?
              AND json_extract(result_json, '$.session_id') = ?
               )
            """,
            (harness, session_id),
        ).fetchall()
    )
    keys: list[str] = []
    for row in rows:
        match row:
            case (str() as key,):
                keys.append(key)
            case _:
                raise ValueError("Malformed projected turn key")
    encoded = json.dumps(keys)
    for statement in (
        "DELETE FROM host_projected_work_steps WHERE turn_key IN (SELECT value FROM json_each(?))",
        "DELETE FROM host_projected_turn_inputs WHERE turn_key IN (SELECT value FROM json_each(?))",
        "DELETE FROM host_projected_turns WHERE turn_key IN (SELECT value FROM json_each(?))",
    ):
        _ = conn.execute(statement, (encoded,))
    _ = conn.execute(
        "DELETE FROM host_projection_gaps WHERE harness = ? AND session_id = ?",
        (harness, session_id),
    )


def _scan_sessions(scan: RecordScan) -> set[tuple[ProjectedHarness, str]]:
    sessions: set[tuple[ProjectedHarness, str]] = set()
    for turn in scan.turns:
        sessions.add((turn.result.harness, turn.result.session_id))
    for gap in scan.gaps:
        if gap.session_id is not None:
            sessions.add((gap.harness, gap.session_id))
    return sessions


def _mapped_inputs(observed: TurnObservation, operations: Mapping[str, int]) -> tuple[int, ...]:
    missing = [key for key in observed.input_keys if key not in operations]
    if missing:
        raise ValueError("Projected record input is missing from host_inbox")
    return tuple(operations[key] for key in observed.input_keys)


def _observed_turn(observed: TurnObservation) -> ProjectedTurn:
    return ProjectedTurn(
        observed.turn_key,
        observed.status,
        observed.result,
        None,
        observed.failure_reason,
        observed.failure_detail,
        observed.started_at,
        observed.ended_at,
    )


def _write_observed_turns(
    conn: Connection,
    scan: RecordScan,
    *,
    work: Mapping[str, tuple[TimelineItem, ...]],
    operations: Mapping[str, int],
    now: datetime | None,
) -> tuple[list[str], list[TurnObservation], list[ProjectionGap]]:
    written: list[str] = []
    cli_turns: list[TurnObservation] = []
    gaps: list[ProjectionGap] = []
    for observed in scan.turns:
        if observed.origin == "cli" and not observed.input_keys:
            cli_turns.append(observed)
            continue
        turn = _observed_turn(observed)
        try:
            inbox_ids = _mapped_inputs(observed, operations)
            existed = read_projected_turn(conn, turn.turn_key) is not None
            _ = write_projected_turn(
                conn,
                turn,
                inbox_ids=inbox_ids,
                work_steps=work.get(turn.turn_key, ()),
            )
        except ValueError as error:
            if now is None:
                raise
            gaps.append(
                projection_gap(
                    observed.result.harness,
                    observed.result.session_id,
                    f"input:{observed.turn_key}",
                    f"{type(error).__name__}: {error}",
                    now,
                )
            )
            continue
        if not existed:
            written.append(turn.turn_key)
    return written, cli_turns, gaps


def persist_record_scan(
    conn: Connection,
    scan: RecordScan,
    *,
    work_steps: Mapping[str, tuple[TimelineItem, ...]] | None = None,
    inbox_ids: Mapping[str, int] | None = None,
    rebuild: bool = False,
    session: tuple[ProjectedHarness, str] | None = None,
    now: datetime | None = None,
) -> ProjectionFollow:
    """Write a scanned record/checkpoint into the projected-turn store.

    CLI-origin turns without an inbox input stay for the existing `host_cli_turns` writer and are
    returned separately; this store holds input-bearing turns only.
    """
    _require_transaction(conn, "Persisting a record scan")
    if rebuild:
        sessions = _scan_sessions(scan)
        if session is not None:
            sessions.add(session)
        for harness, session_id in sessions:
            clear_projected_session(conn, harness, session_id)
    for gap in scan.gaps:
        record_projection_gap(conn, gap)
    operations = read_inbox_operation_ids(conn) if inbox_ids is None else dict(inbox_ids)
    work: Mapping[str, tuple[TimelineItem, ...]] = {} if work_steps is None else work_steps
    written, cli_turns, extra_gaps = _write_observed_turns(
        conn, scan, work=work, operations=operations, now=now
    )
    for gap in extra_gaps:
        record_projection_gap(conn, gap)
    return ProjectionFollow(tuple(written), tuple(cli_turns), (*scan.gaps, *extra_gaps))


def _require_transaction(conn: Connection, operation: str) -> None:
    if not conn.in_transaction:
        raise ValueError(f"{operation} requires the current transaction")
