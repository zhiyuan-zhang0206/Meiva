from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import psycopg

from base.agents.history.transcript_timeline.project import Projected
from base.agents.history.transcript_timeline.record.harness import record_file
from base.agents.runtime_events.model import SealEvent
from base.api_contracts.agent_contract import Harness
from base.db.rows import aquery_one
from base.deploy.schema.forward_markers import RUNTIME_PUBLICATION_REFERENCE
from base.lm.harness.antigravity.timing_store import MAX_SIDECAR_BYTES
from base.lm.harness.antigravity.transcript.file import AntigravityRecordFile
from base.lm.harness.antigravity.transcript.input_store import ROW_KEY
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session.transcript.record_file import (
    MAX_BLOCK_BYTES,
    Block,
    FileRow,
    RecordFile,
    UnreadRows,
)
from base.log import logger
from base.paths import harness_sessions_dir
from scripts.data_plane_ops.runtime_timeline_activation.contracts import (
    ActivationOutcome,
    ActivationStatus,
    AgentRow,
    EpochRow,
    ExternalPrepared,
    VerificationError,
    append_chunked,
    ensure_stream_row,
)
from scripts.data_plane_ops.runtime_timeline_activation.external_verify import (
    verify_external_tail,
)
from services.agent_runner.agent_host.runtime_timeline import (
    TimelineScope,
    external_input_turn_id,
    external_timeline_origin,
    timeline_id,
)
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    insert_sources,
    publish_binding,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    PrefixCheck,
    ReadBudget,
    SourceCut,
    SourceStamp,
    SourceUnprovenError,
    pin_cut,
    pin_cuts,
    prefix_observation,
    probe,
    read_jsonl,
)
from services.agent_runner.agent_host.scheduling.record_recovery.locators import locate_session
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    LEDGER,
    RECORD,
    TIMING,
    BindingSpec,
    RecoveryBinding,
    SourceRegistration,
    SourceWatermark,
)
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import (
    clear_external_timeline_pending,
    index_record_rows,
    project_record_rows,
)
from services.agent_runner.agent_host.scheduling.record_recovery.timeline_turns import RecordTurnIds

_READ_LIMITS = ReadBudget(
    max_bytes=MAX_BLOCK_BYTES,
    max_rows=2048,
    max_prefix_bytes=MAX_BLOCK_BYTES,
    max_row_bytes=MAX_BLOCK_BYTES,
    max_sidecar_bytes=MAX_SIDECAR_BYTES,
)
# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md
_MAX_PREFIX_PASSES = 1024


@dataclass(frozen=True)
class _ResolvedSource:
    record_path: Path
    timing_path: Path | None
    ledger_path: Path | None
    ledger_cut: SourceCut
    start_offset: int
    session_id: str | None
    process_generation: int
    clone_floor_ref: str | None
    existing_binding: RecoveryBinding | None
    existing_watermark: SourceWatermark | None


async def load_active_binding(
    conn: psycopg.AsyncConnection, agent_id: int, epoch: int, machine: str
) -> tuple[RecoveryBinding, SourceWatermark] | None:
    binding = await aquery_one(
        conn,
        RecoveryBinding,
        """
        SELECT binding_id, agent_id, epoch, session_id, harness, machine,
               placement_revision, process_generation, revision, state
        FROM runtime_record_bindings
        WHERE agent_id = %s AND epoch = %s AND machine = %s
          AND state = 'active' AND session_id IS NOT NULL
        ORDER BY binding_id LIMIT 1
        """,
        (agent_id, epoch, machine),
    )
    if binding is None:
        return None
    watermark = await aquery_one(
        conn,
        SourceWatermark,
        """
        SELECT binding_id, source_kind, source_identity, locator, record_revision, epoch_start,
               legacy_settled_cut, handoff_end, range_end, complete_position, ordinal,
               anchor_digest, pending_refs, settled_keys, seal_id, observation,
               start_anchor_digest, handoff_anchor_digest, end_anchor_digest
        FROM runtime_source_watermarks
        WHERE binding_id = %s AND source_kind = 'record'
        """,
        (binding.binding_id,),
    )
    if watermark is None:
        return None
    return binding, watermark


def _record_prefix_pass(
    path: Path,
    target: int,
    prior: PrefixCheck | None,
    current: PrefixCheck,
    passes: int,
) -> int:
    prev_checked = prior.checked.position if prior is not None else -1
    if current.checked.position <= prev_checked:
        raise SourceUnprovenError("record prefix check did not advance")
    next_passes = passes + 1
    if next_passes > _MAX_PREFIX_PASSES:
        raise SourceUnprovenError("record prefix check exceeded maximum pass limit")
    if next_passes == 1 or next_passes % 4 == 0:
        logger.info(
            "activate_runtime_timeline: verifying record prefix for {path} "
            "({checked}/{target} bytes, pass {passes})",
            path=str(path),
            checked=current.checked.position,
            target=target,
            passes=next_passes,
        )
    return next_passes


def _read_all_rows(
    path: Path,
    start_cut: SourceCut,
    end_cut: SourceCut,
    *,
    budget: ReadBudget = _READ_LIMITS,
) -> tuple[tuple[FileRow, ...], SourceStamp | None]:
    if end_cut.position == start_cut.position:
        return (), probe(path)
    rows: list[FileRow] = []
    cursor = start_cut
    stamp: SourceStamp | None = None
    checkpoint: PrefixCheck | None = None
    prefix_passes = 0
    while cursor.position < end_cut.position:
        batch = read_jsonl(
            path,
            cursor,
            end=end_cut.position,
            end_anchor=end_cut.anchor_digest,
            budget=budget,
            checkpoint=checkpoint,
        )
        stamp = batch.stamp
        if batch.checkpoint is not None and not batch.checkpoint.complete:
            prefix_passes = _record_prefix_pass(
                path, end_cut.position, checkpoint, batch.checkpoint, prefix_passes
            )
            checkpoint = batch.checkpoint
            continue
        checkpoint = batch.checkpoint
        rows.extend(
            FileRow(item.main_offset, item.record_end, item.data)
            for item in batch.candidates
            if item.main_offset is not None and item.record_end is not None
        )
        if batch.cut.position <= cursor.position:
            raise SourceUnprovenError("record backfill reader did not advance")
        cursor = batch.cut
    if cursor != end_cut:
        raise SourceUnprovenError("record backfill cut diverged from pinned end anchor")
    return tuple(rows), stamp


def _enrich_agy_inputs(path: Path, start: int, end: int, rows: Sequence[FileRow]) -> dict[int, str]:
    if not rows or not any(row.row.get("type") == "USER_INPUT" for row in rows):
        return {}
    block = AntigravityRecordFile(path).enrich_sealed_rows(Block(start, end, tuple(rows)))
    return {
        row.offset: key
        for row in block.rows
        if row.offset not in block.unavailable_offsets
        and isinstance(key := row.row.get(ROW_KEY), str)
    }


def _empty_prepared() -> ExternalPrepared:
    return ExternalPrepared(
        no_session=True,
        existing_binding=None,
        existing_watermark=None,
        session_id=None,
        process_generation=1,
        clone_floor_ref=None,
        record_path=None,
        timing_path=None,
        ledger_path=None,
        ledger_cut=ZERO_CUT,
        start_cut=ZERO_CUT,
        end_cut=ZERO_CUT,
        end_stamp=None,
        rows=(),
        input_keys={},
    )


def _resolve_existing_source(
    target: AgentRow, existing: tuple[RecoveryBinding, SourceWatermark]
) -> _ResolvedSource | ActivationOutcome:
    binding, watermark = existing
    record_path = Path(watermark.locator)
    if not record_path.is_file():
        return ActivationOutcome(
            target.id,
            target.harness,
            target.machine,
            ActivationStatus.SKIPPED_UNREADABLE,
            detail=f"bound record file not found on this host: {record_path}",
        )
    return _ResolvedSource(
        record_path=record_path,
        timing_path=None,
        ledger_path=None,
        ledger_cut=ZERO_CUT,
        start_offset=watermark.epoch_start,
        session_id=binding.session_id,
        process_generation=binding.process_generation,
        clone_floor_ref=None,
        existing_binding=binding,
        existing_watermark=watermark,
    )


def _resolve_registry_source(
    target: AgentRow,
    epoch: EpochRow,
    *,
    home: Path,
    environ: Mapping[str, str],
) -> _ResolvedSource | ExternalPrepared | ActivationOutcome:
    record = FileSessionRegistry(harness_sessions_dir(home=home)).load(
        target.id, harness=target.harness
    )
    if record is None:
        return _empty_prepared()
    local = locate_session(record, environ=environ, meiva_home=home)
    if local is None or not local.record.is_file():
        return ActivationOutcome(
            target.id,
            target.harness,
            target.machine,
            ActivationStatus.SKIPPED_UNREADABLE,
            detail=f"record file unavailable on this host (machine={target.machine})",
        )
    ledger_cut = ZERO_CUT
    if local.input_ledger is not None and local.input_ledger.is_file():
        ledger_end = RecordFile(local.input_ledger).complete_end()
        ledger_cut = pin_cut(local.input_ledger, ledger_end, _READ_LIMITS)
    return _ResolvedSource(
        record_path=local.record,
        timing_path=local.timing,
        ledger_path=local.input_ledger,
        ledger_cut=ledger_cut,
        start_offset=max(local.fork_floor or 0, epoch.source_start or 0),
        session_id=record.session_id,
        process_generation=record.generation,
        clone_floor_ref=str(local.fork_floor_ref) if local.fork_floor_ref is not None else None,
        existing_binding=None,
        existing_watermark=None,
    )


def _validate_existing_cuts(
    target: AgentRow,
    watermark: SourceWatermark | None,
    start_cut: SourceCut,
    end_cut: SourceCut,
) -> ActivationOutcome | None:
    if watermark is None:
        return None
    if start_cut.anchor_digest != watermark.start_anchor_digest:
        return ActivationOutcome(
            target.id,
            target.harness,
            target.machine,
            ActivationStatus.FAILED,
            detail="existing binding start_anchor_digest disagrees with file on disk",
        )
    if end_cut.position < watermark.complete_position:
        return ActivationOutcome(
            target.id,
            target.harness,
            target.machine,
            ActivationStatus.FAILED,
            detail="record file shrank below existing watermark complete_position",
        )
    return None


def prepare_external(
    target: AgentRow,
    epoch: EpochRow,
    existing: tuple[RecoveryBinding, SourceWatermark] | None,
    *,
    home: Path,
    environ: Mapping[str, str],
) -> ExternalPrepared | ActivationOutcome:
    resolved = (
        _resolve_existing_source(target, existing)
        if existing is not None
        else _resolve_registry_source(target, epoch, home=home, environ=environ)
    )
    if not isinstance(resolved, _ResolvedSource):
        return resolved

    end_offset = record_file(target.harness, resolved.record_path).complete_record_end()
    if end_offset < resolved.start_offset:
        return ActivationOutcome(
            target.id,
            target.harness,
            target.machine,
            ActivationStatus.SKIPPED_UNREADABLE,
            detail=f"record ends at {end_offset} before epoch start {resolved.start_offset}",
        )
    cuts = pin_cuts(resolved.record_path, {resolved.start_offset, end_offset}, _READ_LIMITS)
    start_cut, end_cut = cuts[resolved.start_offset], cuts[end_offset]
    mismatch = _validate_existing_cuts(target, resolved.existing_watermark, start_cut, end_cut)
    if mismatch is not None:
        return mismatch
    rows, end_stamp = _read_all_rows(resolved.record_path, start_cut, end_cut)
    input_keys = (
        _enrich_agy_inputs(resolved.record_path, start_cut.position, end_cut.position, rows)
        if target.harness == Harness.ANTIGRAVITY.value
        else {}
    )
    return ExternalPrepared(
        no_session=False,
        existing_binding=resolved.existing_binding,
        existing_watermark=resolved.existing_watermark,
        session_id=resolved.session_id,
        process_generation=resolved.process_generation,
        clone_floor_ref=resolved.clone_floor_ref,
        record_path=resolved.record_path,
        timing_path=resolved.timing_path,
        ledger_path=resolved.ledger_path,
        ledger_cut=resolved.ledger_cut,
        start_cut=start_cut,
        end_cut=end_cut,
        end_stamp=end_stamp,
        rows=rows,
        input_keys=input_keys,
    )


def _backfill_turn_ids(
    binding: RecoveryBinding, origin: str, projected: Projected
) -> RecordTurnIds:
    aliases = {
        entry.turn: timeline_id(origin, entry.turn)
        for entry in projected.items
        if entry.turn is not None
    }
    if binding.harness != Harness.CODEX.value:
        for turn, input_key in projected.input_turns:
            if turn in projected.opened_turns:
                aliases[turn] = external_input_turn_id(
                    origin, binding.process_generation, input_key
                )
    return RecordTurnIds(origin, aliases)


async def _create_binding_and_sources(
    conn: psycopg.AsyncConnection,
    target: AgentRow,
    epoch: EpochRow,
    prepared: ExternalPrepared,
    *,
    seal_id: UUID,
    batch_digest: str,
    observation: str | None,
    new_id: Callable[[], UUID],
) -> RecoveryBinding:
    if target.machine is None or prepared.session_id is None or prepared.record_path is None:
        raise VerificationError("missing machine, session_id, or record_path for binding")
    binding_id = new_id()
    spec = BindingSpec(
        binding_id=binding_id,
        agent_id=target.id,
        epoch=epoch.seq,
        session_id=prepared.session_id,
        harness=target.harness,
        machine=target.machine,
        placement_revision=target.transfer_revision,
        process_generation=prepared.process_generation,
        clone_floor_ref=prepared.clone_floor_ref,
    )
    _ = await publish_binding(conn, spec, "active")
    main_identity = f"{target.harness}:{prepared.session_id}"
    sources: list[SourceRegistration] = [
        SourceRegistration(
            kind=RECORD,
            identity=main_identity,
            path=prepared.record_path,
            revision=prepared.session_id,
            start=prepared.start_cut,
            settled=prepared.end_cut,
            handoff=prepared.end_cut,
        )
    ]
    if prepared.timing_path is not None:
        sources.append(
            SourceRegistration(
                kind=TIMING,
                identity=f"{main_identity}:{TIMING}",
                path=prepared.timing_path,
                revision=prepared.session_id,
                start=ZERO_CUT,
                settled=ZERO_CUT,
                handoff=ZERO_CUT,
            )
        )
    if prepared.ledger_path is not None:
        sources.append(
            SourceRegistration(
                kind=LEDGER,
                identity=f"{main_identity}:{LEDGER}",
                path=prepared.ledger_path,
                revision=prepared.session_id,
                start=ZERO_CUT,
                settled=prepared.ledger_cut,
                handoff=prepared.ledger_cut,
            )
        )
    await insert_sources(conn, binding_id, tuple(sources))
    _ = await conn.execute(
        "INSERT INTO runtime_source_seals (binding_id, source_kind, seal_id, batch_digest) "
        "VALUES (%s, 'record', %s, %s)",
        (binding_id, seal_id, batch_digest),
    )
    _ = await conn.execute(
        "UPDATE runtime_source_watermarks SET seal_id = %s, observation = %s "
        "WHERE binding_id = %s AND source_kind = 'record'",
        (seal_id, observation, binding_id),
    )
    return RecoveryBinding(
        binding_id=binding_id,
        agent_id=target.id,
        epoch=epoch.seq,
        session_id=prepared.session_id,
        harness=target.harness,
        machine=target.machine,
        placement_revision=target.transfer_revision,
        process_generation=prepared.process_generation,
        revision=0,
        state="active",
    )


async def _advance_existing_watermark(
    conn: psycopg.AsyncConnection,
    binding: RecoveryBinding,
    watermark: SourceWatermark | None,
    prepared: ExternalPrepared,
    *,
    seal_id: UUID,
    batch_digest: str,
    observation: str | None,
) -> None:
    if watermark is None:
        return
    if prepared.end_cut.position <= watermark.complete_position and watermark.seal_id is not None:
        return
    _ = await conn.execute(
        "INSERT INTO runtime_source_seals (binding_id, source_kind, seal_id, batch_digest) "
        "VALUES (%s, 'record', %s, %s)",
        (binding.binding_id, seal_id, batch_digest),
    )
    _ = await conn.execute(
        """
        UPDATE runtime_source_watermarks
        SET complete_position = %s,
            ordinal = %s,
            anchor_digest = %s,
            legacy_settled_cut = GREATEST(legacy_settled_cut, %s),
            handoff_end = GREATEST(handoff_end, %s),
            handoff_anchor_digest = CASE WHEN %s >= handoff_end THEN %s
                                         ELSE handoff_anchor_digest END,
            seal_id = %s,
            observation = %s
        WHERE binding_id = %s AND source_kind = 'record'
        """,
        (
            prepared.end_cut.position,
            prepared.end_cut.ordinal,
            prepared.end_cut.anchor_digest,
            prepared.end_cut.position,
            prepared.end_cut.position,
            prepared.end_cut.position,
            prepared.end_cut.anchor_digest,
            seal_id,
            observation,
            binding.binding_id,
        ),
    )


async def _project_and_index_external(
    conn: psycopg.AsyncConnection,
    target: AgentRow,
    binding: RecoveryBinding,
    prepared: ExternalPrepared,
    *,
    origin: str,
    scope: TimelineScope,
    context_id: UUID,
    unread: UnreadRows,
) -> list[SealEvent]:
    if not prepared.rows:
        return []
    projected = await project_record_rows(
        conn,
        target.id,
        target.harness,
        prepared.rows,
        input_keys=prepared.input_keys,
        mode=target.mode,
        unread=unread,
    )
    turns = _backfill_turn_ids(binding, origin, projected)
    if (
        projected.active_turn is not None
        and (active_turn := turns.input_turns.get(projected.active_turn)) is not None
    ):
        _ = await conn.execute(
            """
            INSERT INTO runtime_source_facts
                (binding_id, source_kind, fact_key, content_digest, source_offset)
            VALUES (%s, 'record', %s, %s, %s)
            ON CONFLICT (binding_id, source_kind, fact_key) DO NOTHING
            """,
            (
                binding.binding_id,
                f"timeline-turn:{prepared.end_cut.position}:{active_turn}",
                prepared.end_cut.anchor_digest,
                prepared.end_cut.position,
            ),
        )
    events, _ = index_record_rows(
        binding,
        prepared.end_cut.position,
        scope,
        context_id,
        turns,
        prepared.rows,
        projected,
    )
    await clear_external_timeline_pending(conn, target.id, projected)
    return events


async def activate_external_tx(
    conn: psycopg.AsyncConnection,
    target: AgentRow,
    epoch: EpochRow,
    prepared: ExternalPrepared,
    *,
    verify_tail: int,
    unread: UnreadRows,
    new_id: Callable[[], UUID],
) -> tuple[int, int, int, int]:
    if prepared.no_session or prepared.session_id is None or prepared.record_path is None:
        stream = await ensure_stream_row(conn, target.id, epoch.seq, new_id())
        _ = await conn.execute(
            "UPDATE agent_runtime_streams SET active = TRUE, epoch = %s, context_id = %s "
            "WHERE agent_id = %s",
            (epoch.seq, stream.context_id, target.id),
        )
        return 0, stream.last_seq, 0, 0
    if target.machine is None:
        raise VerificationError("external agent has no machine assignment")

    seal_id = new_id()
    observation = (
        prefix_observation(
            PrefixCheck(prepared.end_stamp, prepared.end_cut, prepared.end_cut, None),
            repr(prepared.end_stamp),
        )
        if prepared.end_stamp is not None
        else None
    )
    batch_digest = sha256(
        f"activate:{target.id}:{epoch.seq}:{prepared.session_id}:"
        f"{prepared.start_cut.position}:{prepared.end_cut.position}:{prepared.end_cut.anchor_digest}".encode()
    ).hexdigest()

    if prepared.existing_binding is None:
        binding = await _create_binding_and_sources(
            conn,
            target,
            epoch,
            prepared,
            seal_id=seal_id,
            batch_digest=batch_digest,
            observation=observation,
            new_id=new_id,
        )
    else:
        binding = prepared.existing_binding
        await _advance_existing_watermark(
            conn,
            binding,
            prepared.existing_watermark,
            prepared,
            seal_id=seal_id,
            batch_digest=batch_digest,
            observation=observation,
        )

    origin = external_timeline_origin(epoch.seq, target.harness, prepared.session_id)
    default_context = timeline_id(origin, "context")
    stream = await ensure_stream_row(conn, target.id, epoch.seq, default_context)
    context_id = stream.context_id if stream.epoch == epoch.seq else default_context
    ref_ready = (
        await (
            await conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name = %s",
                (RUNTIME_PUBLICATION_REFERENCE,),
            )
        ).fetchone()
        is not None
    )
    scope = TimelineScope(epoch.seq, context_id, target.mode, ref_ready)
    events = await _project_and_index_external(
        conn,
        target,
        binding,
        prepared,
        origin=origin,
        scope=scope,
        context_id=context_id,
        unread=unread,
    )
    before_seq = stream.last_seq
    head = await append_chunked(conn, target.id, before_seq, events)
    _ = await conn.execute(
        "UPDATE agent_runtime_streams SET active = TRUE, last_seq = %s, epoch = %s, context_id = %s "
        "WHERE agent_id = %s",
        (head, epoch.seq, context_id, target.id),
    )
    v2_tail, v1_tail = await verify_external_tail(
        conn,
        target,
        binding,
        prepared,
        context_id,
        head,
        verify_tail=verify_tail,
        unread=unread,
    )
    return head - before_seq, head, v2_tail, v1_tail
