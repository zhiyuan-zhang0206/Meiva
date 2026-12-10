# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from asyncio import to_thread
from collections.abc import Awaitable, Callable
from dataclasses import replace
from hashlib import sha256
from uuid import UUID

from psycopg import AsyncConnection, sql

from base.agents.runtime_events.model import MAX_SEAL_EFFECTS, SealBatch
from base.agents.runtime_events.pending_publication import (
    warn_unattributed_publications,
)
from base.agents.runtime_events.store import append_usage_effects
from base.agents.runtime_events.timing import BlockIdentity, ObservationLedger
from base.agents.runtime_events.usage import seal_external_receipts, usage_schema
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.telemetry import Event, emit_prepared
from base.telemetry.audit_events import prepare_event_log, record_audit_async
from services.agent_runner.agent_host.runtime_timeline import SealTimeline
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    RECOVERABLE_EPOCH_SCOPE,
    WriterGuard,
    available,
    close_range,
    current_writer,
    insert_sources,
    publish_binding,
    require_separate_range,
    require_writer,
    sources_for,
    validate_epoch,
)
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    StaleSourceError as StaleSourceError,
)
from services.agent_runner.agent_host.scheduling.record_recovery.effects import (
    relocate_record_offsets,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    IDENTITY_PREFIX,
    SourceCandidate,
    SourceCut,
    SourceUnprovenError,
    record_bytes_key,
    record_fact_key,
)
from services.agent_runner.agent_host.scheduling.record_recovery.ledger import reconcile_ledger
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    TIMING,
    BindingSpec,
    PreparedSource,
    RecoveryBinding,
    SourceRegistration,
    SourceWatermark,
    TimelinePending,
    TimelineSeal,
)
from services.agent_runner.agent_host.scheduling.record_recovery.sidecars import (
    persist_ledger_revocations,
)
from services.agent_runner.agent_host.scheduling.record_recovery.usage_records import (
    PendingRecordUsage,
    claim_usage,
    enqueue_usage,
    pending_usage,
    stage_usage_witnesses,
    usage_work,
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
_USAGE_RETRY_BATCH = 32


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
    ) -> bool:
        _ = incarnation.require_agent(spec.agent_id)
        active_sources = _approved_sources(spec, sources, writer_closed=writer_closed)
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
            if main is not None:
                await require_separate_range(conn, spec, main)
            state = _binding_state(spec, current=current, proved=main is not None)
            if await publish_binding(conn, spec, state):
                await insert_sources(conn, spec.binding_id, active_sources)
                registered = True
            else:
                registered = await _registered(conn, spec, state, active_sources)
        return registered

    async def identify_launch(
        self,
        incarnation: RuntimeIncarnation,
        spec: BindingSpec,
        *,
        reserved_generation: int | None = None,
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
                SET session_id=%s,process_generation=%s,revision=revision+1
                WHERE binding_id=%s AND agent_id=%s AND epoch=%s AND machine=%s
                  AND harness=%s AND placement_revision=%s AND process_generation=%s
                  AND state='launch_pending' AND session_id IS NULL
                """,
                (
                    spec.session_id,
                    spec.process_generation,
                    spec.binding_id,
                    spec.agent_id,
                    spec.epoch,
                    spec.machine,
                    spec.harness,
                    spec.placement_revision,
                    spec.process_generation if reserved_generation is None else reserved_generation,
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

    async def audit_ambiguous_digest(
        self,
        incarnation: RuntimeIncarnation,
        binding: RecoveryBinding,
        source: SourceWatermark,
        reason: str,
    ) -> None:
        _ = incarnation.require_agent(binding.agent_id)
        name = "record_recovery_ambiguous_digest"
        async with async_write_transaction(self.pool) as conn:
            await require_writer(conn, incarnation, binding.machine, self._guard)
            try:
                await _require_current(conn, binding, source)
            except StaleSourceError:
                return
            already_audited = await (
                await conn.execute(
                    """
                    SELECT 1 FROM audit_events WHERE agent_id=%s AND event_name=%s
                    AND attributes->>'binding_id'=%s AND attributes->>'anchor_digest'=%s LIMIT 1
                    """,
                    (binding.agent_id, name, str(binding.binding_id), source.anchor_digest),
                )
            ).fetchone()
            if already_audited is not None:
                return
            audit = await record_audit_async(
                conn,
                prepare_event_log(
                    event_type="record_recovery_ambiguous_digest",
                    agent_id=binding.agent_id,
                    source="system",
                    machine_reader=lambda: binding.machine,
                    payload={
                        "binding_id": str(binding.binding_id),
                        "position": source.complete_position,
                        "ordinal": source.ordinal,
                        "anchor_digest": source.anchor_digest,
                        "reason": reason,
                    },
                ),
            )
        emit_prepared(audit)

    async def seal(
        self,
        incarnation: RuntimeIncarnation,
        prepared: PreparedSource,
        seal_id: UUID,
        *,
        reduce: Reducer,
        timeline_batch: SealBatch | None = None,
        settled: Callable[[tuple[BlockIdentity, ...]], None] | None = None,
    ) -> bool:
        binding = prepared.binding
        _ = incarnation.require_agent(binding.agent_id)
        if prepared.unproven_inputs:
            await self._persist_ledger_revocations(incarnation, prepared, seal_id, timeline_batch)
        committed = await self._commit_record(
            incarnation, prepared, seal_id, reduce, timeline_batch
        )
        if committed is None:
            return False
        timeline, usage, audit = committed
        if audit is not None:
            emit_prepared(audit)
        if self._observations is not None:
            self._observations.note_file_timings(dict(timeline.file_derived))
            self._observations.acknowledge(timeline.matched)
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
        retired = tuple(dict.fromkeys((*timeline.matched, *timeline.sealed)))
        if settled is not None and retired:
            settled(retired)
        if timeline.head is not None and self._publish_head is not None:
            await self._publish_head(incarnation.agent_id, timeline.head)
        if usage is not None:
            await self._settle_usage_after_commit(incarnation, binding.machine, usage)
        return True

    async def _persist_ledger_revocations(
        self,
        incarnation: RuntimeIncarnation,
        prepared: PreparedSource,
        seal_id: UUID,
        timeline_batch: SealBatch | None,
    ) -> None:
        async with async_write_transaction(self.pool) as conn:
            await require_writer(conn, incarnation, prepared.binding.machine, self._guard)
            if await _already_sealed(
                conn, prepared, seal_id, _timeline_digest(prepared, timeline_batch)
            ):
                return
            await _require_current(conn, prepared.binding, prepared.watermark)
        try:
            await to_thread(persist_ledger_revocations, prepared)
        except (OSError, SourceUnprovenError) as exc:
            raise StaleSourceError("input revocation was not persisted before sealing") from exc

    async def _commit_record(
        self,
        incarnation: RuntimeIncarnation,
        prepared: PreparedSource,
        seal_id: UUID,
        reduce: Reducer,
        timeline_batch: SealBatch | None,
    ) -> tuple[TimelineSeal, PendingRecordUsage | None, Event | None] | None:
        binding = prepared.binding
        async with async_write_transaction(self.pool) as conn:
            if not await available(conn):
                return None
            await require_writer(conn, incarnation, binding.machine, self._guard)
            check = prepared.batch.checkpoint
            if check is not None and not check.complete:
                await _require_current(conn, prepared.binding, prepared.watermark)
                await _persist_prefix_check(conn, prepared)
                return None
            digest = _timeline_digest(prepared, timeline_batch)
            if await _already_sealed(conn, prepared, seal_id, digest):
                return None
            await _require_current(conn, prepared.binding, prepared.watermark)
            audit = await _stage_repair(conn, prepared)
            ledger_pending = await reconcile_ledger(conn, prepared)
            fresh = await _stage_facts(conn, prepared)
            pending = await reduce(conn, prepared, fresh)
            projectable = _projectable_rows(prepared, fresh)
            timeline = await self._append_timeline(conn, incarnation, projectable, timeline_batch)
            pending = _timeline_refs(projectable, timeline, pending)
            await _advance(conn, prepared, seal_id, digest, (*ledger_pending, *pending))
            usage = (
                pending_usage(prepared, seal_id)
                if prepared.watermark.source_kind == RECORD and prepared.batch.stamp is not None
                else None
            )
            if usage is not None:
                await enqueue_usage(conn, usage)
        return timeline, usage, audit

    async def retry_usage(self, owner: RuntimeIncarnation, machine: str) -> None:
        async with self.pool.connection() as conn:
            if not await available(conn):
                return
            work = await usage_work(conn, owner.agent_id, machine, _USAGE_RETRY_BATCH)
        for item in work:
            await self._settle_usage_after_commit(owner, machine, item)

    async def _settle_usage_after_commit(
        self, owner: RuntimeIncarnation, machine: str, work: PendingRecordUsage
    ) -> None:
        try:
            async with async_write_transaction(self.pool) as conn:
                if not await usage_schema(conn):
                    return
                claimed = await claim_usage(conn, owner.agent_id, machine, work)
                if claimed is not None:
                    await self._seal_usage(conn, owner.agent_id, claimed)
        except Exception as exc:
            logger.warning(
                "Usage settlement deferred for agent {} after the record committed: {}",
                owner.agent_id,
                type(exc).__name__,
            )

    async def _seal_usage(
        self, conn: AsyncConnection, agent: int, work: PendingRecordUsage
    ) -> None:
        await stage_usage_witnesses(conn, work)
        effects = await seal_external_receipts(
            conn, work.binding_id, work.seal_id, work.cut_position
        )
        await append_usage_effects(conn, agent, effects)
        if len(effects) == MAX_SEAL_EFFECTS:
            await enqueue_usage(conn, work)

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
    if prepared.timeline_waiting:
        digest.update(repr(tuple(ref.ref() for ref in prepared.timeline_waiting)).encode())
    if prepared.unproven_inputs:
        digest.update(repr(prepared.unproven_inputs).encode())
    if batch.repair is not None:
        digest.update(repr(batch.repair).encode())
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


async def _require_current(
    conn: AsyncConnection, binding: RecoveryBinding, source: SourceWatermark
) -> None:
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


def _projectable_rows(
    prepared: PreparedSource, fresh: tuple[SourceCandidate, ...]
) -> PreparedSource:
    if prepared.watermark.source_kind != RECORD:
        return prepared
    offsets = {row.main_offset for row in fresh}
    settled = set(prepared.watermark.settled_keys)
    candidates = tuple(
        row for row in prepared.batch.candidates if row.main_offset in offsets or row.key in settled
    )
    return replace(prepared, batch=replace(prepared.batch, candidates=candidates))


def _timeline_refs(
    prepared: PreparedSource, timeline: TimelineSeal, reducer_refs: tuple[str, ...]
) -> tuple[str, ...]:
    if timeline.pending is None and prepared.batch.repair is None and not prepared.timeline_waiting:
        return reducer_refs
    retained = tuple(ref for ref in reducer_refs if not TimelinePending.is_ref(ref))
    projected = timeline.pending
    if projected is None:
        projected = tuple(ref.ref() for ref, _ in prepared.timeline_pending)
    waiting = tuple(ref.ref() for ref in prepared.timeline_waiting)
    return (*retained, *projected, *waiting)


async def _stage_repair(conn: AsyncConnection, prepared: PreparedSource) -> Event | None:
    if (repair := prepared.batch.repair) is None:
        return None
    binding, source = prepared.binding, prepared.watermark
    if source.source_kind != RECORD or source.range_end is not None or binding.state != "active":
        raise StaleSourceError("only an active open record can be re-anchored")
    if repair.recovered_facts:
        keys, digests, offsets = zip(*repair.recovered_facts, strict=True)
        _ = await conn.execute(
            """
            INSERT INTO runtime_source_facts
                (binding_id,source_kind,fact_key,content_digest,source_offset)
            SELECT %s,'record',fact_key,digest,offset_bytes
            FROM unnest(%s::text[],%s::text[],%s::bigint[]) AS row(fact_key,digest,offset_bytes)
            ON CONFLICT (binding_id,source_kind,fact_key)
            DO UPDATE SET retired_record_witness=false
            WHERE runtime_source_facts.retired_record_witness
            """,
            (binding.binding_id, list(keys), list(digests), list(offsets)),
        )
    unavailable = await relocate_record_offsets(conn, prepared)
    return await record_audit_async(
        conn,
        prepare_event_log(
            event_type="record_recovery_reanchored",
            agent_id=binding.agent_id,
            source="system",
            machine_reader=lambda: binding.machine,
            payload={
                "binding_id": str(binding.binding_id),
                "old_position": source.complete_position,
                "old_ordinal": source.ordinal,
                "anchor_position": repair.anchor.position,
                "new_position": prepared.batch.cut.position,
                "new_ordinal": prepared.batch.cut.ordinal,
                "skipped_bytes": repair.skipped_bytes,
                "unavailable_locators": unavailable,
                "reason": repair.reason,
            },
        ),
    )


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
        key = (
            record_fact_key(prepared.binding.harness, candidate)
            if source.source_kind == RECORD
            else candidate.key
        )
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
        elif source.source_kind == RECORD and key.startswith(IDENTITY_PREFIX):
            await _stage_duplicate_row(conn, source, candidate)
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


async def _stage_duplicate_row(
    conn: AsyncConnection, source: SourceWatermark, candidate: SourceCandidate
) -> None:
    _ = await conn.execute(
        """
        INSERT INTO runtime_source_facts
            (binding_id,source_kind,fact_key,content_digest,source_offset)
        VALUES (%s,'record',%s,%s,%s)
        ON CONFLICT (binding_id,source_kind,fact_key)
        DO UPDATE SET retired_record_witness=false
        WHERE runtime_source_facts.retired_record_witness
        """,
        (
            source.binding_id,
            record_bytes_key(candidate),
            candidate.content_digest,
            candidate.main_offset,
        ),
    )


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
    if (
        source.source_kind != TIMING
        and cut.position < source.complete_position
        and prepared.batch.repair is None
    ):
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
