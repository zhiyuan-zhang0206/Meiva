# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from dataclasses import asdict, dataclass
from typing import LiteralString, Protocol
from uuid import UUID

from psycopg import AsyncConnection, sql
from psycopg.types.json import Jsonb

from base.agents.messages.harness_input_key import INPUT_KEY_FIELD
from base.agents.messages.inbound import (
    EXTERNAL_ATTEMPT_EPOCH,
    EXTERNAL_DEFERRED,
    EXTERNAL_INBOUND_KINDS,
    EXTERNAL_LATE_RECORD_CHECK,
)
from base.agents.runtime_events.usage import usage_schema
from base.db.rows import aquery_all, aquery_one
from base.db.scan import KeysetScan, PendingAge, isolated_item
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.events.live.projection import AgentUpdated
from services.agent_runner.agent_host.runtime_timeline import external_timeline_origin
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    StaleSourceError,
    available,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    BYTES_PREFIX,
    IDENTITY_PREFIX,
    RecordMove,
    SourceCandidate,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import PreparedSource


async def stage_refresh(
    conn: AsyncConnection, prepared: PreparedSource, fresh: tuple[SourceCandidate, ...]
) -> tuple[str, ...]:
    if fresh:
        await _stage_input_checks(conn, prepared)
        _ = await conn.execute(
            """
            INSERT INTO runtime_record_refresh_intents (binding_id,source_kind,source_key)
            VALUES (%s,%s,%s)
            ON CONFLICT DO NOTHING
            """,
            (
                prepared.binding.binding_id,
                prepared.watermark.source_kind,
                prepared.batch.cut.anchor_digest,
            ),
        )
    return tuple(ref for ref in prepared.watermark.pending_refs if not ref.startswith("ledger:"))


async def _stage_input_checks(conn: AsyncConnection, prepared: PreparedSource) -> None:
    binding = prepared.binding
    if binding.state != "active":
        return
    _ = await conn.execute(
        """
        UPDATE inbound_messages AS input
        SET payload = input.payload || jsonb_build_object(
            %s::text, jsonb_build_object(
                'attempt', input.payload->>%s, 'binding', %s::uuid, 'cut', %s::bigint
            )
        )
        FROM agent_harness_epochs AS epoch
        WHERE input.agent_id=%s AND input.status='claimed' AND input.kind=ANY(%s)
          AND input.payload->>'native_claim_lease' IS NULL
          AND input.payload ? %s AND input.payload ? %s
          AND epoch.agent_id=input.agent_id AND epoch.ended_at IS NULL
          AND epoch.seq=%s AND epoch.session_id=%s AND epoch.harness=%s
          AND COALESCE((input.payload->>%s)::integer, epoch.seq)=epoch.seq
        """,
        (
            EXTERNAL_LATE_RECORD_CHECK,
            INPUT_KEY_FIELD,
            binding.binding_id,
            prepared.batch.cut.position,
            binding.agent_id,
            list(EXTERNAL_INBOUND_KINDS),
            EXTERNAL_DEFERRED,
            INPUT_KEY_FIELD,
            binding.epoch,
            binding.session_id,
            binding.harness,
            EXTERNAL_ATTEMPT_EPOCH,
        ),
    )


@dataclass(frozen=True)
class _Refresh:
    agent_id: int
    binding_id: UUID
    source_kind: str
    source_key: str
    row_version: str


class _RefreshPublisher(Protocol):
    async def publish_best_effort(self, payload: str, *, context: str) -> int | None: ...


type RefreshKey = tuple[UUID, str, str]


async def announce_refreshes(
    pool: AsyncConnectionSource,
    bus: _RefreshPublisher,
    machine: str,
    limit: int,
    scan: KeysetScan[RefreshKey],
) -> None:
    async with pool.connection() as conn:
        if not await available(conn):
            return
        age = await aquery_one(
            conn,
            PendingAge,
            """
            SELECT GREATEST(EXTRACT(EPOCH FROM statement_timestamp() - MIN(i.created_at)), 0)::float8
                   AS age_seconds
            FROM runtime_record_refresh_intents i
            JOIN runtime_record_bindings b USING (binding_id)
            WHERE b.machine=%s
            """,
            (machine,),
        )
        scan.oldest_pending_age_seconds = age.age_seconds if age is not None else 0
        if scan.high is None:
            high = await aquery_one(
                conn,
                _Refresh,
                """
                SELECT b.agent_id,i.binding_id,i.source_kind,i.source_key,i.xmin::text AS row_version
                FROM runtime_record_refresh_intents i
                JOIN runtime_record_bindings b USING (binding_id)
                WHERE b.machine=%s
                ORDER BY i.binding_id DESC, i.source_kind DESC, i.source_key DESC LIMIT 1
                """,
                (machine,),
            )
            if high is None:
                return
            scan.high = (high.binding_id, high.source_kind, high.source_key)
        after = scan.after or (None, None, None)
        pending = await aquery_all(
            conn,
            _Refresh,
            """
            SELECT b.agent_id,i.binding_id,i.source_kind,i.source_key,i.xmin::text AS row_version
            FROM runtime_record_refresh_intents i
            JOIN runtime_record_bindings b USING (binding_id)
            WHERE b.machine=%s
              AND (%s::uuid IS NULL OR (i.binding_id, i.source_kind, i.source_key) > (%s, %s, %s))
              AND (i.binding_id, i.source_kind, i.source_key) <= (%s, %s, %s)
            ORDER BY i.binding_id, i.source_kind, i.source_key LIMIT %s
            """,
            (machine, after[0], *after, *scan.high, limit),
        )
    for entry in pending:
        with isolated_item(
            "record-refresh",
            f"binding {entry.binding_id} source {entry.source_kind} key {entry.source_key}",
            on_skip=scan.skip,
        ):
            event = AgentUpdated(agent_id=entry.agent_id)
            sent = await bus.publish_best_effort(event.model_dump_json(), context="record_recovery")
            if sent is not None:
                async with async_write_transaction(pool) as conn:
                    _ = await conn.execute(
                        """
                        DELETE FROM runtime_record_refresh_intents
                        WHERE binding_id=%s AND source_kind=%s AND source_key=%s AND xmin=%s::xid
                        """,
                        (entry.binding_id, entry.source_kind, entry.source_key, entry.row_version),
                    )
    scan.advance([(row.binding_id, row.source_kind, row.source_key) for row in pending], limit)


@dataclass(frozen=True, slots=True)
class _RecordCoordinates:
    binding: UUID
    first_unproved: int
    moves: tuple[RecordMove, ...]

    @property
    def rows(self) -> dict[int, int]:
        return {row.old_start: row.new_start for row in self.moves}

    @property
    def cuts(self) -> dict[int, int]:
        ends = {row.old_start + row.length: row.new_start + row.length for row in self.moves}
        return self.rows | ends

    def parameters(self) -> dict[str, object]:
        return {
            "binding": self.binding,
            "floor": self.first_unproved,
            "moves": Jsonb([asdict(row) for row in self.moves]),
        }


_MOVE_ROWS = sql.SQL("""
WITH moves AS (
    SELECT old_start,new_start,length,digest,decode(anchor,'hex') AS anchor
    FROM jsonb_to_recordset(%(moves)s) AS m(
        old_start bigint,new_start bigint,length bigint,digest text,anchor text
    )
)
""")


async def relocate_record_offsets(conn: AsyncConnection, prepared: PreparedSource) -> int:
    repair = prepared.batch.repair
    if repair is None:
        return 0
    coordinates = _RecordCoordinates(
        prepared.binding.binding_id,
        repair.first_unproved(prepared.watermark.epoch_start),
        repair.moves,
    )
    await _stage_repaired_witnesses(conn, coordinates, repair.recovered_facts)
    if repair.anchor == prepared.watermark.cut:
        return 0
    with_usage = await usage_schema(conn)
    await _relocate_live_record_facts(conn, coordinates, with_usage=with_usage)
    if with_usage:
        await _relocate_pending_receipts(conn, coordinates)
        await _relocate_usage_queue(conn, coordinates)
    await _relocate_identity_witnesses(conn, coordinates)
    await _retire_moved_byte_witnesses(conn, coordinates)
    await _refresh_late_checks(conn, prepared)
    anchors = await _relocate_turn_anchors(conn, prepared, coordinates)
    return anchors + await _relocate_runtime_events(conn, coordinates)


async def _stage_repaired_witnesses(
    conn: AsyncConnection,
    coordinates: _RecordCoordinates,
    aliases: tuple[tuple[str, str, int], ...],
) -> None:
    if not aliases:
        return
    keys, digests, offsets = zip(*aliases, strict=True)
    _ = await conn.execute(
        _MOVE_ROWS
        + sql.SQL("""
        INSERT INTO runtime_source_facts
            (binding_id,source_kind,fact_key,content_digest,source_offset,first_sealed_order)
        SELECT %(binding)s,'record',a.fact_key,a.digest,a.source_offset,
               coalesce(min(w.first_sealed_order),
                        nextval('public.runtime_source_facts_first_sealed_order_seq'))
        FROM unnest(%(keys)s::text[],%(digests)s::text[],%(offsets)s::bigint[])
             AS a(fact_key,digest,source_offset)
        LEFT JOIN moves m ON m.new_start=a.source_offset AND m.digest=a.digest
        LEFT JOIN runtime_source_facts w
          ON w.binding_id=%(binding)s AND w.source_kind='record'
         AND w.source_offset=coalesce(m.old_start,a.source_offset) AND w.content_digest=a.digest
         AND NOT w.retired_record_witness
        GROUP BY a.fact_key,a.digest,a.source_offset
        ON CONFLICT (binding_id,source_kind,fact_key)
        DO UPDATE SET retired_record_witness=false
        WHERE runtime_source_facts.retired_record_witness
        """),
        {
            **coordinates.parameters(),
            "keys": list(keys),
            "digests": list(digests),
            "offsets": list(offsets),
        },
    )


async def _relocate_identity_witnesses(
    conn: AsyncConnection, coordinates: _RecordCoordinates
) -> None:
    _ = await conn.execute(
        _MOVE_ROWS
        + sql.SQL("""
        UPDATE runtime_source_facts f SET source_offset=m.new_start
        FROM moves m
        WHERE f.binding_id=%(binding)s AND f.source_kind='record'
          AND f.source_offset=m.old_start AND f.content_digest=m.digest
          AND starts_with(f.fact_key,%(identity)s) AND m.old_start<>m.new_start
        """),
        {**coordinates.parameters(), "identity": IDENTITY_PREFIX},
    )


async def _retire_moved_byte_witnesses(
    conn: AsyncConnection, coordinates: _RecordCoordinates
) -> None:
    _ = await conn.execute(
        _MOVE_ROWS
        + sql.SQL("""
        UPDATE runtime_source_facts f SET retired_record_witness=true
        FROM moves m
        WHERE f.binding_id=%(binding)s AND f.source_kind='record' AND NOT f.retired_record_witness
          AND f.source_offset=m.old_start AND f.content_digest=m.digest AND m.old_start<>m.new_start
          AND (f.fact_key=f.source_offset::text OR starts_with(f.fact_key,%(bytes)s))
          AND NOT EXISTS (
              SELECT FROM moves canonical WHERE canonical.new_start=f.source_offset
                AND canonical.digest=f.content_digest
          )
        """),
        {**coordinates.parameters(), "bytes": BYTES_PREFIX},
    )


async def _relocate_pending_receipts(
    conn: AsyncConnection, coordinates: _RecordCoordinates
) -> None:
    missing = await (
        await conn.execute(
            """
            SELECT 1 FROM agent_runtime_usage_receipts
            WHERE binding_id=%s AND status='pending' AND record_start >= %s
              AND record_start <> ALL(%s::bigint[])
            LIMIT 1
            """,
            (coordinates.binding, coordinates.first_unproved, list(coordinates.rows)),
        )
    ).fetchone()
    if missing is not None:
        raise StaleSourceError("pending usage receipt has no proved opening at the recovered cut")
    _ = await conn.execute(
        _MOVE_ROWS
        + sql.SQL("""
        UPDATE agent_runtime_usage_receipts receipt SET record_start=m.new_start
        FROM moves m
        WHERE receipt.binding_id=%(binding)s AND receipt.status='pending'
          AND receipt.record_start=m.old_start AND m.old_start<>m.new_start
        """),
        coordinates.parameters(),
    )


@dataclass(frozen=True, slots=True)
class _UsageCoordinates:
    seal_id: UUID
    cut_position: int
    fact_offsets: list[int]


async def _relocate_usage_queue(conn: AsyncConnection, coordinates: _RecordCoordinates) -> None:
    available_queue = await (
        await conn.execute("SELECT to_regclass('public.runtime_record_usage_pending') IS NOT NULL")
    ).fetchone()
    if available_queue != (True,):
        return
    pending = await aquery_all(
        conn,
        _UsageCoordinates,
        """
        SELECT seal_id,cut_position,fact_offsets
        FROM runtime_record_usage_pending WHERE binding_id=%s
        """,
        (coordinates.binding,),
    )
    cuts, rows = coordinates.cuts, coordinates.rows
    for work in pending:
        cut = _mapped_coordinate(work.cut_position, cuts, coordinates.first_unproved)
        offsets = [
            _mapped_coordinate(offset, rows, coordinates.first_unproved - 1)
            for offset in work.fact_offsets
        ]
        _ = await conn.execute(
            """
            UPDATE runtime_record_usage_pending SET cut_position=%s,fact_offsets=%s
            WHERE binding_id=%s AND seal_id=%s
            """,
            (cut, offsets, coordinates.binding, work.seal_id),
        )


def _mapped_coordinate(offset: int, positions: dict[int, int], floor: int) -> int:
    if offset in positions:
        return positions[offset]
    if offset <= floor:
        return offset
    raise StaleSourceError("queued record evidence has no proved offset in the rewritten record")


_LIVE_RECORD_FACTS = """
    starts_with(f.fact_key,'timeline-pickup-input:')
    OR starts_with(f.fact_key,'timeline-reply-observation:')
    OR f.fact_key='timeline-publication-input-recorded'
"""
_PUBLICATION_BOUNDARIES = """
    f.fact_key='timeline-publication-input-required'
    OR starts_with(f.fact_key,'timeline-submitted-input:')
"""


async def _relocate_live_record_facts(
    conn: AsyncConnection, coordinates: _RecordCoordinates, *, with_usage: bool
) -> None:
    rows, cuts = coordinates.rows, coordinates.cuts
    await _relocate_fact_offsets(conn, coordinates, rows, _LIVE_RECORD_FACTS, boundary=False)
    await _relocate_fact_offsets(conn, coordinates, cuts, _PUBLICATION_BOUNDARIES, boundary=True)
    if with_usage:
        await _relocate_fact_offsets(
            conn,
            coordinates,
            rows,
            """
            starts_with(f.fact_key,'usage:') AND EXISTS (
                SELECT FROM agent_runtime_usage_receipts u
                JOIN runtime_record_bindings b
                  ON (u.agent_id,u.epoch,u.harness,u.session_id,u.generation)
                   = (b.agent_id,b.epoch,b.harness,b.session_id,b.process_generation::text)
                WHERE b.binding_id=f.binding_id AND u.record_key=f.fact_key AND u.seal_id IS NULL
            )
            """,
            boundary=False,
        )


async def _relocate_fact_offsets(
    conn: AsyncConnection,
    coordinates: _RecordCoordinates,
    positions: dict[int, int],
    predicate: LiteralString,
    *,
    boundary: bool,
) -> None:
    params = {
        "starts": list(positions),
        "ends": list(positions.values()),
        "binding": coordinates.binding,
        "floor": coordinates.first_unproved + int(boundary),
    }
    where = (
        sql.SQL(
            """
        WHERE f.binding_id=%(binding)s AND f.source_kind='record' AND f.source_offset >= %(floor)s
          AND (
        """
        )
        + sql.SQL(predicate)
        + sql.SQL(")")
    )
    missing = await (
        await conn.execute(
            sql.SQL("SELECT 1 FROM runtime_source_facts f ")
            + where
            + sql.SQL(" AND f.source_offset <> ALL(%(starts)s::bigint[]) LIMIT 1"),
            params,
        )
    ).fetchone()
    if missing is not None:
        raise StaleSourceError("live source fact has no proved offset in the rewritten record")
    _ = await conn.execute(
        sql.SQL("""
        UPDATE runtime_source_facts f SET source_offset=m.new_position
        FROM unnest(%(starts)s::bigint[],%(ends)s::bigint[]) AS m(old_position,new_position)
        """)
        + where
        + sql.SQL(" AND f.source_offset=m.old_position AND m.old_position<>m.new_position"),
        params,
    )


async def _refresh_late_checks(conn: AsyncConnection, prepared: PreparedSource) -> None:
    _ = await conn.execute(
        """
        UPDATE inbound_messages SET payload=payload || jsonb_build_object(
            %s::text,jsonb_set(payload->%s,'{cut}',to_jsonb(%s::bigint))
        )
        WHERE agent_id=%s AND status='claimed'
          AND payload->%s->>'binding'=%s
        """,
        (
            EXTERNAL_LATE_RECORD_CHECK,
            EXTERNAL_LATE_RECORD_CHECK,
            prepared.batch.cut.position,
            prepared.binding.agent_id,
            EXTERNAL_LATE_RECORD_CHECK,
            str(prepared.binding.binding_id),
        ),
    )


async def _relocate_turn_anchors(
    conn: AsyncConnection, prepared: PreparedSource, coordinates: _RecordCoordinates
) -> int:
    binding = prepared.binding
    result = await conn.execute(
        _MOVE_ROWS
        + sql.SQL("""
        , candidates AS (
            SELECT event.seq,m.new_start,EXISTS (
                SELECT FROM agent_runtime_events closed
                WHERE closed.agent_id=event.agent_id AND closed.epoch=event.epoch
                  AND closed.context_id=event.context_id AND closed.turn_id=event.turn_id
                  AND closed.kind='turn_ended'
            ) AS closed
            FROM agent_runtime_events event
            LEFT JOIN moves m ON m.old_start=(event.turn_anchor->>'record_start')::bigint
            WHERE event.agent_id=%(agent)s AND event.epoch=%(epoch)s AND event.kind='turn_opened'
              AND event.turn_anchor->>'origin'=%(origin)s
              AND (event.turn_anchor->>'record_start')::bigint >= %(floor)s
        ), changed AS (
            UPDATE agent_runtime_events event SET turn_anchor=CASE
                WHEN c.new_start IS NULL THEN event.turn_anchor - 'record_start'
                ELSE jsonb_set(event.turn_anchor,'{record_start}',to_jsonb(c.new_start))
            END
            FROM candidates c
            WHERE event.agent_id=%(agent)s AND event.seq=c.seq
              AND (c.new_start IS NOT NULL OR c.closed)
            RETURNING c.new_start IS NULL AS unavailable
        )
        SELECT EXISTS (SELECT FROM candidates WHERE new_start IS NULL AND NOT closed),
               (SELECT count(*) FROM changed WHERE unavailable)
        """),
        {
            **coordinates.parameters(),
            "agent": binding.agent_id,
            "epoch": binding.epoch,
            "origin": external_timeline_origin(binding.epoch, binding.harness, binding.session_id),
        },
    )
    if (row := await result.fetchone()) is not None:
        if row[0]:
            raise StaleSourceError(
                "active turn anchor has no proved offset in the rewritten record"
            )
        if isinstance(row[1], int):
            return row[1]
    raise ValueError("turn anchor update did not return a count")


async def _relocate_runtime_events(conn: AsyncConnection, coordinates: _RecordCoordinates) -> int:
    updated = await (
        await conn.execute(
            _MOVE_ROWS
            + sql.SQL("""
            , candidates AS (
                SELECT event.agent_id,event.seq,m.new_start,m.length,event.record_body_unavailable,
                       m.new_start IS NULL AND event.kind='reply' AND (
                           EXISTS (
                               SELECT FROM agent_runtime_effects effect
                               WHERE effect.agent_id=event.agent_id AND effect.kind='publication'
                                 AND effect.source_key=event.source_key AND effect.state<>'acked'
                           ) OR EXISTS (
                               SELECT FROM runtime_source_facts pending
                               WHERE pending.binding_id=event.binding_id AND pending.source_kind='record'
                                 AND pending.fact_key LIKE concat(
                                     'timeline-publication-pending:', encode(event.source_key,'hex'), ':%%')
                                 AND NOT EXISTS (
                                     SELECT FROM agent_runtime_effects effect
                                     WHERE effect.agent_id=event.agent_id AND effect.kind='publication'
                                       AND effect.business_key=substring(pending.fact_key from '^[^:]*:[^:]*:(.*)$')
                                 )
                           )
                       ) AS live
                FROM agent_runtime_events event
                LEFT JOIN moves m ON m.old_start=event.start_pos
                  AND m.anchor=event.anchor_digest AND event.end_pos=m.old_start+m.length
                WHERE event.binding_id=%(binding)s AND event.start_pos >= %(floor)s
            ), changed AS (
                UPDATE agent_runtime_events event
                SET start_pos=coalesce(c.new_start,event.start_pos),
                    end_pos=coalesce(c.new_start+c.length,event.end_pos),
                    record_body_unavailable=c.new_start IS NULL
                FROM candidates c WHERE (event.agent_id,event.seq)=(c.agent_id,c.seq)
                  AND NOT c.live AND (
                      c.new_start<>event.start_pos
                      OR (c.new_start IS NULL)<>c.record_body_unavailable
                  )
                RETURNING event.record_body_unavailable
            )
            SELECT EXISTS (SELECT FROM candidates WHERE live),
                   (SELECT count(*) FROM changed WHERE record_body_unavailable)
            """),
            coordinates.parameters(),
        )
    ).fetchone()
    if updated is not None:
        if updated[0]:
            raise StaleSourceError("pending publication has no proved row in the rewritten record")
        if isinstance(updated[1], int):
            return updated[1]
    raise ValueError("record locator update did not return a count")
