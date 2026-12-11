from collections.abc import Sequence
from dataclasses import dataclass
from typing import LiteralString
from uuid import UUID

from base.agents.history.transcript_timeline.record.harness import wire_id
from base.db.protocols import AsyncConnectionLike
from base.native_process.runtime_incarnation import RuntimeWriteLease

REQUIRED_RECORD_INPUT = "timeline-publication-input-required"
RECORDED_RECORD_INPUT = "timeline-publication-input-recorded"
_SENT_PREFIX = "timeline-submitted-input:"


# meiva:link docs/history/2026-12-11/record-split-publication-attribution.md
def copy_record_publication_facts(
    old_binding: UUID,
    new_binding: UUID,
    *,
    old_end: int,
    new_floor: int,
    new_end: int,
    new_anchor: str,
) -> tuple[LiteralString, tuple[object, ...]]:
    return (
        """
        WITH source AS (
            SELECT fact_key,content_digest,source_offset FROM runtime_source_facts
            WHERE binding_id=%s AND source_kind='record'
              AND (starts_with(fact_key,'timeline-publication-')
                   OR starts_with(fact_key,'timeline-submitted-input:'))
        ), safe AS (
            SELECT NOT EXISTS (
                SELECT 1 FROM source WHERE fact_key IN (%s,%s) AND source_offset>%s
            ) AS ok
        ), copied AS (
            INSERT INTO runtime_source_facts
                (binding_id,source_kind,fact_key,content_digest,source_offset)
            SELECT %s,'record',fact_key,
                CASE WHEN fact_key=%s OR starts_with(fact_key,'timeline-submitted-input:')
                     THEN %s ELSE content_digest END,
                CASE WHEN fact_key=%s THEN %s
                     WHEN fact_key=%s OR starts_with(fact_key,'timeline-submitted-input:') THEN %s
                     ELSE source_offset END
            FROM source CROSS JOIN safe WHERE safe.ok
        )
        SELECT ok FROM safe
        """,
        (
            old_binding,
            REQUIRED_RECORD_INPUT,
            RECORDED_RECORD_INPUT,
            old_end,
            new_binding,
            REQUIRED_RECORD_INPUT,
            new_anchor,
            RECORDED_RECORD_INPUT,
            new_floor,
            REQUIRED_RECORD_INPUT,
            new_end,
        ),
    )


async def require_record_input(
    conn: AsyncConnectionLike, binding_id: UUID, offset: int, digest: str
) -> None:
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_facts
            (binding_id, source_kind, fact_key, content_digest, source_offset)
        VALUES (%s, 'record', %s, %s, %s)
        ON CONFLICT (binding_id, source_kind, fact_key) DO NOTHING
        """,
        (binding_id, REQUIRED_RECORD_INPUT, digest, offset),
    )


async def record_submitted_input_keys(
    conn: AsyncConnectionLike,
    agent_id: int,
    lease: RuntimeWriteLease,
    input_keys: Sequence[str],
) -> None:
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_facts
            (binding_id, source_kind, fact_key, content_digest, source_offset)
        SELECT b.binding_id, 'record', keys.fact_key, required.content_digest, required.source_offset
        FROM runtime_record_bindings b
        JOIN runtime_source_facts required
          ON required.binding_id=b.binding_id AND required.source_kind='record'
          AND required.fact_key=%s
        CROSS JOIN unnest(%s::text[]) AS keys(fact_key)
        WHERE b.agent_id=%s AND b.epoch=%s AND b.machine=%s AND b.state='active'
          AND NOT EXISTS (
              SELECT 1 FROM runtime_source_facts recorded
              WHERE recorded.binding_id=b.binding_id AND recorded.source_kind='record'
                AND recorded.fact_key=%s
          )
        ON CONFLICT (binding_id, source_kind, fact_key) DO NOTHING
        """,
        (
            REQUIRED_RECORD_INPUT,
            [_SENT_PREFIX + wire_id(lease.harness, key) for key in input_keys],
            agent_id,
            lease.epoch,
            lease.machine,
            RECORDED_RECORD_INPUT,
        ),
    )


async def _record_boundaries(
    conn: AsyncConnectionLike, binding_id: UUID
) -> tuple[int | None, int | None]:
    result = await conn.execute(
        """
        SELECT
          max(source_offset) FILTER (WHERE fact_key=%s),
          max(source_offset) FILTER (WHERE fact_key=%s)
        FROM runtime_source_facts
        WHERE binding_id=%s AND source_kind='record' AND fact_key IN (%s, %s)
        """,
        (
            REQUIRED_RECORD_INPUT,
            RECORDED_RECORD_INPUT,
            binding_id,
            REQUIRED_RECORD_INPUT,
            RECORDED_RECORD_INPUT,
        ),
    )
    row = await result.fetchone()
    if row is None:
        return None, None
    return (
        row[0] if isinstance(row[0], int) else None,
        row[1] if isinstance(row[1], int) else None,
    )


@dataclass(frozen=True)
class RecordPublicationBoundary:
    offset: int | None
    admission: bool


async def record_publication_start(
    conn: AsyncConnectionLike,
    binding_id: UUID,
    legacy_cut: int,
    record_inputs: Sequence[tuple[int, str, str]],
) -> RecordPublicationBoundary:
    required, recorded = await _record_boundaries(conn, binding_id)
    if required is None:
        return RecordPublicationBoundary(legacy_cut, admission=False)
    if recorded is not None:
        return RecordPublicationBoundary(max(legacy_cut, recorded), admission=True)
    inputs = {
        pos: (_SENT_PREFIX + key, digest) for pos, key, digest in record_inputs if pos >= required
    }
    if not inputs:
        return RecordPublicationBoundary(None, admission=True)
    result = await conn.execute(
        """
        SELECT fact_key FROM runtime_source_facts
        WHERE binding_id=%s AND source_kind='record' AND fact_key=ANY(%s)
        """,
        (binding_id, [key for key, _ in inputs.values()]),
    )
    sent = {row[0] for row in await result.fetchall()}
    matched = min((pos for pos, (key, _) in inputs.items() if key in sent), default=None)
    if matched is None:
        return RecordPublicationBoundary(None, admission=True)
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_facts
            (binding_id, source_kind, fact_key, content_digest, source_offset)
        VALUES (%s, 'record', %s, %s, %s)
        ON CONFLICT (binding_id, source_kind, fact_key) DO NOTHING
        """,
        (binding_id, RECORDED_RECORD_INPUT, inputs[matched][1], matched),
    )
    return RecordPublicationBoundary(max(legacy_cut, matched), admission=True)
