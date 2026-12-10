# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from psycopg import AsyncConnection

from base.agents.history.transcript_timeline.record.harness import input_wire_ids
from base.db.rows import aquery_all
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.transcript.input_store import ROW_KEY
from base.lm.harness.session.transcript.record_file import FileRow
from services.agent_runner.agent_host.scheduling.record_recovery.model import PreparedSource


@dataclass(frozen=True, slots=True)
class PendingRecordUsage:
    binding_id: UUID
    seal_id: UUID
    cut_position: int
    fact_keys: list[str]
    fact_offsets: list[int]
    fact_digests: list[str]


def pending_usage(source: PreparedSource, seal_id: UUID) -> PendingRecordUsage:
    witnesses: dict[str, tuple[int, str]] = {}
    for key, offset, digest in _witnesses(source):
        _ = witnesses.setdefault(key, (offset, digest))
    return PendingRecordUsage(
        source.binding.binding_id,
        seal_id,
        source.batch.cut.position,
        list(witnesses),
        [offset for offset, _ in witnesses.values()],
        [digest for _, digest in witnesses.values()],
    )


async def _queue_available(conn: AsyncConnection) -> bool:
    result = await conn.execute(
        "SELECT to_regclass('public.runtime_record_usage_pending') IS NOT NULL"
    )
    return await result.fetchone() == (True,)


async def enqueue_usage(conn: AsyncConnection, work: PendingRecordUsage) -> None:
    if not await _queue_available(conn):
        return
    _ = await conn.execute(
        """
        INSERT INTO runtime_record_usage_pending
            (binding_id,seal_id,cut_position,fact_keys,fact_offsets,fact_digests)
        VALUES (%s,%s,%s,%s,%s,%s)
        """,
        (
            work.binding_id,
            work.seal_id,
            work.cut_position,
            work.fact_keys,
            work.fact_offsets,
            work.fact_digests,
        ),
    )


async def claim_usage(
    conn: AsyncConnection, agent: int, machine: str, work: PendingRecordUsage
) -> PendingRecordUsage | None:
    if not await _queue_available(conn):
        return None
    binding = await (
        await conn.execute(
            "SELECT 1 FROM runtime_record_bindings "
            "WHERE binding_id=%s AND agent_id=%s AND machine=%s FOR UPDATE",
            (work.binding_id, agent, machine),
        )
    ).fetchone()
    if binding is None:
        return None
    rows = await aquery_all(
        conn,
        PendingRecordUsage,
        """
        DELETE FROM runtime_record_usage_pending q
        USING runtime_record_bindings b, runtime_source_watermarks w
        WHERE q.binding_id=b.binding_id AND b.agent_id=%s AND b.machine=%s
          AND q.binding_id=%s AND q.seal_id=%s AND w.binding_id=q.binding_id
          AND w.source_kind='record' AND q.cut_position<=w.complete_position
        RETURNING q.binding_id,q.seal_id,q.cut_position,q.fact_keys,q.fact_offsets,q.fact_digests
        """,
        (agent, machine, work.binding_id, work.seal_id),
    )
    return next(iter(rows), None)


async def usage_work(
    conn: AsyncConnection,
    agent: int,
    machine: str,
    limit: int,
) -> list[PendingRecordUsage]:
    if not await _queue_available(conn):
        return []
    return await aquery_all(
        conn,
        PendingRecordUsage,
        """
        SELECT q.binding_id,q.seal_id,q.cut_position,q.fact_keys,q.fact_offsets,q.fact_digests
        FROM runtime_record_usage_pending q JOIN runtime_record_bindings b USING (binding_id)
        WHERE b.agent_id=%s AND b.machine=%s
        ORDER BY q.binding_id,q.cut_position,q.seal_id LIMIT %s
        """,
        (agent, machine, limit),
    )


@dataclass(frozen=True, slots=True)
class _UsageAgent:
    agent_id: int


async def pending_usage_agents(conn: AsyncConnection, machine: str, limit: int) -> list[int]:
    if not await _queue_available(conn):
        return []
    rows = await aquery_all(
        conn,
        _UsageAgent,
        """
        SELECT DISTINCT b.agent_id
        FROM runtime_record_usage_pending q JOIN runtime_record_bindings b USING (binding_id)
        JOIN agents_meta a ON a.id=b.agent_id AND a.machine=b.machine
        WHERE b.machine=%s AND a.status='idling'
        ORDER BY b.agent_id LIMIT %s
        """,
        (machine, limit),
    )
    return [row.agent_id for row in rows]


async def stage_usage_witnesses(conn: AsyncConnection, work: PendingRecordUsage) -> None:
    if not work.fact_keys:
        return
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_facts
            (binding_id,source_kind,fact_key,content_digest,source_offset)
        SELECT %s,'record',fact_key,content_digest,source_offset
        FROM unnest(%s::text[],%s::bigint[],%s::text[])
            AS witness(fact_key,source_offset,content_digest)
        ON CONFLICT (binding_id,source_kind,fact_key) DO NOTHING
        """,
        (
            work.binding_id,
            work.fact_keys,
            work.fact_offsets,
            work.fact_digests,
        ),
    )


def _witnesses(source: PreparedSource) -> Iterator[tuple[str, int, str]]:
    harness = source.binding.harness
    keys = dict(source.timeline_input_keys)
    for candidate in source.batch.candidates:
        offset, end = candidate.main_offset, candidate.record_end
        if offset is None or end is None or offset < source.watermark.legacy_settled_cut:
            continue
        if end > source.batch.cut.position:
            continue
        raw = candidate.data
        row = FileRow(offset, end, {**raw, ROW_KEY: keys[offset]} if offset in keys else raw)
        for selector in _selectors(harness, row):
            key = "usage:" + sha256(selector.encode()).hexdigest()
            yield key, offset, candidate.content_digest


def _selectors(harness: str, row: FileRow) -> Iterator[str]:
    raw = row.row
    if harness == "codex":
        payload = raw.get("payload")
        if not is_object_dict(payload) or not isinstance(turn := payload.get("turn_id"), str):
            return
        if raw.get("type") == "token_usage_record" or (
            raw.get("type") == "event_msg"
            and payload.get("type")
            in ("task_started", "item_completed", "task_complete", "turn_aborted")
        ):
            yield f"turn:{turn}"
        return
    if harness == "antigravity" and raw.get("type") == "SYSTEM_MESSAGE":
        yield f"position:{row.offset}"
    if raw.get("isSidechain") is not True:
        for key in input_wire_ids(harness, (row,)):
            yield f"input:{key}"
