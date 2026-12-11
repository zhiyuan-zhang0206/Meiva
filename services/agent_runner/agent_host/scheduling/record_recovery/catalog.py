# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from psycopg import AsyncConnection, sql

from agent.ownership.inbound import lock_inbound_owner
from base.agents.messages.inbound import EXTERNAL_TIMELINE_PENDING
from base.db.protocols import AsyncConnectionLike
from base.db.rows import IdRow, aquery_all, aquery_one
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.deploy.schema.forward_markers import RUNTIME_TIMELINE_INDEX
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    BYTES_PREFIX,
    IDENTITY_PREFIX,
    RowWitness,
    SourceCut,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    BindingSpec,
    RecoveryBinding,
    SourceRegistration,
    SourceWatermark,
)

type WriterGuard = Callable[[AsyncConnection, RuntimeIncarnation], Awaitable[None]]

_MARKER = "20261129T225515_runtime-record-bindings"
_RECOVERABLE = ("active", "recovering")

RECOVERABLE_EPOCH_SCOPE = sql.SQL("""
    b.harness=e.harness AND (e.session_id IS NULL OR b.session_id=e.session_id)
    AND (
        (b.state='active' AND e.ended_at IS NULL)
        OR (
            b.state='recovering' AND e.ended_at IS NOT NULL AND EXISTS (
                SELECT 1 FROM runtime_source_watermarks parent
                WHERE parent.binding_id=b.binding_id AND parent.source_kind='record'
                  AND parent.range_end=e.source_end
            )
        )
    )
""")


class StaleSourceError(RuntimeError):
    pass


async def current_writer(conn: AsyncConnection, incarnation: RuntimeIncarnation) -> None:
    await lock_inbound_owner(conn, incarnation.agent_id, incarnation=incarnation, stacklevel=3)


async def require_writer(
    conn: AsyncConnection,
    incarnation: RuntimeIncarnation,
    machine: str,
    guard: WriterGuard,
) -> None:
    await guard(conn, incarnation)
    owner = await (
        await conn.execute(
            "SELECT machine, status FROM agents_meta WHERE id=%s", (incarnation.agent_id,)
        )
    ).fetchone()
    if owner is None or owner[0] != machine or owner[1] not in ("running", "idling"):
        raise StaleIncarnationError("the record writer is no longer current on this machine")


async def available(conn: AsyncConnection) -> bool:
    result = await (
        await conn.execute("SELECT 1 FROM schema_migrations WHERE name=%s", (_MARKER,))
    ).fetchone()
    return result is not None


async def timeline_streams_available(conn: AsyncConnection) -> bool:
    result = await (
        await conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name=%s", (RUNTIME_TIMELINE_INDEX,)
        )
    ).fetchone()
    return result is not None


async def due_bindings(
    pool: AsyncConnectionSource,
    machine: str,
    limit: int,
    interval_s: float,
) -> list[RecoveryBinding]:
    async with async_write_transaction(pool) as conn:
        if not await available(conn):
            return []
        return await aquery_all(
            conn,
            RecoveryBinding,
            sql.SQL("""
            WITH due AS (
                SELECT b.binding_id
                FROM runtime_record_bindings b JOIN agents_meta m ON m.id=b.agent_id
                JOIN agent_harness_epochs e ON e.agent_id=b.agent_id AND e.seq=b.epoch
                WHERE b.machine=%s AND b.interest AND b.next_check_at <= statement_timestamp()
                  AND m.machine=b.machine AND m.status IN ('idling','running')
                  AND {epoch_scope}
                ORDER BY b.next_check_at, b.binding_id LIMIT %s FOR UPDATE OF b SKIP LOCKED
            )
            UPDATE runtime_record_bindings b
            SET next_check_at=statement_timestamp() + %s * interval '1 second'
            FROM due WHERE b.binding_id=due.binding_id
            RETURNING b.binding_id,b.agent_id,b.epoch,b.session_id,b.harness,b.machine,
                      b.placement_revision,b.process_generation,b.revision,b.state
            """).format(epoch_scope=RECOVERABLE_EPOCH_SCOPE),
            (machine, limit, interval_s),
        )


async def bindings_for(conn: AsyncConnection, agent_id: int, machine: str) -> list[RecoveryBinding]:
    return await aquery_all(
        conn,
        RecoveryBinding,
        sql.SQL("""
        SELECT b.binding_id,b.agent_id,b.epoch,b.session_id,b.harness,b.machine,
               b.placement_revision,b.process_generation,b.revision,b.state
        FROM runtime_record_bindings b JOIN agents_meta m ON m.id=b.agent_id
        JOIN agent_harness_epochs e ON e.agent_id=b.agent_id AND e.seq=b.epoch
        WHERE b.agent_id=%s AND b.machine=%s AND m.machine=b.machine AND b.interest
          AND {epoch_scope}
        ORDER BY b.epoch, b.binding_id
        """).format(epoch_scope=RECOVERABLE_EPOCH_SCOPE),
        (agent_id, machine),
    )


SOURCE_WATERMARK_COLUMNS = sql.SQL("""
    w.binding_id,w.source_kind,w.source_identity,w.locator,w.record_revision,w.epoch_start,
    w.legacy_settled_cut,w.handoff_end,w.range_end,w.complete_position,w.ordinal,w.anchor_digest,
    w.pending_refs,w.settled_keys,w.seal_id,w.observation,w.start_anchor_digest,
    w.handoff_anchor_digest,w.end_anchor_digest
""")


async def sources_for(conn: AsyncConnection, binding_ids: list[UUID]) -> list[SourceWatermark]:
    return await aquery_all(
        conn,
        SourceWatermark,
        sql.SQL("""
            SELECT {}
            FROM runtime_source_watermarks w
            WHERE w.binding_id=ANY(%s) ORDER BY w.source_kind DESC
        """).format(SOURCE_WATERMARK_COLUMNS),
        (binding_ids,),
    )


async def row_witnesses(conn: AsyncConnection, source: SourceWatermark) -> list[RowWitness]:
    return await aquery_all(
        conn,
        RowWitness,
        """
        SELECT fact_key, content_digest, source_offset
        FROM runtime_source_facts
        WHERE binding_id=%s AND source_kind='record' AND NOT retired_record_witness
          AND source_offset >= %s
          AND (fact_key=source_offset::text OR starts_with(fact_key,%s)
               OR starts_with(fact_key,%s))
        ORDER BY source_offset
        """,
        (
            source.binding_id,
            source.epoch_start,
            IDENTITY_PREFIX,
            BYTES_PREFIX,
        ),
    )


async def validate_epoch(
    conn: AsyncConnection, spec: BindingSpec, main: SourceRegistration | None
) -> bool:
    epoch = await (
        await conn.execute(
            "SELECT harness,session_id,source_start,source_end,ended_at "
            "FROM agent_harness_epochs WHERE agent_id=%s AND seq=%s",
            (spec.agent_id, spec.epoch),
        )
    ).fetchone()
    if epoch is None or epoch[0] != spec.harness or epoch[1] not in (None, spec.session_id):
        raise StaleSourceError("binding does not match its harness epoch")
    if main is not None and (
        (epoch[2] is not None and main.start.position < epoch[2])
        or (epoch[4] is not None and (epoch[3] is None or main.range_end != epoch[3]))
        or (epoch[4] is None and main.range_end is not None)
    ):
        raise StaleSourceError("record range does not match its epoch extent")
    return epoch[4] is None


@dataclass(frozen=True)
class PriorRange:
    binding_id: UUID
    epoch: int
    state: str
    record_revision: str
    range_end: int | None
    end_anchor_digest: str | None
    complete_position: int
    handoff_end: int
    anchor_digest: str
    handoff_anchor_digest: str
    epoch_ended: bool

    @property
    def effective_end(self) -> int:
        if self.range_end is not None:
            return self.range_end
        return max(self.complete_position, self.handoff_end)

    @property
    def effective_end_anchor(self) -> str:
        if self.range_end is not None and self.end_anchor_digest is not None:
            return self.end_anchor_digest
        return (
            self.anchor_digest
            if self.complete_position >= self.handoff_end
            else self.handoff_anchor_digest
        )


async def prior_range(
    conn: AsyncConnection,
    agent_id: int,
    machine: str,
    identity: str,
    locator: str,
    *,
    exclude_binding_id: UUID | None = None,
) -> PriorRange | None:
    if exclude_binding_id is None:
        return await aquery_one(
            conn,
            PriorRange,
            """
            SELECT b.binding_id, b.epoch, b.state, s.record_revision, s.range_end,
                   s.end_anchor_digest, s.complete_position, s.handoff_end,
                   s.anchor_digest, s.handoff_anchor_digest,
                   e.ended_at IS NOT NULL AS epoch_ended
            FROM runtime_source_watermarks s
            JOIN runtime_record_bindings b USING (binding_id)
            JOIN agent_harness_epochs e ON (e.agent_id, e.seq) = (b.agent_id, b.epoch)
            WHERE s.source_kind='record' AND b.agent_id=%s AND b.machine=%s
              AND (s.source_identity=%s OR s.locator=%s)
            ORDER BY s.range_end DESC NULLS FIRST, b.epoch DESC LIMIT 1
            """,
            (agent_id, machine, identity, locator),
        )
    return await aquery_one(
        conn,
        PriorRange,
        """
        SELECT b.binding_id, b.epoch, b.state, s.record_revision, s.range_end,
               s.end_anchor_digest, s.complete_position, s.handoff_end,
               s.anchor_digest, s.handoff_anchor_digest,
               e.ended_at IS NOT NULL AS epoch_ended
        FROM runtime_source_watermarks s
        JOIN runtime_record_bindings b USING (binding_id)
        JOIN agent_harness_epochs e ON (e.agent_id, e.seq) = (b.agent_id, b.epoch)
        WHERE s.source_kind='record' AND b.agent_id=%s AND b.machine=%s
          AND (s.source_identity=%s OR s.locator=%s) AND b.binding_id<>%s
        ORDER BY s.range_end DESC NULLS FIRST, b.epoch DESC LIMIT 1
        """,
        (agent_id, machine, identity, locator, exclude_binding_id),
    )


async def require_separate_range(
    conn: AsyncConnection, spec: BindingSpec, main: SourceRegistration
) -> None:
    prior = await prior_range(
        conn,
        spec.agent_id,
        spec.machine,
        main.identity,
        str(main.path),
        exclude_binding_id=spec.binding_id,
    )
    if prior is None:
        return
    end = prior.range_end
    if prior.record_revision != main.revision or end is None or end > main.start.position:
        raise StaleSourceError("record recovery needs a disjoint, verified source range")
    proof = main.start if end == main.start.position else main.prior_end
    if proof is None or (end, prior.end_anchor_digest) != (proof.position, proof.anchor_digest):
        raise StaleSourceError(
            "old prefix must be verified before opening the next source interval"
        )


@dataclass(frozen=True, slots=True)
class SealedPriorWatermark:
    binding_id: UUID
    epoch: int
    harness: str
    source_kind: str
    locator: str
    range_end: int
    epoch_source_end: int | None
    pending_refs: list[str]


@dataclass(frozen=True, slots=True)
class SkippedUnboundEpoch:
    seq: int
    harness: str
    source_start: int | None
    source_end: int | None


@dataclass(frozen=True, slots=True)
class PriorSealSummary:
    sealed: tuple[SealedPriorWatermark, ...]
    skipped_unbound: tuple[SkippedUnboundEpoch, ...]
    cleared_inbound_ids: tuple[int, ...]


def _pending_inbound_ids(pending_refs: list[str]) -> list[int]:
    ids: list[int] = []
    for ref in pending_refs:
        fields = ref.split(":", 3)
        if len(fields) == 4 and fields[0] == "ledger" and fields[3].startswith("sent:inbound-"):
            raw = fields[3].removeprefix("sent:inbound-").split("-", 1)[0].partition(":")[0]
            if raw.isascii() and raw.isdecimal():
                ids.append(int(raw))
    return list(dict.fromkeys(ids))


@dataclass(frozen=True)
class _PendingRefs:
    pending_refs: list[str]


_PENDING_FILTER = sql.SQL("""
    agent_id=%s AND status='done' AND payload ? %s
    AND ((payload->>'external_attempt_epoch')::int < %s OR id = ANY(%s))
""")


async def prior_inbound_ids(
    conn: AsyncConnection,
    agent_id: int,
    machine: str,
    current_epoch: int,
) -> tuple[int, ...]:
    rows = await aquery_all(
        conn,
        _PendingRefs,
        """
        SELECT w.pending_refs FROM runtime_record_bindings b
        JOIN runtime_source_watermarks w USING (binding_id)
        WHERE b.agent_id=%s AND b.machine=%s AND b.epoch<%s AND b.state='active'
          AND w.range_end IS NULL
        """,
        (agent_id, machine, current_epoch),
    )
    if not rows:
        return ()
    ids = _pending_inbound_ids([ref for row in rows for ref in row.pending_refs])
    eligible = await aquery_all(
        conn,
        IdRow,
        sql.SQL("SELECT id FROM inbound_messages WHERE {} ORDER BY id").format(_PENDING_FILTER),
        (agent_id, EXTERNAL_TIMELINE_PENDING, current_epoch, ids),
    )
    return tuple(row.id for row in eligible)


async def seal_open_prior_bindings(
    conn: AsyncConnection,
    agent_id: int,
    machine: str,
    current_epoch: int,
    *,
    reviewed_ids: tuple[int, ...] | None = None,
) -> PriorSealSummary:
    if (
        reviewed_ids is not None
        and await prior_inbound_ids(conn, agent_id, machine, current_epoch) != reviewed_ids
    ):
        raise StaleSourceError("the reviewed set of inbound rows changed")
    _ = await conn.execute(
        """
        UPDATE runtime_record_bindings b
        SET state='compatibility_read_only', interest=FALSE, revision=b.revision+1
        WHERE b.agent_id=%s AND b.machine=%s AND b.epoch<%s AND b.state='launch_pending'
        """,
        (agent_id, machine, current_epoch),
    )
    sealed = await aquery_all(
        conn,
        SealedPriorWatermark,
        """
        WITH closed AS (
            UPDATE runtime_record_bindings b
            SET state='sealed', interest=FALSE, revision=b.revision+1
            WHERE b.agent_id=%s AND b.machine=%s AND b.epoch<%s AND b.state='active'
            RETURNING b.binding_id, b.agent_id, b.epoch, b.harness
        ),
        truncated AS (
            UPDATE runtime_source_watermarks w
            SET range_end=GREATEST(w.complete_position, w.handoff_end),
                end_anchor_digest=CASE
                    WHEN w.complete_position >= w.handoff_end THEN w.anchor_digest
                    ELSE w.handoff_anchor_digest
                END
            FROM closed c
            WHERE w.binding_id=c.binding_id AND w.range_end IS NULL
            RETURNING c.binding_id, c.agent_id, c.epoch, c.harness,
                      w.source_kind, w.locator, w.range_end, w.pending_refs
        )
        SELECT t.binding_id, t.epoch, t.harness, t.source_kind, t.locator,
               t.range_end, e.source_end AS epoch_source_end, t.pending_refs
        FROM truncated t
        LEFT JOIN agent_harness_epochs e ON (e.agent_id, e.seq) = (t.agent_id, t.epoch)
        ORDER BY t.epoch, t.source_kind
        """,
        (agent_id, machine, current_epoch),
    )
    skipped_unbound = await aquery_all(
        conn,
        SkippedUnboundEpoch,
        """
        SELECT e.seq, e.harness, e.source_start, e.source_end
        FROM agent_harness_epochs e
        WHERE e.agent_id=%s AND e.seq<%s AND e.ended_at IS NOT NULL AND e.harness<>'meiva'
          AND (e.session_id IS NOT NULL OR e.source_end IS NOT NULL)
          AND e.seq > COALESCE(
              (
                  SELECT MAX(b_prev.epoch)
                  FROM runtime_record_bindings b_prev
                  WHERE b_prev.agent_id=e.agent_id AND b_prev.epoch<%s
              ),
              -1
          )
          AND NOT EXISTS (
              SELECT 1 FROM runtime_record_bindings b_cur
              WHERE b_cur.agent_id=e.agent_id AND b_cur.epoch=%s
          )
          AND NOT EXISTS (
              SELECT 1 FROM runtime_record_bindings b
              WHERE b.agent_id=e.agent_id AND b.epoch=e.seq
          )
        ORDER BY e.seq
        """,
        (agent_id, current_epoch, current_epoch, current_epoch),
    )
    cleared_ids: list[int] = []
    if sealed:
        inbound_ids = _pending_inbound_ids([ref for row in sealed for ref in row.pending_refs])
        limit_clause = sql.SQL(" AND id=ANY(%s)") if reviewed_ids is not None else sql.SQL("")
        params: tuple[object, ...] = (
            EXTERNAL_TIMELINE_PENDING,
            agent_id,
            EXTERNAL_TIMELINE_PENDING,
            current_epoch,
            inbound_ids,
        )
        if reviewed_ids is not None:
            params = (*params, list(reviewed_ids))
        cleared_rows = await aquery_all(
            conn,
            IdRow,
            sql.SQL(
                "UPDATE inbound_messages SET payload=payload-%s WHERE {}{} RETURNING id"
            ).format(_PENDING_FILTER, limit_clause),
            params,
        )
        cleared_ids = sorted(row.id for row in cleared_rows)
    if reviewed_ids is not None and tuple(cleared_ids) != reviewed_ids:
        raise StaleSourceError("the reviewed inbound rows changed before they could be cleared")
    return PriorSealSummary(tuple(sealed), tuple(skipped_unbound), tuple(cleared_ids))


def log_prior_seal_summary(agent_id: int, current_epoch: int, summary: PriorSealSummary) -> None:
    for item in summary.sealed:
        if item.source_kind != RECORD:
            continue
        file_end: int | None = None
        try:
            file_end = Path(item.locator).stat().st_size
        except OSError:
            file_end = item.epoch_source_end
        tail_end = max(
            val for val in (item.range_end, item.epoch_source_end, file_end) if val is not None
        )
        if tail_end > item.range_end:
            logger.warning(
                "sealed prior binding {} for agent {} epoch {} ({}): "
                "truncated record at {} with unprocessed byte range [{}, {}) "
                "(epoch source_end={})",
                item.binding_id,
                agent_id,
                item.epoch,
                item.harness,
                item.range_end,
                item.range_end,
                tail_end,
                item.epoch_source_end,
            )
    if summary.cleared_inbound_ids:
        logger.info(
            "cleared external_timeline_pending for agent {} before epoch {} on inbound_messages {}",
            agent_id,
            current_epoch,
            list(summary.cleared_inbound_ids),
        )
    if summary.skipped_unbound:
        skipped_desc = [
            f"epoch={ep.seq}({ep.harness}, [{ep.source_start}, {ep.source_end}))"
            for ep in summary.skipped_unbound
        ]
        logger.info(
            "agent {} epoch {} binding registration skipped ended unbound epochs: {}",
            agent_id,
            current_epoch,
            ", ".join(skipped_desc),
        )


async def publish_binding(
    conn: AsyncConnection | AsyncConnectionLike, spec: BindingSpec, state: str
) -> bool:
    result = await conn.execute(
        """
        INSERT INTO runtime_record_bindings
            (binding_id,agent_id,epoch,session_id,harness,machine,placement_revision,
             process_generation,state,clone_floor_ref,interest,next_check_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,statement_timestamp())
        ON CONFLICT (binding_id) DO UPDATE
        SET session_id=EXCLUDED.session_id,state=EXCLUDED.state,interest=EXCLUDED.interest,
            revision=runtime_record_bindings.revision+1
        WHERE runtime_record_bindings.state IN ('launch_pending','compatibility_read_only')
          AND runtime_record_bindings.agent_id=EXCLUDED.agent_id
          AND runtime_record_bindings.machine=EXCLUDED.machine
          AND runtime_record_bindings.epoch=EXCLUDED.epoch
          AND runtime_record_bindings.harness=EXCLUDED.harness
          AND runtime_record_bindings.placement_revision=EXCLUDED.placement_revision
          AND runtime_record_bindings.process_generation=EXCLUDED.process_generation
          AND runtime_record_bindings.clone_floor_ref IS NOT DISTINCT FROM EXCLUDED.clone_floor_ref
          AND (runtime_record_bindings.session_id IS NULL
               OR runtime_record_bindings.session_id=EXCLUDED.session_id)
        """,
        (
            spec.binding_id,
            spec.agent_id,
            spec.epoch,
            spec.session_id,
            spec.harness,
            spec.machine,
            spec.placement_revision,
            spec.process_generation,
            state,
            spec.clone_floor_ref,
            state in _RECOVERABLE,
        ),
    )
    return result.rowcount == 1


async def insert_sources(
    conn: AsyncConnection | AsyncConnectionLike,
    binding_id: UUID,
    sources: tuple[SourceRegistration, ...],
) -> None:
    for source in sources:
        _ = await conn.execute(
            """
            INSERT INTO runtime_source_watermarks
                (binding_id,source_kind,source_identity,locator,record_revision,epoch_start,
                 legacy_settled_cut,handoff_end,range_end,complete_position,ordinal,anchor_digest,
                 pending_refs,settled_keys,start_anchor_digest,handoff_anchor_digest,end_anchor_digest)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                binding_id,
                source.kind,
                source.identity,
                str(source.path),
                source.revision,
                source.start.position,
                source.settled.position,
                source.handoff.position,
                source.range_end,
                source.settled.position,
                source.settled.ordinal,
                source.settled.anchor_digest,
                list(source.pending_refs),
                list(source.settled_keys),
                source.start.anchor_digest,
                source.handoff.anchor_digest,
                source.handoff.anchor_digest if source.range_end is not None else None,
            ),
        )


async def close_range(conn: AsyncConnection, spec: BindingSpec, end: SourceCut) -> None:
    state = await conn.execute(
        """
        UPDATE runtime_record_bindings b SET state='recovering',revision=b.revision+1
        FROM agent_harness_epochs e
        WHERE b.binding_id=%s AND b.agent_id=%s AND b.epoch=%s AND b.machine=%s
          AND b.state='active' AND b.session_id=%s AND b.harness=%s
          AND b.process_generation=%s AND b.placement_revision=%s
          AND e.agent_id=b.agent_id AND e.seq=b.epoch AND e.harness=b.harness
          AND (e.session_id IS NULL OR e.session_id=b.session_id)
          AND (e.ended_at IS NULL OR e.source_end=%s)
        """,
        (
            spec.binding_id,
            spec.agent_id,
            spec.epoch,
            spec.machine,
            spec.session_id,
            spec.harness,
            spec.process_generation,
            spec.placement_revision,
            end.position,
        ),
    )
    if state.rowcount != 1:
        raise StaleSourceError("record closure no longer matches its binding and epoch extent")
    cut = await conn.execute(
        """
        UPDATE runtime_source_watermarks SET range_end=%s,end_anchor_digest=%s
        WHERE binding_id=%s AND source_kind='record' AND range_end IS NULL
          AND complete_position<=%s AND handoff_end<=%s
        """,
        (end.position, end.anchor_digest, spec.binding_id, end.position, end.position),
    )
    if cut.rowcount != 1:
        raise StaleSourceError("record closure crossed a committed source cut")
