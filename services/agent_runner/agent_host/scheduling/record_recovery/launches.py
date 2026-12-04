# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID

from psycopg import AsyncConnection, sql

from base.agents.history.transcript_timeline.record.fork_floor import fork_floor_path
from base.api_contracts.agent_contract import Harness
from base.db.rows import aquery_all, aquery_one
from base.db.transaction import async_write_transaction
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import RecordReadBudgetError
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    PriorRange,
    available,
    prior_range,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceUnprovenError,
    pin_cut,
    pin_cuts,
)
from services.agent_runner.agent_host.scheduling.record_recovery.locators import (
    LocalSessionSources,
    locate_session,
    validate_session_id,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    LEDGER,
    RECORD,
    TIMING,
    BindingSpec,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore

_COLUMNS = """
    b.binding_id,b.agent_id,b.epoch,b.session_id,b.harness,b.machine,
    b.placement_revision,b.process_generation,b.clone_floor_ref
"""


@dataclass(frozen=True, slots=True)
class _OpenEpoch:
    seq: int
    harness: str
    session_id: str | None
    source_start: int | None
    forked: bool
    placement_revision: int
    has_binding: bool


@dataclass(frozen=True, slots=True)
class _EndedBinding:
    binding_id: UUID
    agent_id: int
    epoch: int
    session_id: str | None
    harness: str
    machine: str
    placement_revision: int
    process_generation: int
    clone_floor_ref: str | None
    state: str
    source_end: int | None
    locator: str | None
    complete_position: int | None
    handoff_end: int | None

    def spec(self) -> BindingSpec:
        return BindingSpec(
            self.binding_id,
            self.agent_id,
            self.epoch,
            self.session_id,
            self.harness,
            self.machine,
            self.placement_revision,
            self.process_generation,
            self.clone_floor_ref,
        )


@dataclass(frozen=True, slots=True)
class _LaunchRow:
    binding_id: UUID
    agent_id: int
    epoch: int
    session_id: str | None
    harness: str
    machine: str
    placement_revision: int
    process_generation: int
    clone_floor_ref: str | None
    source_start: int | None

    def spec(self) -> BindingSpec:
        return BindingSpec(
            self.binding_id,
            self.agent_id,
            self.epoch,
            self.session_id,
            self.harness,
            self.machine,
            self.placement_revision,
            self.process_generation,
            self.clone_floor_ref,
        )


@dataclass(frozen=True, slots=True)
class _UnboundEpoch:
    agent_id: int
    seq: int
    harness: str
    session_id: str | None


@dataclass(frozen=True, slots=True)
class _AgentId:
    agent_id: int


class Launches:
    def __init__(
        self,
        store: RecordStore,
        registry: FileSessionRegistry,
        *,
        home: Path,
        environ: Mapping[str, str],
        budget: ReadBudget,
        new_id: Callable[[], UUID],
    ) -> None:
        self._store = store
        self._registry = registry
        self._home = home
        self._environ = environ
        self._budget = budget
        self._new_id = new_id

    async def close_ended(self, incarnation: RuntimeIncarnation, machine: str) -> None:
        async with self._store.pool.connection() as conn:
            if not await available(conn):
                return
            ended = await aquery_all(
                conn,
                _EndedBinding,
                sql.SQL("""
                SELECT {}, b.state, e.source_end, w.locator, w.complete_position, w.handoff_end
                FROM runtime_record_bindings b
                JOIN agent_harness_epochs e ON (e.agent_id,e.seq)=(b.agent_id,b.epoch)
                LEFT JOIN runtime_source_watermarks w
                  ON w.binding_id=b.binding_id AND w.source_kind='record'
                WHERE b.agent_id=%s AND b.machine=%s
                  AND b.state IN ('active','launch_pending')
                  AND e.ended_at IS NOT NULL
                ORDER BY b.epoch, b.binding_id
                """).format(sql.SQL(_COLUMNS)),
                (incarnation.agent_id, machine),
            )
        for row in ended:
            if row.state == "launch_pending":
                if row.source_end is not None and row.source_end > 0:
                    logger.warning(
                        "ended launch_pending binding for agent {} epoch {} (binding {}) "
                        "had source_end={}; retiring without record attachment",
                        row.agent_id,
                        row.epoch,
                        row.binding_id,
                        row.source_end,
                    )
                await self._store.retire_ended_launch(incarnation, row.spec())
                continue
            if row.locator is None or row.source_end is None:
                logger.warning(
                    "cannot close ended record binding for agent {} epoch {} (binding {}): "
                    "missing {}",
                    row.agent_id,
                    row.epoch,
                    row.binding_id,
                    "record watermark" if row.locator is None else "epoch source_end",
                )
                continue
            floor = max(row.complete_position or 0, row.handoff_end or 0)
            if row.source_end < floor:
                logger.warning(
                    "cannot close ended record binding for agent {} epoch {} (binding {}): "
                    "source_end={} precedes watermark={}",
                    row.agent_id,
                    row.epoch,
                    row.binding_id,
                    row.source_end,
                    floor,
                )
                continue
            try:
                end_cut = await asyncio.to_thread(
                    pin_cut, Path(row.locator), row.source_end, self._budget
                )
            except (OSError, SourceUnprovenError, RecordReadBudgetError) as exc:
                logger.warning(
                    "cannot close ended record binding for agent {} epoch {} (binding {}): {}",
                    row.agent_id,
                    row.epoch,
                    row.binding_id,
                    exc,
                )
                continue
            await self._store.close(incarnation, row.spec(), {RECORD: end_cut})

    async def reserve(
        self,
        incarnation: RuntimeIncarnation,
        machine: str,
        harness: Harness,
    ) -> None:
        if harness is Harness.MEIVA:
            return
        await self._ensure_open_binding(incarnation, machine, harness, reserve_fresh=True)

    async def ensure_current(self, incarnation: RuntimeIncarnation, machine: str) -> None:
        await self._ensure_open_binding(incarnation, machine, None, reserve_fresh=False)

    async def _ensure_open_binding(
        self,
        incarnation: RuntimeIncarnation,
        machine: str,
        harness: Harness | None,
        *,
        reserve_fresh: bool,
    ) -> None:
        agent_id = incarnation.agent_id
        async with self._store.pool.connection() as conn:
            if not await available(conn):
                return
            row = await self._load_open_epoch(conn, agent_id, harness)
        if row is None:
            if harness is not None:
                logger.warning(
                    "record launch reserve skipped for agent {} harness {}: "
                    "no open harness epoch found",
                    agent_id,
                    harness.value,
                )
            return
        if row.harness == Harness.MEIVA.value or row.has_binding:
            return
        epoch_harness = Harness(row.harness)
        try:
            stored = await asyncio.to_thread(self._registry.load, agent_id, harness=row.harness)
        except (OSError, TypeError, ValueError) as exc:
            _log_registry_failure(agent_id, exc)
            return
        if stored is None:
            if row.session_id is not None:
                logger.warning(
                    "record launch reserve deferred for agent {} epoch {} harness {}: "
                    "epoch expects session {} but local registry has no record",
                    agent_id,
                    row.seq,
                    row.harness,
                    row.session_id,
                )
                return
            if not reserve_fresh:
                return
            ref = (
                fork_floor_path(self._home, agent_id, epoch_harness)
                if row.forked and row.seq == 0
                else None
            )
            spec = BindingSpec(
                self._new_id(),
                agent_id,
                row.seq,
                None,
                row.harness,
                machine,
                row.placement_revision,
                1,
                None if ref is None else str(ref),
            )
            _ = await self._store.register(incarnation, spec, writer_closed=True)
            return
        await self._register_existing_session(
            incarnation,
            machine,
            row,
            epoch_harness,
            stored,
            reserve_fresh=reserve_fresh,
        )

    async def _load_open_epoch(
        self,
        conn: AsyncConnection,
        agent_id: int,
        harness: Harness | None,
    ) -> _OpenEpoch | None:
        if harness is not None:
            return await aquery_one(
                conn,
                _OpenEpoch,
                """
                SELECT e.seq, e.harness, e.session_id, e.source_start,
                       m.fork_source_agent_id IS NOT NULL AS forked,
                       COALESCE((to_jsonb(m)->>'transfer_revision')::bigint, 0) AS placement_revision,
                       EXISTS (
                           SELECT 1 FROM runtime_record_bindings b
                           WHERE b.agent_id=e.agent_id AND b.epoch=e.seq
                       ) AS has_binding
                FROM agent_harness_epochs e JOIN agents_meta m ON m.id=e.agent_id
                WHERE e.agent_id=%s AND e.harness=%s AND e.ended_at IS NULL
                """,
                (agent_id, harness.value),
            )
        return await aquery_one(
            conn,
            _OpenEpoch,
            """
            SELECT e.seq, e.harness, e.session_id, e.source_start,
                   m.fork_source_agent_id IS NOT NULL AS forked,
                   COALESCE((to_jsonb(m)->>'transfer_revision')::bigint, 0) AS placement_revision,
                   EXISTS (
                       SELECT 1 FROM runtime_record_bindings b
                       WHERE b.agent_id=e.agent_id AND b.epoch=e.seq
                   ) AS has_binding
            FROM agent_harness_epochs e JOIN agents_meta m ON m.id=e.agent_id
            WHERE e.agent_id=%s AND e.ended_at IS NULL
            """,
            (agent_id,),
        )

    def _validate_existing_session(
        self, agent_id: int, row: _OpenEpoch, stored: SessionRecord
    ) -> bool:
        try:
            if stored.agent_id != agent_id or stored.harness != row.harness:
                logger.warning(
                    "record launch reserve skipped for agent {} epoch {} harness {}: "
                    "local registry record belongs to agent {} harness {}",
                    agent_id,
                    row.seq,
                    row.harness,
                    stored.agent_id,
                    stored.harness,
                )
                return False
            validate_session_id(stored.session_id)
        except ValueError as exc:
            _log_registry_failure(agent_id, exc)
            return False
        if row.session_id is not None and stored.session_id != row.session_id:
            logger.warning(
                "record launch reserve skipped for agent {} epoch {} harness {}: "
                "epoch session_id {} disagrees with local registry session_id {}",
                agent_id,
                row.seq,
                row.harness,
                row.session_id,
                stored.session_id,
            )
            return False
        return True

    async def _reserve_pending_session(
        self,
        incarnation: RuntimeIncarnation,
        machine: str,
        row: _OpenEpoch,
        epoch_harness: Harness,
        stored: SessionRecord,
    ) -> None:
        agent_id = incarnation.agent_id
        ref = (
            fork_floor_path(self._home, agent_id, epoch_harness)
            if row.forked and row.seq == 0
            else None
        )
        pending = BindingSpec(
            self._new_id(),
            agent_id,
            row.seq,
            None,
            row.harness,
            machine,
            row.placement_revision,
            stored.generation,
            None if ref is None else str(ref),
        )
        _ = await self._store.register(incarnation, pending, writer_closed=True)
        await self._store.identify_launch(
            incarnation, replace(pending, session_id=stored.session_id)
        )

    async def _register_existing_session(
        self,
        incarnation: RuntimeIncarnation,
        machine: str,
        row: _OpenEpoch,
        epoch_harness: Harness,
        stored: SessionRecord,
        *,
        reserve_fresh: bool,
    ) -> None:
        agent_id = incarnation.agent_id
        if not self._validate_existing_session(agent_id, row, stored):
            return
        local = await asyncio.to_thread(self._locate_safe, agent_id, stored)
        if local is None or not local.record.is_file():
            if (row.source_start or 0) > 0:
                logger.warning(
                    "record launch reserve deferred for agent {} epoch {} harness {} session {}: "
                    "record file missing on disk for source_start={}",
                    agent_id,
                    row.seq,
                    row.harness,
                    stored.session_id,
                    row.source_start,
                )
            elif reserve_fresh:
                await self._reserve_pending_session(
                    incarnation, machine, row, epoch_harness, stored
                )
            return
        main_identity = f"{row.harness}:{stored.session_id}"
        async with self._store.pool.connection() as conn:
            prior = await prior_range(conn, agent_id, machine, main_identity, str(local.record))
        spec = BindingSpec(
            self._new_id(),
            agent_id,
            row.seq,
            stored.session_id,
            row.harness,
            machine,
            row.placement_revision,
            stored.generation,
            None if local.fork_floor_ref is None else str(local.fork_floor_ref),
        )
        registration = await asyncio.to_thread(
            self._build_sources_safe,
            spec,
            stored,
            local,
            source_start=row.source_start,
            prior=prior,
        )
        if registration is None:
            return
        attached, sources = registration
        _ = await self._store.register(incarnation, attached, sources=sources, writer_closed=True)

    async def attach(self, incarnation: RuntimeIncarnation, machine: str) -> None:
        async with self._store.pool.connection() as conn:
            if not await available(conn):
                return
            row = await aquery_one(
                conn,
                _LaunchRow,
                sql.SQL("""
                SELECT {}, e.source_start
                FROM runtime_record_bindings b
                JOIN agent_harness_epochs e ON (e.agent_id,e.seq)=(b.agent_id,b.epoch)
                WHERE b.agent_id=%s AND b.machine=%s AND b.state='launch_pending'
                  AND e.ended_at IS NULL
                """).format(sql.SQL(_COLUMNS)),
                (incarnation.agent_id, machine),
            )
        if row is None:
            return
        spec = row.spec()
        record = await asyncio.to_thread(self._matching_record, spec)
        if record is None:
            return
        if spec.session_id is None:
            spec = replace(spec, session_id=record.session_id)
            await self._store.identify_launch(incarnation, spec)
        local = await asyncio.to_thread(self._locate_safe, spec.agent_id, record)
        if local is None:
            return
        ref = None if local.fork_floor_ref is None else str(local.fork_floor_ref)
        if spec.clone_floor_ref != ref:
            logger.warning(
                "record launch attach deferred for agent {} epoch {} harness {}: "
                "clone_floor_ref mismatch ({!r} != {!r})",
                spec.agent_id,
                spec.epoch,
                spec.harness,
                spec.clone_floor_ref,
                ref,
            )
            return
        main_identity = f"{spec.harness}:{record.session_id}"
        async with self._store.pool.connection() as conn:
            prior = await prior_range(
                conn,
                spec.agent_id,
                spec.machine,
                main_identity,
                str(local.record),
                exclude_binding_id=spec.binding_id,
            )
        registration = await asyncio.to_thread(
            self._build_sources_safe,
            spec,
            record,
            local,
            source_start=row.source_start,
            prior=prior,
        )
        if registration is not None:
            attached, sources = registration
            _ = await self._store.register(
                incarnation, attached, sources=sources, writer_closed=True
            )

    async def wake_ids(self, machine: str, *, limit: int, interval_s: float) -> list[int]:
        async with async_write_transaction(self._store.pool) as conn:
            if not await available(conn):
                return []
            due = await aquery_all(
                conn,
                _LaunchRow,
                sql.SQL("""
                WITH due AS (
                    SELECT b.binding_id FROM runtime_record_bindings b
                    JOIN agents_meta m ON m.id=b.agent_id
                    JOIN agent_harness_epochs e ON (e.agent_id,e.seq)=(b.agent_id,b.epoch)
                    WHERE b.machine=%s AND b.state='launch_pending' AND e.ended_at IS NULL
                      AND m.machine=b.machine AND m.status IN ('idling','running')
                      AND b.next_check_at <= statement_timestamp()
                    ORDER BY b.next_check_at,b.binding_id LIMIT %s
                    FOR UPDATE OF b SKIP LOCKED
                )
                UPDATE runtime_record_bindings b
                SET next_check_at=statement_timestamp() + %s * interval '1 second'
                FROM due, agent_harness_epochs e
                WHERE b.binding_id=due.binding_id AND (e.agent_id,e.seq)=(b.agent_id,b.epoch)
                RETURNING {}, e.source_start
                """).format(sql.SQL(_COLUMNS)),
                (machine, limit, interval_s),
            )
            ended = await aquery_all(
                conn,
                _AgentId,
                """
                WITH due AS (
                    SELECT b.binding_id FROM runtime_record_bindings b
                    JOIN agents_meta m ON m.id=b.agent_id
                    JOIN agent_harness_epochs e ON (e.agent_id,e.seq)=(b.agent_id,b.epoch)
                    WHERE b.machine=%s AND b.state IN ('active','launch_pending')
                      AND e.ended_at IS NOT NULL
                      AND m.machine=b.machine AND m.status IN ('idling','running')
                      AND b.next_check_at <= statement_timestamp()
                    ORDER BY b.next_check_at,b.binding_id LIMIT %s
                    FOR UPDATE OF b SKIP LOCKED
                )
                UPDATE runtime_record_bindings b
                SET next_check_at=statement_timestamp() + %s * interval '1 second'
                FROM due WHERE b.binding_id=due.binding_id RETURNING b.agent_id
                """,
                (machine, limit, interval_s),
            )
            unbound = await aquery_all(
                conn,
                _UnboundEpoch,
                """
                SELECT e.agent_id, e.seq, e.harness, e.session_id
                FROM agent_harness_epochs e
                JOIN agents_meta m ON m.id=e.agent_id
                WHERE m.machine=%s AND m.status IN ('idling','running')
                  AND e.ended_at IS NULL AND e.harness<>'meiva'
                  AND e.session_id IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM runtime_record_bindings b
                      WHERE b.agent_id=e.agent_id AND b.epoch=e.seq
                  )
                ORDER BY e.agent_id LIMIT %s
                """,
                (machine, limit),
            )
        ready_launches = await asyncio.to_thread(self._ready, due)
        ready_unbound = await asyncio.to_thread(self._ready_unbound, unbound)
        return list(
            dict.fromkeys((*ready_launches, *(row.agent_id for row in ended), *ready_unbound))
        )

    def _ready(self, due: list[_LaunchRow]) -> list[int]:
        ready: list[int] = []
        for row in due:
            spec = row.spec()
            record = self._matching_record(spec)
            if record is not None and (spec.session_id is None or self._locate_ready(spec, record)):
                ready.append(spec.agent_id)
        return ready

    def _ready_unbound(self, epochs: list[_UnboundEpoch]) -> list[int]:
        ready: list[int] = []
        for epoch in epochs:
            try:
                record = self._registry.load(epoch.agent_id, harness=epoch.harness)
                if record is None:
                    continue
                if epoch.session_id is not None and record.session_id != epoch.session_id:
                    continue
                local = locate_session(record, environ=self._environ, meiva_home=self._home)
                if local is not None and local.record.is_file():
                    ready.append(epoch.agent_id)
            except (OSError, TypeError, ValueError) as exc:
                _log_registry_failure(epoch.agent_id, exc)
        return ready

    def _locate_ready(self, spec: BindingSpec, record: SessionRecord) -> bool:
        local = self._locate_safe(spec.agent_id, record)
        if local is None or not local.record.is_file():
            return False
        ref = None if local.fork_floor_ref is None else str(local.fork_floor_ref)
        return spec.clone_floor_ref == ref

    def _locate_safe(self, agent_id: int, record: SessionRecord) -> LocalSessionSources | None:
        try:
            return locate_session(record, environ=self._environ, meiva_home=self._home)
        except (OSError, TypeError, ValueError) as exc:
            _log_registry_failure(agent_id, exc)
            return None

    def _matching_record(self, spec: BindingSpec) -> SessionRecord | None:
        try:
            record = self._registry.load(spec.agent_id, harness=spec.harness)
            if record is not None and _matches_launch(record, spec):
                validate_session_id(record.session_id)
                return record
        except (OSError, TypeError, ValueError) as exc:
            _log_registry_failure(spec.agent_id, exc)
        return None

    def _build_sources_safe(
        self,
        spec: BindingSpec,
        record: SessionRecord,
        local: LocalSessionSources,
        *,
        source_start: int | None,
        prior: PriorRange | None,
    ) -> tuple[BindingSpec, tuple[SourceRegistration, ...]] | None:
        try:
            return self._build_sources(spec, record, local, source_start=source_start, prior=prior)
        except (OSError, TypeError, ValueError, SourceUnprovenError, RecordReadBudgetError) as exc:
            logger.warning(
                "record binding registration deferred for agent {} epoch {} harness {}: {}",
                spec.agent_id,
                spec.epoch,
                spec.harness,
                exc,
            )
            return None

    def _build_sources(
        self,
        spec: BindingSpec,
        record: SessionRecord,
        local: LocalSessionSources,
        *,
        source_start: int | None,
        prior: PriorRange | None,
    ) -> tuple[BindingSpec, tuple[SourceRegistration, ...]] | None:
        start_offset = max(local.fork_floor or 0, source_start or 0)
        prior_end_offset: int | None = None
        if prior is not None:
            if prior.range_end is None:
                logger.warning(
                    "record binding registration blocked for agent {} epoch {} harness {} "
                    "session {}: prior binding on same file has no range_end",
                    spec.agent_id,
                    spec.epoch,
                    spec.harness,
                    record.session_id,
                )
                return None
            if prior.range_end > start_offset:
                if source_start is None:
                    start_offset = prior.range_end
                else:
                    logger.warning(
                        "record binding registration blocked for agent {} epoch {} harness {} "
                        "session {}: source_start={} precedes prior range_end={}",
                        spec.agent_id,
                        spec.epoch,
                        spec.harness,
                        record.session_id,
                        source_start,
                        prior.range_end,
                    )
                    return None
            if prior.range_end < start_offset:
                prior_end_offset = prior.range_end
        if start_offset == 0 and prior_end_offset is None:
            start = ZERO_CUT
            prior_end = None
        else:
            positions = (
                {start_offset} if prior_end_offset is None else {start_offset, prior_end_offset}
            )
            cuts = pin_cuts(local.record, positions, self._budget)
            start = cuts[start_offset]
            prior_end = None if prior_end_offset is None else cuts[prior_end_offset]
        attached = replace(spec, session_id=record.session_id)
        main = SourceRegistration(
            RECORD,
            f"{spec.harness}:{record.session_id}",
            local.record,
            record.session_id,
            start,
            start,
            start,
            prior_end=prior_end,
        )
        sidecars = tuple(
            SourceRegistration(
                kind,
                f"{main.identity}:{kind}",
                path,
                main.revision,
                ZERO_CUT,
                ZERO_CUT,
                ZERO_CUT,
            )
            for kind, path in ((TIMING, local.timing), (LEDGER, local.input_ledger))
            if path is not None
        )
        return attached, (main, *sidecars)


def _matches_launch(record: SessionRecord, spec: BindingSpec) -> bool:
    if record.agent_id != spec.agent_id or record.harness != spec.harness:
        return False
    if spec.session_id is None:
        return record.generation == spec.process_generation
    return record.session_id == spec.session_id and record.generation >= spec.process_generation


def _log_registry_failure(agent_id: int, exc: Exception) -> None:
    logger.warning("record launch registry deferred for agent {}: {}", agent_id, type(exc).__name__)
