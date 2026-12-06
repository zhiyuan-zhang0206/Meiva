from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from uuid import UUID

import psycopg
from psycopg.rows import class_row

from base.agents.epochs.write import birth_epoch
from base.agents.runtime_events import reader
from base.agents.runtime_events.model import MAX_SEAL_EVENTS, SealEvent
from base.agents.runtime_events.store import append_events
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import aquery_one
from base.deploy.schema.forward_markers import RUNTIME_TRANSFER_MARKER
from base.lm.harness.session.transcript.record_file import FileRow
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    SourceCut,
    SourceStamp,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RecoveryBinding,
    SourceWatermark,
)

TURN_CONTROL_KINDS = frozenset({"turn_opened", "turn_ended"})
DEFAULT_VERIFY_TAIL = 50


class ActivationStatus(StrEnum):
    ACTIVATED = "activated"
    DRY_RUN_OK = "dry_run_ok"
    ALREADY_ACTIVE = "already_active"
    SKIPPED_RUNNING = "skipped_running"
    SKIPPED_UNREADABLE = "skipped_unreadable"
    FAILED = "failed"


@dataclass(frozen=True)
class ActivationOutcome:
    agent_id: int
    harness: str
    machine: str | None
    status: ActivationStatus
    events_indexed: int = 0
    last_seq: int = 0
    verified_tail: int = 0
    v1_tail: int = 0
    detail: str = ""


class VerificationError(RuntimeError):
    pass


class SkipOutcomeError(Exception):
    def __init__(self, outcome: ActivationOutcome) -> None:
        super().__init__(outcome.detail)
        self.outcome = outcome


@dataclass(frozen=True)
class AgentRow:
    id: int
    status: str
    harness: str
    machine: str | None
    transfer_revision: int
    mode: str


@dataclass(frozen=True)
class StreamRow:
    last_seq: int
    retention_floor: int
    active: bool
    epoch: int
    context_id: UUID


@dataclass(frozen=True)
class EpochRow:
    seq: int
    harness: str
    session_id: str | None
    source_start: int | None


@dataclass(frozen=True)
class ExternalPrepared:
    existing_binding: RecoveryBinding | None
    existing_watermark: SourceWatermark | None
    session_id: str
    process_generation: int
    clone_floor_ref: str | None
    record_path: Path
    timing_path: Path | None
    ledger_path: Path | None
    ledger_cut: SourceCut
    start_cut: SourceCut
    end_cut: SourceCut
    end_stamp: SourceStamp | None
    rows: tuple[FileRow, ...]


_SELECT_AGENT_WITH_TRANSFER_SQL = """
    SELECT id, status, harness, machine, transfer_revision,
           COALESCE(config_overlay->>'user_delivery_mode', birth_config->>'user_delivery_mode', %s) AS mode
    FROM agents_meta WHERE id = %s
"""
_SELECT_AGENT_WITH_TRANSFER_FOR_UPDATE_SQL = """
    SELECT id, status, harness, machine, transfer_revision,
           COALESCE(config_overlay->>'user_delivery_mode', birth_config->>'user_delivery_mode', %s) AS mode
    FROM agents_meta WHERE id = %s FOR UPDATE
"""
_SELECT_AGENT_SQL = """
    SELECT id, status, harness, machine, 0 AS transfer_revision,
           COALESCE(config_overlay->>'user_delivery_mode', birth_config->>'user_delivery_mode', %s) AS mode
    FROM agents_meta WHERE id = %s
"""
_SELECT_AGENT_FOR_UPDATE_SQL = """
    SELECT id, status, harness, machine, 0 AS transfer_revision,
           COALESCE(config_overlay->>'user_delivery_mode', birth_config->>'user_delivery_mode', %s) AS mode
    FROM agents_meta WHERE id = %s FOR UPDATE
"""


async def _has_transfer_revision(conn: psycopg.AsyncConnection) -> bool:
    row = await (
        await conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name = %s", (RUNTIME_TRANSFER_MARKER,)
        )
    ).fetchone()
    return row is not None


async def load_agent(
    conn: psycopg.AsyncConnection,
    agent_id: int,
    default_mode: UserDeliveryMode,
    *,
    for_update: bool = False,
) -> AgentRow | None:
    has_transfer = await _has_transfer_revision(conn)
    if has_transfer:
        query = (
            _SELECT_AGENT_WITH_TRANSFER_FOR_UPDATE_SQL
            if for_update
            else _SELECT_AGENT_WITH_TRANSFER_SQL
        )
    else:
        query = _SELECT_AGENT_FOR_UPDATE_SQL if for_update else _SELECT_AGENT_SQL
    return await aquery_one(conn, AgentRow, query, (default_mode.value, agent_id))


async def load_stream(conn: psycopg.AsyncConnection, agent_id: int) -> StreamRow | None:
    return await aquery_one(
        conn,
        StreamRow,
        "SELECT last_seq, retention_floor, active, epoch, context_id "
        "FROM agent_runtime_streams WHERE agent_id = %s",
        (agent_id,),
    )


async def load_open_epoch(conn: psycopg.AsyncConnection, agent_id: int) -> EpochRow | None:
    return await aquery_one(
        conn,
        EpochRow,
        "SELECT seq, harness, session_id, source_start FROM agent_harness_epochs "
        "WHERE agent_id = %s AND ended_at IS NULL ORDER BY seq DESC LIMIT 1",
        (agent_id,),
    )


async def ensure_open_epoch(conn: psycopg.AsyncConnection, target: AgentRow) -> EpochRow:
    epoch = await load_open_epoch(conn, target.id)
    if epoch is not None:
        return epoch
    any_epoch = await (
        await conn.execute(
            "SELECT 1 FROM agent_harness_epochs WHERE agent_id = %s LIMIT 1", (target.id,)
        )
    ).fetchone()
    if any_epoch is not None:
        raise VerificationError("agent has no open harness epoch")
    sql_stmt, params = birth_epoch(target.id, harness=target.harness, model=None)
    _ = await conn.execute(sql_stmt, params)
    created = await load_open_epoch(conn, target.id)
    if created is None:
        raise VerificationError("failed to initialize open harness epoch")
    return created


async def ensure_stream_row(
    conn: psycopg.AsyncConnection,
    agent_id: int,
    epoch: int,
    context_id: UUID,
) -> StreamRow:
    _ = await conn.execute(
        "INSERT INTO agent_runtime_streams (agent_id, epoch, context_id, active) "
        "VALUES (%s, %s, %s, FALSE) ON CONFLICT (agent_id) DO NOTHING",
        (agent_id, epoch, context_id),
    )
    stream = await load_stream(conn, agent_id)
    if stream is None:
        raise RuntimeError(f"failed to initialize agent_runtime_streams row for agent {agent_id}")
    return stream


async def append_chunked(
    conn: psycopg.AsyncConnection,
    agent_id: int,
    head: int,
    events: Sequence[SealEvent],
) -> int:
    for start in range(0, len(events), MAX_SEAL_EVENTS):
        head = await append_events(conn, agent_id, head, events[start : start + MAX_SEAL_EVENTS])
    return head


async def fetch_tail_rows(
    conn: psycopg.AsyncConnection,
    agent_id: int,
    context_id: UUID,
    last_seq: int,
    limit: int,
    *,
    binding_id: UUID | None = None,
) -> list[reader.EventRow]:
    if last_seq <= 0 or limit <= 0:
        return []
    async with conn.cursor(row_factory=class_row(reader.EventRow)) as cur:
        _ = await cur.execute(
            """
            SELECT * FROM (
                SELECT e.agent_id, e.seq, e.epoch, e.context_id, e.kind, e.source_key,
                       e.turn_id, e.block_id, e.provenance, e.quote_eligible, e.started_at,
                       e.ended_at, e.binding_id, e.checkpoint_id, e.start_pos, e.end_pos,
                       e.block_pos, e.anchor_digest, e.fact_ref, e.fact_code, e.related_key,
                       e.member_from, e.member_to
                FROM agent_runtime_events e
                WHERE e.agent_id = %s AND e.seq <= %s AND e.visible
                  AND (%s::uuid IS NULL OR e.binding_id = %s)
                  AND e.kind NOT IN ('turn_opened', 'turn_ended')
                  AND (
                      e.kind NOT IN ('prompt', 'standing_note')
                      OR e.context_id = %s
                      OR EXISTS (
                          SELECT FROM agent_runtime_events m
                          WHERE m.agent_id = e.agent_id AND m.context_id = %s
                            AND m.kind = 'context_membership' AND m.seq <= %s
                            AND e.seq BETWEEN m.member_from AND m.member_to
                      )
                  )
                ORDER BY e.seq DESC
                LIMIT %s
            ) tail
            ORDER BY seq ASC
            """,
            (agent_id, last_seq, binding_id, binding_id, context_id, context_id, last_seq, limit),
        )
        return await cur.fetchall()
