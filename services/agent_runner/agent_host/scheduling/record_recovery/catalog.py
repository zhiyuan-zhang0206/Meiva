# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection, sql

from agent.ownership.inbound import lock_inbound_owner
from base.db.rows import aquery_all, aquery_one
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError
from services.agent_runner.agent_host.scheduling.record_recovery.files import SourceCut
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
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
            b.state='recovering' AND e.ended_at IS NOT NULL AND e.source_end IS NOT NULL
            AND EXISTS (
                SELECT 1 FROM runtime_source_watermarks parent
                WHERE parent.binding_id=b.binding_id AND parent.source_kind='record'
                  AND parent.range_end IS NOT NULL AND parent.range_end<=e.source_end
            )
        )
    )
""")


class StaleSourceError(RuntimeError):
    pass


async def current_writer(conn: AsyncConnection, incarnation: RuntimeIncarnation) -> None:
    await lock_inbound_owner(conn, incarnation.agent_id, incarnation=incarnation)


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


async def sources_for(conn: AsyncConnection, binding_ids: list[UUID]) -> list[SourceWatermark]:
    return await aquery_all(
        conn,
        SourceWatermark,
        """
        SELECT binding_id,source_kind,source_identity,locator,record_revision,epoch_start,
               legacy_settled_cut,handoff_end,range_end,complete_position,ordinal,anchor_digest,
               pending_refs,settled_keys,seal_id,observation,start_anchor_digest,
               handoff_anchor_digest,end_anchor_digest
        FROM runtime_source_watermarks
        WHERE binding_id=ANY(%s) ORDER BY source_kind DESC
        """,
        (binding_ids,),
    )


def _check_record_extent(
    main: SourceRegistration,
    *,
    source_start: int | None,
    source_end: int | None,
    ended: bool,
    prior_range_end: int | None,
) -> None:
    min_start = source_start
    if min_start is not None and prior_range_end is not None and prior_range_end < min_start:
        min_start = prior_range_end
    if min_start is not None and main.start.position < min_start:
        raise StaleSourceError("record range does not match its epoch extent")
    if ended and (source_end is None or main.range_end != source_end):
        raise StaleSourceError("record range does not match its epoch extent")
    if not ended and main.range_end is not None:
        raise StaleSourceError("record range does not match its epoch extent")


async def validate_epoch(
    conn: AsyncConnection,
    spec: BindingSpec,
    main: SourceRegistration | None,
    *,
    prior_range_end: int | None = None,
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
    ended = epoch[4] is not None
    if main is not None:
        _check_record_extent(
            main,
            source_start=epoch[2] if isinstance(epoch[2], int) else None,
            source_end=epoch[3] if isinstance(epoch[3], int) else None,
            ended=ended,
            prior_range_end=prior_range_end,
        )
    return not ended


@dataclass(frozen=True)
class PriorRange:
    record_revision: str
    range_end: int | None
    end_anchor_digest: str | None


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
            SELECT s.record_revision,s.range_end,s.end_anchor_digest
            FROM runtime_source_watermarks s JOIN runtime_record_bindings b USING (binding_id)
            WHERE s.source_kind='record' AND b.agent_id=%s AND b.machine=%s
              AND b.state<>'compatibility_read_only'
              AND (s.source_identity=%s OR s.locator=%s)
            ORDER BY s.range_end DESC NULLS FIRST LIMIT 1
            """,
            (agent_id, machine, identity, locator),
        )
    return await aquery_one(
        conn,
        PriorRange,
        """
        SELECT s.record_revision,s.range_end,s.end_anchor_digest
        FROM runtime_source_watermarks s JOIN runtime_record_bindings b USING (binding_id)
        WHERE s.source_kind='record' AND b.agent_id=%s AND b.machine=%s
          AND b.state<>'compatibility_read_only'
          AND (s.source_identity=%s OR s.locator=%s) AND b.binding_id<>%s
        ORDER BY s.range_end DESC NULLS FIRST LIMIT 1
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


async def publish_binding(conn: AsyncConnection, spec: BindingSpec, state: str) -> bool:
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
    conn: AsyncConnection, binding_id: UUID, sources: tuple[SourceRegistration, ...]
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
          AND (e.ended_at IS NULL OR (e.source_end IS NOT NULL AND %s<=e.source_end))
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


async def close_unlocatable_range(
    conn: AsyncConnection, spec: BindingSpec, *, observation: str
) -> None:
    state = await conn.execute(
        """
        UPDATE runtime_record_bindings b
        SET state='compatibility_read_only', interest=FALSE, revision=b.revision+1
        FROM agent_harness_epochs e
        WHERE b.binding_id=%s AND b.agent_id=%s AND b.epoch=%s AND b.machine=%s
          AND b.state='active' AND b.harness=%s
          AND b.process_generation=%s AND b.placement_revision=%s
          AND e.agent_id=b.agent_id AND e.seq=b.epoch AND e.ended_at IS NOT NULL
        """,
        (
            spec.binding_id,
            spec.agent_id,
            spec.epoch,
            spec.machine,
            spec.harness,
            spec.process_generation,
            spec.placement_revision,
        ),
    )
    if state.rowcount != 1:
        raise StaleSourceError("record binding changed before unlocatable closure")
    _ = await conn.execute(
        """
        UPDATE runtime_source_watermarks
        SET range_end=GREATEST(complete_position, handoff_end),
            end_anchor_digest=CASE
                WHEN complete_position >= handoff_end THEN anchor_digest
                ELSE handoff_anchor_digest
            END,
            observation=%s
        WHERE binding_id=%s AND source_kind='record' AND range_end IS NULL
        """,
        (observation, spec.binding_id),
    )
