# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

import asyncio
import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID

from base.agents.runtime_events.usage import unsealed_bindings
from base.clock import Timers
from base.lm.harness.antigravity.transcript.file import AntigravityRecordFile
from base.lm.harness.antigravity.transcript.input_store import ROW_KEY
from base.lm.harness.registry import SessionRecord
from base.lm.harness.session.transcript.record_file import Block, FileRow, RecordReadBudgetError
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    available,
    bindings_for,
    due_bindings,
    row_witnesses,
    sources_for,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    FileBatch,
    ReadBudget,
    RowWitness,
    SourceCandidate,
    SourcePrefixError,
    SourceStamp,
    SourceUnprovenError,
    observed_signature,
    prefix_checkpoint,
    prefix_observation,
    probe,
    read_jsonl,
    read_sealed_rows,
    timing_checkpoint,
    timing_observation,
)
from services.agent_runner.agent_host.scheduling.record_recovery.import_proof import (
    AmbiguousRecordDigestError,
    reanchor_source,
    registry_cuts_match,
)
from services.agent_runner.agent_host.scheduling.record_recovery.import_proof import (
    repairable as can_reanchor,
)
from services.agent_runner.agent_host.scheduling.record_recovery.locators import locate_session
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    LEDGER,
    RECORD,
    TIMING,
    BindingSpec,
    PreparedSource,
    RecoveryBinding,
    SourceRegistration,
    SourceWatermark,
    TimelinePending,
)
from services.agent_runner.agent_host.scheduling.record_recovery.sidecars import (
    read_input_ledger,
    read_timings,
)
from services.agent_runner.agent_host.scheduling.record_recovery.store import (
    HandoffVerifier,
    RecordStore,
)
from services.agent_runner.agent_host.scheduling.record_recovery.usage_records import (
    pending_usage_agents,
)

_DEFERRAL_SUMMARY_SECONDS = 3600.0
_MAX_TRACKED_DEFERRALS = 4096
# meiva:link docs/history/2026-12-11/record-recovery-reanchoring.md
_DEFERRAL_ALERT_SECONDS = 300.0


@dataclass(slots=True)
class _DeferralState:
    fingerprint: tuple[object, ...]
    logged_at: float | None
    stalled_report_at: float | None
    suppressed: int = 0


type FrozenSources = Mapping[Path, SourceStamp | None]


def require_frozen_sources(frozen: FrozenSources) -> None:
    if any(probe(path) != stamp for path, stamp in frozen.items()):
        raise SourceUnprovenError("the departing record or sidecar changed after the switch cut")


class RecordRecovery:
    def __init__(
        self,
        store: RecordStore,
        *,
        budget: ReadBudget,
        scan_limit: int,
        check_interval_s: float,
        timers: Timers | None = None,
        deferral_log_interval_s: float = _DEFERRAL_SUMMARY_SECONDS,
    ) -> None:
        if scan_limit <= 0 or check_interval_s < 0 or deferral_log_interval_s < 0:
            raise ValueError("invalid source scan bounds")
        self.store = store
        self._budget = budget
        self._limit = scan_limit
        self._interval_s = check_interval_s
        self._timers = timers
        self._deferral_log_interval_s = deferral_log_interval_s
        self._deferrals: dict[tuple[UUID, str], _DeferralState] = {}
        self._deferral_lock = threading.Lock()

    def set_timers(self, timers: Timers) -> None:
        with self._deferral_lock:
            self._timers = timers

    async def import_registry(
        self,
        incarnation: RuntimeIncarnation,
        spec: BindingSpec,
        record: SessionRecord,
        *,
        environ: Mapping[str, str],
        meiva_home: Path,
        sources: tuple[SourceRegistration, ...],
        writer_closed: bool,
        verify_handoff: HandoffVerifier | None = None,
    ) -> bool:
        if (
            spec.agent_id != record.agent_id
            or spec.session_id != record.session_id
            or spec.harness != record.harness
            or spec.process_generation != record.generation
        ):
            raise ValueError("registry record does not match the proposed binding")
        writer_closed = writer_closed and verify_handoff is not None
        if writer_closed and sources:
            writer_closed = await asyncio.to_thread(
                _registry_proof_matches, spec, record, environ, meiva_home, sources, self._budget
            )
        return await self.store.register(
            incarnation,
            spec,
            sources=sources,
            writer_closed=writer_closed,
            verify_handoff=verify_handoff,
        )

    async def wake_ids(self, machine: str) -> list[int]:
        bindings = await due_bindings(self.store.pool, machine, self._limit, self._interval_s)
        async with self.store.pool.connection() as conn:
            if not await available(conn):
                return []
            pending = await pending_usage_agents(conn, machine, self._limit)
            sources = await sources_for(conn, [binding.binding_id for binding in bindings])
            usage = await unsealed_bindings(conn, [binding.binding_id for binding in bindings])
        grouped = _group_sources(sources)
        changed = await asyncio.to_thread(_changed_agents, bindings, grouped, usage)
        return list(dict.fromkeys((*pending, *changed)))

    async def prepare(
        self,
        incarnation: RuntimeIncarnation,
        machine: str,
        *,
        frozen: FrozenSources | None = None,
        epoch: int | None = None,
    ) -> list[PreparedSource]:
        async with self.store.pool.connection() as conn:
            if not await available(conn):
                return []
            bindings = await bindings_for(conn, incarnation.agent_id, machine)
            if frozen is not None:
                lease = incarnation.write_lease
                bindings = [
                    item for item in bindings if lease is not None and item.epoch == lease.epoch
                ]
            if epoch is not None:
                bindings = [item for item in bindings if item.epoch == epoch]
            sources = await sources_for(conn, [binding.binding_id for binding in bindings])
            usage = await unsealed_bindings(conn, [binding.binding_id for binding in bindings])

        repairs: list[tuple[RecoveryBinding, SourceWatermark, SourcePrefixError]] = []

        def prepare_sources() -> list[PreparedSource]:
            if frozen is not None:
                require_frozen_sources(frozen)
            result = self._prepare_all(
                bindings,
                _group_sources(sources),
                usage,
                repairs=None if frozen is not None else repairs,
            )
            if frozen is not None:
                require_frozen_sources(frozen)
            return result

        prepared = await asyncio.to_thread(prepare_sources)
        for binding, source, error in repairs:
            async with self.store.pool.connection() as conn:
                witnesses = await row_witnesses(conn, source)
            try:
                _, fixed = await asyncio.to_thread(
                    self._prepare_binding_source,
                    binding,
                    source,
                    source,
                    usage=binding.binding_id in usage,
                    recovery=(witnesses, str(error)),
                )
            except AmbiguousRecordDigestError as exc:
                await self.store.audit_ambiguous_digest(incarnation, binding, source, str(exc))
                continue
            if fixed is not None:
                prepared.append(fixed)
        return prepared

    def _prepare_all(
        self,
        bindings: list[RecoveryBinding],
        grouped: dict[UUID, dict[str, SourceWatermark]],
        usage: set[UUID],
        repairs: list[tuple[RecoveryBinding, SourceWatermark, SourcePrefixError]] | None,
    ) -> list[PreparedSource]:
        prepared: list[PreparedSource] = []
        for binding in bindings:
            sources = grouped.get(binding.binding_id, {})
            main = sources.get(RECORD)
            if main is None:
                continue
            verify_parent = _sidecars_need_parent_prefix(main, sources)
            main_failed, main_prepared = self._prepare_binding_source(
                binding,
                main,
                main,
                usage=binding.binding_id in usage,
                verify_prefix=verify_parent,
                repairs=repairs,
            )
            if main_prepared is not None:
                prepared.append(main_prepared)
            if main_failed or (
                main_prepared is not None
                and (
                    main_prepared.batch.cut != main.cut
                    or main_prepared.observation != main.observation
                )
            ):
                continue
            for kind, source in sources.items():
                if kind == RECORD:
                    continue
                _, sidecar = self._prepare_binding_source(binding, main, source, usage=False)
                if sidecar is not None:
                    prepared.append(sidecar)
        return prepared

    def _prepare_binding_source(
        self,
        binding: RecoveryBinding,
        main: SourceWatermark,
        source: SourceWatermark,
        *,
        usage: bool,
        verify_prefix: bool = False,
        repairs: list[tuple[RecoveryBinding, SourceWatermark, SourcePrefixError]] | None = None,
        recovery: tuple[list[RowWitness], str] | None = None,
    ) -> tuple[bool, PreparedSource | None]:
        key = (binding.binding_id, source.source_kind)
        try:
            result = self._prepare_one(
                binding,
                main,
                source,
                usage=usage,
                verify_prefix=verify_prefix,
                repairable=repairs is not None,
                recovery=recovery,
            )
        except (OSError, SourceUnprovenError, RecordReadBudgetError) as exc:
            if (
                repairs is not None
                and isinstance(exc, SourcePrefixError)
                and can_reanchor(binding, source)
            ):
                repairs.append((binding, source, exc))
                return True, None
            self._log_deferral(key, binding, main, source, exc)
            if isinstance(exc, AmbiguousRecordDigestError):
                raise
            return True, None
        if result is None:
            self._clear_deferral(key)
        return False, result

    def note_seal_result(self, prepared: PreparedSource, error: Exception | None = None) -> None:
        source = prepared.watermark
        key = (source.binding_id, source.source_kind)
        if error is None:
            self._clear_deferral(key)
        else:
            self._log_deferral(key, prepared.binding, source, source, error)

    def _clear_deferral(self, key: tuple[UUID, str]) -> None:
        with self._deferral_lock:
            _ = self._deferrals.pop(key, None)

    def _log_deferral(
        self,
        key: tuple[UUID, str],
        binding: RecoveryBinding,
        main: SourceWatermark,
        source: SourceWatermark,
        exc: Exception,
    ) -> None:
        try:
            file_signature = _signature(main, source)
        except (OSError, SourceUnprovenError):
            file_signature = None
        fingerprint: tuple[object, ...] = (
            file_signature,
            source.cut,
            type(exc).__name__,
            str(exc),
        )
        now = self._timers.monotonic() if self._timers is not None else None
        with self._deferral_lock:
            emit_initial, suppressed_count, stalled = self._note_deferral(key, fingerprint, now)
        if stalled:
            logger.warning(
                "Record recovery is stalled",
                event="record_recovery_stalled",
                agent_id=binding.agent_id,
                binding_id=str(binding.binding_id),
                source_kind=source.source_kind,
                reason=str(exc),
            )
        if emit_initial:
            logger.warning(
                "record recovery deferred for agent {agent}, binding {binding}, source {kind}: {why}",
                agent=binding.agent_id,
                binding=binding.binding_id,
                kind=source.source_kind,
                why=str(exc),
            )
        elif suppressed_count > 0:
            logger.warning(
                "record recovery still deferred for agent {agent}, binding {binding}, "
                "source {kind} ({count} suppressed repeats): {why}",
                agent=binding.agent_id,
                binding=binding.binding_id,
                kind=source.source_kind,
                count=suppressed_count,
                why=str(exc),
            )
        else:
            logger.debug(
                "record recovery deferral unchanged for agent {agent}, binding {binding}, "
                "source {kind}: {why}",
                agent=binding.agent_id,
                binding=binding.binding_id,
                kind=source.source_kind,
                why=str(exc),
            )

    def _note_deferral(
        self, key: tuple[UUID, str], fingerprint: tuple[object, ...], now: float | None
    ) -> tuple[bool, int, bool]:
        emit_initial = False
        suppressed_count = 0
        stalled = False
        prior = self._deferrals.get(key)
        stalled_at = prior.stalled_report_at if prior is not None else now
        if (
            now is not None
            and stalled_at is not None
            and now - stalled_at >= _DEFERRAL_ALERT_SECONDS
        ):
            stalled_at = now
            stalled = True
        if prior is None or prior.fingerprint != fingerprint:
            if prior is None and len(self._deferrals) >= _MAX_TRACKED_DEFERRALS:
                _ = self._deferrals.pop(next(iter(self._deferrals)))
            self._deferrals[key] = _DeferralState(fingerprint, now, stalled_at)
            emit_initial = True
        else:
            prior.stalled_report_at = stalled_at
            prior.suppressed += 1
            if (
                now is not None
                and prior.logged_at is not None
                and self._deferral_log_interval_s > 0
                and now - prior.logged_at >= self._deferral_log_interval_s
            ):
                suppressed_count = prior.suppressed
                prior.logged_at = now
                prior.suppressed = 0
        return emit_initial, suppressed_count, stalled

    def _prepare_one(
        self,
        binding: RecoveryBinding,
        main: SourceWatermark,
        source: SourceWatermark,
        *,
        usage: bool,
        verify_prefix: bool = False,
        repairable: bool = False,
        recovery: tuple[list[RowWitness], str] | None = None,
    ) -> PreparedSource | None:
        signature = _signature(main, source)
        if not _should_prepare(source, signature, usage=usage, verify_prefix=verify_prefix):
            return None
        batch, continuation, pending = self._read_with_pending(
            binding, main, source, repairable=repairable, recovery=recovery
        )
        ledger_entries = batch.candidates if source.source_kind == LEDGER else ()
        if source.source_kind != RECORD:
            routed = route_sidecar(main, batch, self._budget)
            if routed is None:
                return None
            batch = routed
        timeline_input_keys, timeline_reasoning_ms = (
            _agy_timeline_enrichments(source, batch)
            if source.source_kind == RECORD
            and binding.state == "active"
            and binding.harness == "antigravity"
            else ((), ())
        )
        timeline_prefix = (
            self._agy_timeline_prefix(source, (*[row for _, row in pending], *batch.candidates))
            if source.source_kind == RECORD and binding.harness == "antigravity"
            else ()
        )
        if signature != _signature(main, source):
            raise SourceUnprovenError("the source changed before its observation was sealed")
        observation = _format_observation(batch, continuation=continuation, signature=signature)
        return PreparedSource(
            binding,
            source,
            batch,
            observation,
            ledger_entries,
            timeline_input_keys,
            timeline_reasoning_ms,
            timeline_prefix,
            pending,
        )

    def _read_with_pending(
        self,
        binding: RecoveryBinding,
        main: SourceWatermark,
        source: SourceWatermark,
        *,
        repairable: bool,
        recovery: tuple[list[RowWitness], str] | None,
    ) -> tuple[FileBatch, bool, tuple[tuple[TimelinePending, SourceCandidate], ...]]:
        if recovery is not None:
            witnesses, reason = recovery
            batch, pending = reanchor_source(binding, source, witnesses, self._budget, reason)
            return batch, False, pending
        batch, continuation = self._read_source(
            main, source, skip_malformed=repairable and can_reanchor(binding, source)
        )
        ready = batch.checkpoint is None or batch.checkpoint.complete
        pending = self._timeline_pending(source) if ready and batch.stamp else ()
        return batch, continuation, pending

    def _timeline_pending(
        self, source: SourceWatermark
    ) -> tuple[tuple[TimelinePending, SourceCandidate], ...]:
        if source.source_kind != RECORD:
            return ()
        path = Path(source.locator)
        result: list[tuple[TimelinePending, SourceCandidate]] = []
        for ref in source.pending_refs:
            if not TimelinePending.is_ref(ref):
                continue
            pending = TimelinePending.parse(ref)
            if not source.epoch_start <= pending.start < pending.end <= source.complete_position:
                raise SourceUnprovenError("pending timeline row lies outside the sealed range")
            rows, more = read_sealed_rows(path, pending.start, pending.end, self._budget)
            if more or len(rows) != 1 or rows[0].content_digest != pending.digest:
                raise SourceUnprovenError("pending timeline row differs from the sealed source")
            result.append((pending, rows[0]))
        return tuple(result)

    def _agy_timeline_prefix(
        self, source: SourceWatermark, candidates: tuple[SourceCandidate, ...]
    ) -> tuple[FileRow, ...]:
        ordered = sorted(
            (c for c in candidates if c.main_offset is not None and c.record_end is not None),
            key=lambda c: c.main_offset or 0,
        )
        targets = self._agy_generic_prefix_targets(ordered)
        if not targets:
            return ()
        record = AntigravityRecordFile(Path(source.locator))
        collected: dict[int, FileRow] = {}
        for offset in targets:
            if offset <= source.epoch_start:
                continue
            rows = record.rows_before(offset, self._budget.max_bytes).rows
            for index in range(len(rows) - 1, -1, -1):
                row = rows[index]
                if row.offset < source.epoch_start:
                    break
                if row.row.get("type") == "PLANNER_RESPONSE" and row.row.get("status") == "DONE":
                    for item in rows[index:]:
                        _ = collected.setdefault(item.offset, item)
                    break
        return tuple(collected[pos] for pos in sorted(collected))

    @staticmethod
    def _agy_generic_prefix_targets(ordered: list[SourceCandidate]) -> list[int]:
        targets: list[int] = []
        have_planner = False
        prev_end: int | None = None
        for item in ordered:
            offset = item.main_offset
            if offset is None:
                continue
            if prev_end is not None and offset > prev_end:
                have_planner = False
            kind = item.data.get("type")
            if kind == "PLANNER_RESPONSE" and item.data.get("status") == "DONE":
                have_planner = True
            elif kind == "GENERIC" and not have_planner:
                targets.append(offset)
                have_planner = True
            prev_end = item.record_end
        return targets

    def _read_source(
        self, main: SourceWatermark, source: SourceWatermark, *, skip_malformed: bool = False
    ) -> tuple[FileBatch, bool]:
        if source.source_kind == TIMING:
            batch = read_timings(
                Path(main.locator),
                budget=self._budget,
                cut=source.cut,
                checkpoint=timing_checkpoint(source.observation),
            )
            if batch.stamp is None and source.cut != ZERO_CUT:
                raise SourceUnprovenError("the previously observed timing source is missing")
            return batch, False
        path = Path(source.locator)
        end, anchor = _read_extent(source)
        if end is not None and anchor is None:
            raise SourceUnprovenError("the declared source cut has no anchor")
        checkpoint = prefix_checkpoint(source.observation)
        if source.source_kind == LEDGER:
            batch = read_input_ledger(
                path,
                source.cut,
                end=end,
                end_anchor=anchor,
                budget=self._budget,
                checkpoint=checkpoint,
            )
        else:
            batch = read_jsonl(
                path,
                source.cut,
                end=end,
                end_anchor=anchor,
                budget=self._budget,
                checkpoint=checkpoint,
                skip_malformed=skip_malformed,
            )
        return batch, end != source.range_end


def route_sidecar(main: SourceWatermark, batch: FileBatch, budget: ReadBudget) -> FileBatch | None:
    attributed: list[SourceCandidate] = []
    for item in batch.candidates:
        offset = item.main_offset
        if (
            offset is not None
            and main.epoch_start <= offset
            and (main.range_end is None or offset < main.range_end)
        ):
            if offset >= main.complete_position:
                if _has_change(main, _signature(main, main)):
                    return None
                raise SourceUnprovenError("sidecar arrived ahead of its parent source cut")
            attributed.append(item)
    if attributed and not _parent_prefix_is_current(main, budget):
        if _has_change(main, _signature(main, main)):
            return None
        raise SourceUnprovenError("the sidecar's parent prefix awaits verification")
    return replace(batch, candidates=tuple(attributed))


def _agy_timeline_enrichments(
    source: SourceWatermark, batch: FileBatch
) -> tuple[tuple[tuple[int, str], ...], tuple[tuple[int, int], ...]]:
    if not any(
        item.data.get("type") in ("USER_INPUT", "PLANNER_RESPONSE") for item in batch.candidates
    ):
        return (), ()
    record = AntigravityRecordFile(Path(source.locator))
    signature = record.watch_signature()
    rows = tuple(
        FileRow(item.main_offset, item.record_end, item.data)
        for item in batch.candidates
        if item.main_offset is not None and item.record_end is not None
    )
    try:
        block = record.enrich_sealed_rows(Block(source.complete_position, batch.cut.position, rows))
    except (OSError, RecordReadBudgetError):
        return (), ()
    if record.watch_signature() != signature:
        return (), ()
    input_keys = tuple(
        (row.offset, key)
        for row in block.rows
        if row.offset not in block.unavailable_offsets
        and isinstance(key := row.row.get(ROW_KEY), str)
    )
    reasoning_ms = tuple(
        (row.offset, ms)
        for row in block.rows
        if isinstance(ms := row.row.get("meiva_reasoning_ms"), int) and not isinstance(ms, bool)
    )
    return input_keys, reasoning_ms


def _registry_proof_matches(
    spec: BindingSpec,
    record: SessionRecord,
    environ: Mapping[str, str],
    meiva_home: Path,
    sources: tuple[SourceRegistration, ...],
    budget: ReadBudget,
) -> bool:
    try:
        local = locate_session(record, environ=environ, meiva_home=meiva_home)
    except (OSError, ValueError):
        return False
    if local is None:
        return False
    expected = {RECORD: local.record, TIMING: local.timing, LEDGER: local.input_ledger}
    expected_paths = {kind: path for kind, path in expected.items() if path is not None}
    if {source.kind: source.path for source in sources} != expected_paths:
        return False
    if not registry_cuts_match(sources, budget):
        return False
    if local.fork_floor_ref is None:
        return spec.clone_floor_ref is None
    main = next(source for source in sources if source.kind == RECORD)
    return spec.clone_floor_ref == str(local.fork_floor_ref) and main.start.position >= (
        local.fork_floor or 0
    )


def _read_extent(source: SourceWatermark) -> tuple[int | None, str | None]:
    if source.complete_position < source.handoff_end:
        return source.handoff_end, source.handoff_anchor_digest
    return source.range_end, source.end_anchor_digest


def _group_sources(sources: list[SourceWatermark]) -> dict[UUID, dict[str, SourceWatermark]]:
    grouped: dict[UUID, dict[str, SourceWatermark]] = {}
    for source in sources:
        grouped.setdefault(source.binding_id, {})[source.source_kind] = source
    return grouped


def _signature(main: SourceWatermark, source: SourceWatermark) -> str | None:
    stamp = probe(Path(source.locator))
    if stamp is None:
        return None
    return repr(stamp if source.source_kind == RECORD else (stamp, main.cut))


def _should_prepare(
    source: SourceWatermark,
    signature: str | None,
    *,
    usage: bool,
    verify_prefix: bool,
) -> bool:
    pending = any(TimelinePending.is_ref(ref) for ref in source.pending_refs)
    return _has_change(source, signature) or (
        (usage or verify_prefix or pending) and signature is not None
    )


def _format_observation(
    batch: FileBatch, *, continuation: bool, signature: str | None
) -> str | None:
    observation = None if batch.more or continuation else signature
    if batch.checkpoint is not None:
        return prefix_observation(batch.checkpoint, observation)
    if batch.timing_check is not None:
        return timing_observation(batch.timing_check, observation)
    return observation


def _sidecars_need_parent_prefix(
    main: SourceWatermark, sources: Mapping[str, SourceWatermark]
) -> bool:
    if main.complete_position <= 0:
        return False
    has_pending_sidecar = False
    for kind, source in sources.items():
        if kind == RECORD:
            continue
        try:
            if _has_change(source, _signature(main, source)):
                has_pending_sidecar = True
                break
        except (OSError, SourceUnprovenError):
            continue
    if not has_pending_sidecar:
        return False
    try:
        stamp = probe(Path(main.locator))
    except (OSError, SourceUnprovenError):
        return False
    if stamp is None:
        return False
    check = prefix_checkpoint(main.observation)
    return not (
        check is not None
        and check.stamp == stamp
        and check.cursor == main.cut
        and check.checked.position >= main.complete_position
    )


def _parent_prefix_is_current(source: SourceWatermark, budget: ReadBudget) -> bool:
    check = prefix_checkpoint(source.observation)
    path = Path(source.locator)
    if (
        check is not None
        and check.stamp == probe(path)
        and check.cursor == source.cut
        and check.checked.position >= source.complete_position
    ):
        return True
    return not read_jsonl(
        path,
        source.cut,
        end=source.complete_position,
        end_anchor=source.anchor_digest,
        budget=budget,
        checkpoint=check,
    ).more


def _has_change(source: SourceWatermark, signature: str | None) -> bool:
    return (
        signature != observed_signature(source.observation)
        or (signature is None and source.cut != ZERO_CUT)
        or (source.source_kind != TIMING and source.complete_position < source.handoff_end)
    )


def _changed_agents(
    bindings: list[RecoveryBinding],
    grouped: dict[UUID, dict[str, SourceWatermark]],
    usage: set[UUID],
) -> list[int]:
    changed: dict[int, None] = {}
    for binding in bindings:
        sources = grouped.get(binding.binding_id, {})
        main = sources.get(RECORD)
        if main is None:
            continue
        for source in sources.values():
            try:
                signature = _signature(main, source)
                if _should_prepare(
                    source,
                    signature,
                    usage=source.source_kind == RECORD and binding.binding_id in usage,
                    verify_prefix=False,
                ):
                    changed[binding.agent_id] = None
                    break
            except (OSError, SourceUnprovenError):
                changed[binding.agent_id] = None
                break
    return list(changed)
