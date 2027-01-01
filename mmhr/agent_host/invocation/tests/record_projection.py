"""Store what a record scan found, for tests that read a projected turn back."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from sqlite3 import Connection
from typing import NamedTuple

from mmhr.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
)
from mmhr.agent_host.invocation.projected_turn import ProjectedTurn, ProjectionGap, TurnObservation
from mmhr.agent_host.invocation.provider.records.agy_record import AgyTerminalReason
from mmhr.agent_host.invocation.provider.records.record_analysis import (
    RecordAnalysisBatch,
    load_record_analysis,
)
from mmhr.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    external_evidence,
    observed_turn,
    write_projection,
)
from mmhr.agent_host.invocation.settlement.delivery_store import (
    expand_members,
    read_delivery_batches,
)
from mmhr.agent_host.invocation.settlement.projection_store import (
    read_inbox_operation_ids,
    read_projected_turn,
    record_input_keys,
    write_projected_turn,
)
from mmhr.agent_host.invocation.settlement.turn_rows import record_projection_gap


class Stored(NamedTuple):
    written: tuple[str, ...]
    gaps: tuple[ProjectionGap, ...]


def store_scan(
    conn: Connection,
    source: ExternalRecordSource,
    session_id: str,
    *,
    now: datetime,
    writer_alive: bool = False,
    live_stop_reasons: Mapping[str, AgyTerminalReason] | None = None,
) -> Stored:
    """Scan the session and store its turns and gaps; `written` names the turns that changed."""
    scan = scan_external_record(
        source,
        session_id,
        record_input_keys(conn),
        now=now,
        writer_alive=writer_alive,
        live_stop_reasons=live_stop_reasons,
    )
    operations, batches = read_inbox_operation_ids(conn), read_delivery_batches(conn)
    written: list[str] = []
    for observed in scan.turns:
        turn = ProjectedTurn(
            observed.turn_key,
            observed.status,
            observed.result,
            None,
            observed.failure_reason,
            observed.failure_detail,
            observed.started_at,
            observed.ended_at,
            origin=observed.origin,
        )
        previous = read_projected_turn(conn, turn.turn_key)
        members = expand_members(observed, batches, operations)
        if write_projected_turn(conn, turn, inbox_ids=members) != previous:
            written.append(turn.turn_key)
    for gap in scan.gaps:
        record_projection_gap(conn, gap)
    return Stored(tuple(written), scan.gaps)


def show_external_turn(
    conn: Connection,
    source: ExternalRecordSource,
    observation: TurnObservation,
    *,
    now: datetime,
) -> ProjectedTurn:
    evidence = external_evidence(
        RecordProfile(source.harness, source.provider_home, source.workspace),
        observed_turn(observation),
        observation.input_keys[0] if observation.input_keys else None,
        analyses=RecordAnalysisBatch(load_record_analysis),
        input_keys=lambda: record_input_keys(conn),
    )
    shown = write_projection(conn, observation, evidence, now=now)
    assert isinstance(shown, ProjectedTurn)
    return shown


def stored_gap_refs(conn: Connection) -> list[str]:
    """The record references of the gaps shown in the timeline."""
    rows: list[tuple[str]] = conn.execute(
        "SELECT json_extract(meta_json, '$.source_ref') FROM timeline_items "
        "WHERE source = 'projection_gap'"
    ).fetchall()
    return [source_ref for (source_ref,) in rows]
