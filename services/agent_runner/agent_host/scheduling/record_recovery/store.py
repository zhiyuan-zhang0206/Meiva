# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

import asyncio
from collections.abc import Awaitable, Callable
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from psycopg import AsyncConnection, sql

from base.agents.runtime_events.model import SealBatch
from base.agents.runtime_events.pending_publication import (
    warn_reply_digest_mismatches,
    warn_unattributed_publications,
)
from base.agents.runtime_events.store import append_usage_effects
from base.agents.runtime_events.timing import ObservationLedger
from base.agents.runtime_events.usage import seal_external_receipts, usage_schema
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.runtime_timeline import SealTimeline
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    RECOVERABLE_EPOCH_SCOPE,
    PriorSealSummary,
    WriterGuard,
    available,
    close_range,
    current_writer,
    insert_sources,
    publish_binding,
    require_separate_range,
    require_writer,
    seal_open_prior_bindings,
    sources_for,
    validate_epoch,
)
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    StaleSourceError as StaleSourceError,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    SourceCandidate,
    SourceCut,
)
from services.agent_runner.agent_host.scheduling.record_recovery.ledger import reconcile_ledger
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    TIMING,
    BindingSpec,
    PreparedSource,
    SourceRegistration,
    SourceWatermark,
    TimelinePending,
    TimelineSeal,
)
from services.agent_runner.agent_host.scheduling.record_recovery.usage_records import (
    stage_usage_witnesses,
)

type HandoffVerifier = Callable[
    [AsyncConnection, BindingSpec, tuple[SourceRegistration, ...]], Awaitable[bool]
]


type Reducer = Callable[
    [AsyncConnection, PreparedSource, tuple[SourceCandidate, ...]], Awaitable[tuple[str, ...]]
]


type ProduceTimeline = Callable[
    [AsyncConnection, RuntimeIncarnation, PreparedSource], Awaitable[TimelineSeal]
]
type PublishHead = Callable[[int, int], Awaitable[None]]


class RecordStore:
    def __init__(
        self,
        pool: AsyncConnectionSource,
        *,
        writer_guard: WriterGuard = current_writer,
        timeline: SealTimeline | None = None,
        produce_timeline: ProduceTimeline | None = None,
        observations: ObservationLedger | None = None,
        publish_head: PublishHead | None = None,
    ) -> None:
        self.pool = pool
        self._guard = writer_guard
        self._timeline = timeline
        self._produce_timeline = produce_timeline
        self._observations = observations
        self._publish_head = publish_head

    async def register(
        self,
        incarnation: RuntimeIncarnation,
        spec: BindingSpec,
        *,
        sources: tuple[SourceRegistration, ...] = (),
        writer_closed: bool,
        verify_handoff: HandoffVerifier | None = None,
        seal_open_prior: bool = False,
    ) -> bool:
        _ = incarnation.require_agent(spec.agent_id)
        active_sources = _approved_sources(spec, sources, writer_closed=writer_closed)
        prior_summary: PriorSealSummary | None = None
        registered = False
        async with async_write_transaction(self.pool) as conn:
            if not await available(conn):
                return False
            await require_writer(conn, incarnation, spec.machine, self._guard)
            if (
                active_sources
                and verify_handoff is not None
                and not await verify_handoff(conn, spec, active_sources)
            ):
                active_sources = ()
            main = next((source for source in active_sources if source.kind == RECORD), None)
            current = await validate_epoch(conn, spec, main)
            if seal_open_prior:
                prior_summary = await seal_open_prior_bindings(
                    conn, spec.agent_id, spec.machine, spec.epoch
                )
            if main is not None:
                await require_separate_range(conn, spec, main)
            state = _binding_state(spec, current=current, proved=main is not None)
            if await publish_binding(conn, spec, state):
                await insert_sources(conn, spec.binding_id, active_sources)
                registered = True
            else:
                registered = await _registered(conn, spec, state, active_sources)
        if prior_summary is not None:
            await asyncio.to_thread(
                _log_prior_seal_summary, spec.agent_id, spec.epoch, prior_summary
            )
        return registered

    async def retire_ended_launch(
        self,
        incarnation: RuntimeIncarnation,
        spec: BindingSpec,
    ) -> None:
        _ = incarnation.require_agent(spec.agent_id)
        async with async_write_transaction(self.pool) as conn:
            if not await available(conn):
                return
            await require_writer(conn, incarnation, spec.machine, self._guard)
            _ = await conn.execute(
                """
                UPDATE runtime_record_bindings b
                SET state='compatibility_read_only', interest=FALSE, revision=b.revision+1
                FROM agent_harness_epochs e
                WHERE b.binding_id=%s AND b.agent_id=%s AND b.epoch=%s AND b.machine=%s
                  AND b.state='launch_pending' AND e.agent_id=b.agent_id AND e.seq=b.epoch
                  AND e.ended_at IS NOT NULL
                """,
                (spec.binding_id, spec.agent_id, spec.epoch, spec.machine),
            )

    async def identify_launch(
        self,
        incarnation: RuntimeIncarnation,
        spec: BindingSpec,
    ) -> None:
        _ = incarnation.require_agent(spec.agent_id)
        if spec.session_id is None:
            raise ValueError("a launch identity requires the first provider session")
        async with async_write_transaction(self.pool) as conn:
            await require_writer(conn, incarnation, spec.machine, self._guard)
            if not await validate_epoch(conn, spec, None):
                raise StaleSourceError("the launch epoch ended before provider identification")
            result = await conn.execute(
                """
                UPDATE runtime_record_bindings
                SET session_id=%s,revision=revision+1
                WHERE binding_id=%s AND agent_id=%s AND epoch=%s AND machine=%s
                  AND harness=%s AND placement_revision=%s AND process_generation=%s
                  AND state='launch_pending' AND session_id IS NULL
                """,
                (
                    spec.session_id,
                    spec.binding_id,
                    spec.agent_id,
                    spec.epoch,
                    spec.machine,
                    spec.harness,
                    spec.placement_revision,
                    spec.process_generation,
                ),
            )
            if result.rowcount != 1:
                raise StaleSourceError("launch identity changed before confirmation")

    async def close(
        self,
        incarnation: RuntimeIncarnation,
        spec: BindingSpec,
        ends: dict[str, SourceCut],
    ) -> None:
        _ = incarnation.require_agent(spec.agent_id)
        if set(ends) != {RECORD}:
            raise ValueError("closure needs the verified parent record cut")
        async with async_write_transaction(self.pool) as conn:
            if await available(conn):
                await require_writer(conn, incarnation, spec.machine, self._guard)
                await close_range(conn, spec, ends[RECORD])

    async def seal(
        self,
        incarnation: RuntimeIncarnation,
        prepared: PreparedSource,
        seal_id: UUID,
        *,
        reduce: Reducer,
        timeline_batch: SealBatch | None = None,
    ) -> bool:
        binding = prepared.binding
        _ = incarnation.require_agent(binding.agent_id)
        async with async_write_transaction(self.pool) as conn:
            if not await available(conn):
                return False
            await require_writer(conn, incarnation, binding.machine, self._guard)
            check = prepared.batch.checkpoint
            if check is not None and not check.complete:
                await _require_current(conn, prepared)
                await _persist_prefix_check(conn, prepared)
                return False
            digest = _timeline_digest(prepared, timeline_batch)
            if await _already_sealed(conn, prepared, seal_id, digest):
                return False
            await _require_current(conn, prepared)
            ledger_pending = await reconcile_ledger(conn, prepared)
            fresh = await _stage_facts(conn, prepared)
            pending = await reduce(conn, prepared, fresh)
            timeline = await self._append_timeline(conn, incarnation, prepared, timeline_batch)
            await self._seal_usage(conn, prepared, seal_id)
            if timeline.pending is not None:
                pending = tuple(ref for ref in pending if not TimelinePending.is_ref(ref))
                pending = (*pending, *timeline.pending)
            await _advance(conn, prepared, seal_id, digest, (*ledger_pending, *pending))
        if self._observations is not None:
            self._observations.note_file_timings(dict(timeline.file_derived))
            self._observations.acknowledge(timeline.matched)
        warn_reply_digest_mismatches(incarnation.agent_id, timeline.digest_mismatches)
        warn_unattributed_publications(
            incarnation.agent_id, timeline.unresolved_publications, reason="missing_evidence"
        )
        if timeline.untimed_rows:
            logger.info(
                "Record seal had {} runtime rows with unknown times",
                timeline.untimed_rows,
                event="runtime_timeline_untimed_record_rows",
                agent_id=incarnation.agent_id,
                harness=binding.harness,
                count=timeline.untimed_rows,
            )
        if timeline.head is not None and self._publish_head is not None:
            await self._publish_head(incarnation.agent_id, timeline.head)
        return True

    async def _seal_usage(
        self, conn: AsyncConnection, source: PreparedSource, seal_id: UUID
    ) -> None:
        if (
            source.watermark.source_kind != RECORD
            or source.batch.stamp is None
            or not await usage_schema(conn)
        ):
            return
        await stage_usage_witnesses(conn, source)
        effects = await seal_external_receipts(
            conn, source.binding.binding_id, seal_id, source.batch.cut.position
        )
        await append_usage_effects(conn, source.binding.agent_id, effects)

    async def _append_timeline(
        self,
        conn: AsyncConnection,
        incarnation: RuntimeIncarnation,
        prepared: PreparedSource,
        batch: SealBatch | None,
    ) -> TimelineSeal:
        if batch is not None:
            if self._timeline is None or batch.epoch != prepared.binding.epoch:
                raise ValueError("Timeline batch needs the corresponding source seal port")
            return TimelineSeal(head=await self._timeline(conn, incarnation, batch))
        if self._produce_timeline is None:
            return TimelineSeal()
        return await self._produce_timeline(conn, incarnation, prepared)


def _log_prior_seal_summary(agent_id: int, current_epoch: int, summary: PriorSealSummary) -> None:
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


def _timeline_digest(prepared: PreparedSource, batch: SealBatch | None) -> str:
    digest = _batch_digest(prepared)
    if batch is None:
        return digest
    if prepared.watermark.source_kind != RECORD or any(
        event.binding_id not in (None, prepared.binding.binding_id)
        or (event.end_pos is not None and event.end_pos > prepared.batch.cut.position)
        for event in batch.events
    ):
        raise ValueError("Timeline events must belong to the sealed parent record")
    return sha256(bytes.fromhex(digest) + batch.model_dump_json().encode()).hexdigest()


def _approved_sources(
    spec: BindingSpec, sources: tuple[SourceRegistration, ...], *, writer_closed: bool
) -> tuple[SourceRegistration, ...]:
    if not writer_closed or spec.session_id is None or not sources:
        return ()
    kinds = {source.kind for source in sources}
    if len(kinds) != len(sources) or RECORD not in kinds:
        raise ValueError("record binding needs one primary source and distinct sidecar kinds")
    return sources


def _binding_state(spec: BindingSpec, *, current: bool, proved: bool) -> str:
    if proved:
        return "active" if current else "recovering"
    return "launch_pending" if current and spec.session_id is None else "compatibility_read_only"


async def _registered(
    conn: AsyncConnection,
    spec: BindingSpec,
    state: str,
    sources: tuple[SourceRegistration, ...],
) -> bool:
    bound = await (
        await conn.execute(
            """
            SELECT 1 FROM runtime_record_bindings
            WHERE binding_id=%s AND agent_id=%s AND machine=%s AND epoch=%s AND harness=%s
              AND session_id IS NOT DISTINCT FROM %s AND placement_revision=%s
              AND process_generation=%s AND state=%s AND clone_floor_ref IS NOT DISTINCT FROM %s
            """,
            (
                spec.binding_id,
                spec.agent_id,
                spec.machine,
                spec.epoch,
                spec.harness,
                spec.session_id,
                spec.placement_revision,
                spec.process_generation,
                state,
                spec.clone_floor_ref,
            ),
        )
    ).fetchone()
    watermarks = {
        source.source_kind: source for source in await sources_for(conn, [spec.binding_id])
    }
    if bound is None or set(watermarks) != {source.kind for source in sources}:
        raise StaleSourceError("binding registration conflicts with the existing identity")
    for source in sources:
        saved = watermarks[source.kind]
        if _initial_proof(saved) != _registration_proof(source):
            raise StaleSourceError("binding registration conflicts with the initial source proof")
    return True


def _initial_proof(saved: SourceWatermark) -> tuple[object, ...]:
    return (
        saved.source_identity,
        saved.locator,
        saved.record_revision,
        saved.epoch_start,
        saved.start_anchor_digest,
        saved.legacy_settled_cut,
        saved.handoff_end,
        saved.handoff_anchor_digest,
        tuple(saved.settled_keys),
    )


def _registration_proof(source: SourceRegistration) -> tuple[object, ...]:
    return (
        source.identity,
        str(source.path),
        source.revision,
        source.start.position,
        source.start.anchor_digest,
        source.settled.position,
        source.handoff.position,
        source.handoff.anchor_digest,
        source.settled_keys,
    )


def _batch_digest(prepared: PreparedSource) -> str:
    batch = prepared.batch
    observation = (
        prepared.binding.revision,
        prepared.watermark.cut,
        batch.cut,
        prepared.observation,
        tuple(
            (item.key, item.source_offset, item.content_digest) for item in prepared.ledger_entries
        ),
        tuple((item.key, item.main_offset, item.content_digest) for item in batch.candidates),
        tuple(pending.ref() for pending, _ in prepared.timeline_pending),
    )
    digest = sha256(repr(observation).encode())
    if prepared.timeline_input_keys:
        digest.update(repr(prepared.timeline_input_keys).encode())
    return digest.hexdigest()


async def _already_sealed(
    conn: AsyncConnection, prepared: PreparedSource, seal_id: UUID, digest: str
) -> bool:
    source = prepared.watermark
    row = await (
        await conn.execute(
            """
            SELECT batch_digest FROM runtime_source_seals
            WHERE binding_id=%s AND source_kind=%s AND seal_id=%s
            """,
            (source.binding_id, source.source_kind, seal_id),
        )
    ).fetchone()
    if row is None:
        return False
    if row[0] != digest:
        raise StaleSourceError("seal id already identifies a different observation")
    return True


async def _require_current(conn: AsyncConnection, prepared: PreparedSource) -> None:
    binding, source = prepared.binding, prepared.watermark
    if source.binding_id != binding.binding_id:
        raise StaleSourceError("source does not belong to this binding")
    match = await (
        await conn.execute(
            sql.SQL("""
            SELECT 1 FROM runtime_record_bindings b
            JOIN agent_harness_epochs e ON e.agent_id=b.agent_id AND e.seq=b.epoch
            WHERE b.binding_id=%s AND b.agent_id=%s AND b.machine=%s AND b.epoch=%s
              AND b.session_id=%s AND b.harness=%s AND b.revision=%s AND b.state=%s
              AND b.placement_revision=%s AND b.process_generation=%s
              AND {epoch_scope}
            FOR UPDATE OF b
            """).format(epoch_scope=RECOVERABLE_EPOCH_SCOPE),
            (
                binding.binding_id,
                binding.agent_id,
                binding.machine,
                binding.epoch,
                binding.session_id,
                binding.harness,
                binding.revision,
                binding.state,
                binding.placement_revision,
                binding.process_generation,
            ),
        )
    ).fetchone()
    if match is None or source not in await sources_for(conn, [binding.binding_id]):
        raise StaleSourceError("record binding or source cursor changed while reading")


async def _stage_facts(
    conn: AsyncConnection,
    prepared: PreparedSource,
) -> tuple[SourceCandidate, ...]:
    source = prepared.watermark
    settled = set(source.settled_keys)
    fresh: list[SourceCandidate] = []
    for candidate in prepared.batch.candidates:
        if candidate.key in settled:
            continue
        if source.source_kind == TIMING:
            if await _stage_timing(conn, prepared, candidate):
                fresh.append(candidate)
            continue
        key = candidate.key
        result = await (
            await conn.execute(
                """
                INSERT INTO runtime_source_facts
                    (binding_id,source_kind,fact_key,content_digest,source_offset)
                VALUES (%s,%s,%s,%s,%s)
                ON CONFLICT (binding_id,source_kind,fact_key) DO NOTHING
                RETURNING fact_key
                """,
                (
                    source.binding_id,
                    source.source_kind,
                    key,
                    candidate.content_digest,
                    candidate.main_offset,
                ),
            )
        ).fetchone()
        if result is not None:
            fresh.append(candidate)
        else:
            prior = await (
                await conn.execute(
                    """
                    SELECT content_digest,source_offset FROM runtime_source_facts
                    WHERE binding_id=%s AND source_kind=%s AND fact_key=%s
                    """,
                    (source.binding_id, source.source_kind, key),
                )
            ).fetchone()
            if prior != (candidate.content_digest, candidate.main_offset):
                raise StaleSourceError("source fact key now refers to different evidence")
    return tuple(fresh)


async def _stage_timing(
    conn: AsyncConnection,
    prepared: PreparedSource,
    candidate: SourceCandidate,
) -> bool:
    result = await conn.execute(
        """
        INSERT INTO runtime_source_facts AS prior
            (binding_id,source_kind,fact_key,content_digest,source_offset)
        VALUES (%s,'timing',%s,%s,%s)
        ON CONFLICT (binding_id,source_kind,fact_key) DO UPDATE
        SET content_digest=EXCLUDED.content_digest
        WHERE prior.content_digest<>EXCLUDED.content_digest
        """,
        (
            prepared.binding.binding_id,
            candidate.key,
            candidate.content_digest,
            candidate.main_offset,
        ),
    )
    return result.rowcount == 1


async def _persist_prefix_check(conn: AsyncConnection, prepared: PreparedSource) -> None:
    source = prepared.watermark
    _ = await conn.execute(
        """
        UPDATE runtime_source_watermarks SET observation=%s
        WHERE binding_id=%s AND source_kind=%s
        """,
        (prepared.observation, source.binding_id, source.source_kind),
    )


async def _advance(
    conn: AsyncConnection,
    prepared: PreparedSource,
    seal_id: UUID,
    digest: str,
    pending: tuple[str, ...],
) -> None:
    source, cut = prepared.watermark, prepared.batch.cut
    if source.source_kind != TIMING and cut.position < source.complete_position:
        raise StaleSourceError("append-only source would move backwards")
    if source.range_end is not None and (
        cut.position > source.range_end
        or (cut.position == source.range_end and cut.anchor_digest != source.end_anchor_digest)
    ):
        raise StaleSourceError("record observation crosses the sealed source range")
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_seals (binding_id,source_kind,seal_id,batch_digest)
        VALUES (%s,%s,%s,%s)
        """,
        (source.binding_id, source.source_kind, seal_id, digest),
    )
    _ = await conn.execute(
        """
        UPDATE runtime_source_watermarks
        SET complete_position=%s,ordinal=%s,anchor_digest=%s,pending_refs=%s,
            seal_id=%s,observation=%s
        WHERE binding_id=%s AND source_kind=%s
        """,
        (
            cut.position,
            cut.ordinal,
            cut.anchor_digest,
            list(dict.fromkeys(pending)),
            seal_id,
            prepared.observation,
            source.binding_id,
            source.source_kind,
        ),
    )
