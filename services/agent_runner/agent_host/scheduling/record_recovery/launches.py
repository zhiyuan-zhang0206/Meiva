# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from uuid import UUID

from psycopg import AsyncConnection, sql

from base.agents.history.transcript_timeline.record.fork_floor import fork_floor_path
from base.api_contracts.agent_contract import Harness
from base.clock import Timers
from base.db.rows import aquery_all, aquery_one
from base.db.transaction import async_write_transaction
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import RecordReadBudgetError
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    available,
    prior_range,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ReadBudget,
    SourceUnprovenError,
    pin_cut_at_or_before,
)
from services.agent_runner.agent_host.scheduling.record_recovery.launch_sources import (
    EndedBindingRow,
    EndedWakeRow,
    LaunchBindingRow,
    OpenEpochRow,
    RetryBackoff,
    SkippedEndedEpochRow,
    UnboundEpochRow,
    build_launch_sources_safe,
    log_registry_failure,
    matches_launch,
)
from services.agent_runner.agent_host.scheduling.record_recovery.locators import (
    LocalSessionSources,
    locate_session,
    validate_session_id,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import RECORD, BindingSpec
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore

_COLUMNS = """
    b.binding_id,b.agent_id,b.epoch,b.session_id,b.harness,b.machine,
    b.placement_revision,b.process_generation,b.clone_floor_ref
"""
_TRANSIENT_SOURCE_CHANGE = "changed while it was being read"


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
        timers: Timers | None = None,
    ) -> None:
        self._store = store
        self._registry = registry
        self._home = home
        self._environ = environ
        self._budget = budget
        self._new_id = new_id
        self._backoff = RetryBackoff(timers)
        self._warned_skipped: set[tuple[int, int]] = set()

    def set_timers(self, timers: Timers) -> None:
        self._backoff.set_timers(timers)

    async def close_ended(self, incarnation: RuntimeIncarnation, machine: str) -> None:
        async with self._store.pool.connection() as conn:
            if not await available(conn):
                return
            ended = await aquery_all(
                conn,
                EndedBindingRow,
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
            skipped = await aquery_all(
                conn,
                SkippedEndedEpochRow,
                """
                SELECT e.seq, e.harness, e.source_start, e.source_end
                FROM agent_harness_epochs e
                WHERE e.agent_id=%s AND e.ended_at IS NOT NULL AND e.harness<>'meiva'
                  AND e.source_start IS NOT NULL AND e.source_end IS NOT NULL
                  AND e.source_start < e.source_end
                  AND e.seq >= COALESCE(
                      (SELECT MIN(b2.epoch) FROM runtime_record_bindings b2
                       WHERE b2.agent_id=e.agent_id),
                      0
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM runtime_record_bindings b
                      WHERE b.agent_id=e.agent_id AND b.epoch=e.seq
                  )
                ORDER BY e.seq
                """,
                (incarnation.agent_id,),
            )
        for item in skipped:
            key = (incarnation.agent_id, item.seq)
            if key not in self._warned_skipped:
                if len(self._warned_skipped) >= 2048:
                    self._warned_skipped.clear()
                self._warned_skipped.add(key)
                logger.warning(
                    "skipping ended unbound external epoch {} for agent {} "
                    "(harness={}, bytes=[{}, {})); later epochs continue normally",
                    item.seq,
                    incarnation.agent_id,
                    item.harness,
                    item.source_start,
                    item.source_end,
                )
        for row in ended:
            await self._close_ended_row(incarnation, row)

    async def _close_ended_row(self, incarnation: RuntimeIncarnation, row: EndedBindingRow) -> None:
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
            self._backoff.clear("close", row.agent_id, row.epoch)
            return
        floor = max(row.complete_position or 0, row.handoff_end or 0)
        if row.locator is None or row.source_end is None:
            reason = "missing_record_watermark" if row.locator is None else "missing_source_end"
            await self._abandon_ended_row(incarnation, row, floor, reason)
            return
        if row.source_end < floor:
            await self._abandon_ended_row(
                incarnation, row, floor, f"source_end={row.source_end}_precedes_watermark={floor}"
            )
            return
        await self._pin_and_close_row(incarnation, row, row.locator, row.source_end, floor)

    async def _pin_and_close_row(
        self,
        incarnation: RuntimeIncarnation,
        row: EndedBindingRow,
        locator: str,
        source_end: int,
        floor: int,
    ) -> None:
        try:
            end_cut = await asyncio.to_thread(
                pin_cut_at_or_before, Path(locator), source_end, self._budget
            )
        except FileNotFoundError:
            await self._abandon_ended_row(incarnation, row, floor, "file_missing")
            return
        except SourceUnprovenError as exc:
            if _TRANSIENT_SOURCE_CHANGE in str(exc):
                logger.warning(
                    "deferring ended record binding close for agent {} epoch {} (binding {}): {}",
                    row.agent_id,
                    row.epoch,
                    row.binding_id,
                    exc,
                )
                self._backoff.record("close", row.agent_id, row.epoch)
                return
            await self._abandon_ended_row(incarnation, row, floor, str(exc))
            return
        except (OSError, RecordReadBudgetError) as exc:
            logger.warning(
                "deferring ended record binding close for agent {} epoch {} (binding {}): {}",
                row.agent_id,
                row.epoch,
                row.binding_id,
                exc,
            )
            self._backoff.record("close", row.agent_id, row.epoch)
            return
        if end_cut.position < floor:
            await self._abandon_ended_row(
                incarnation,
                row,
                floor,
                f"snapped_end={end_cut.position}_precedes_watermark={floor}",
            )
            return
        if end_cut.position < source_end:
            logger.warning(
                "ended record binding for agent {} epoch {} (binding {}) source_end={} landed "
                "mid-line; closing at last complete line boundary {} (dropping bytes [{}, {}))",
                row.agent_id,
                row.epoch,
                row.binding_id,
                source_end,
                end_cut.position,
                end_cut.position,
                source_end,
            )
        await self._store.close(incarnation, row.spec(), {RECORD: end_cut})
        self._backoff.clear("close", row.agent_id, row.epoch)

    async def _abandon_ended_row(
        self,
        incarnation: RuntimeIncarnation,
        row: EndedBindingRow,
        floor: int,
        reason: str,
    ) -> None:
        lost_range = f"[{floor}, {row.source_end})"
        logger.warning(
            "closing unlocatable ended record binding for agent {} epoch {} (binding {}) "
            "with lost byte range {}: {}",
            row.agent_id,
            row.epoch,
            row.binding_id,
            lost_range,
            reason,
        )
        await self._store.close_unlocatable(
            incarnation,
            row.spec(),
            observation=f"closed-unlocatable lost={lost_range} reason={reason}",
        )
        self._backoff.clear("close", row.agent_id, row.epoch)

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
        try:
            epoch_harness = Harness(row.harness)
        except ValueError:
            logger.warning(
                "record binding skipped for agent {} epoch {}: unsupported harness {!r}",
                agent_id,
                row.seq,
                row.harness,
            )
            self._backoff.record("unbound", agent_id, row.seq)
            return
        try:
            stored = await asyncio.to_thread(self._registry.load, agent_id, harness=row.harness)
        except (OSError, TypeError, ValueError) as exc:
            log_registry_failure(agent_id, exc)
            self._backoff.record("unbound", agent_id, row.seq)
            return
        if stored is None:
            await self._reserve_when_no_registry(
                incarnation, machine, row, epoch_harness, reserve_fresh=reserve_fresh
            )
            return
        await self._register_existing_session(
            incarnation,
            machine,
            row,
            epoch_harness,
            stored,
            reserve_fresh=reserve_fresh,
        )

    async def _reserve_when_no_registry(
        self,
        incarnation: RuntimeIncarnation,
        machine: str,
        row: OpenEpochRow,
        epoch_harness: Harness,
        *,
        reserve_fresh: bool,
    ) -> None:
        agent_id = incarnation.agent_id
        if row.session_id is not None:
            logger.warning(
                "record launch reserve deferred for agent {} epoch {} harness {}: "
                "epoch expects session {} but local registry has no record",
                agent_id,
                row.seq,
                row.harness,
                row.session_id,
            )
            self._backoff.record("unbound", agent_id, row.seq)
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
        self._backoff.clear("unbound", agent_id, row.seq)

    async def _load_open_epoch(
        self,
        conn: AsyncConnection,
        agent_id: int,
        harness: Harness | None,
    ) -> OpenEpochRow | None:
        if harness is not None:
            return await aquery_one(
                conn,
                OpenEpochRow,
                """
                SELECT e.seq, e.harness, e.session_id, e.source_start,
                       m.fork_source_agent_id IS NOT NULL AS forked,
                       COALESCE((to_jsonb(m)->>'transfer_revision')::bigint, 0) AS placement_revision,
                       EXISTS (
                           SELECT 1 FROM runtime_record_bindings b
                           WHERE b.agent_id=e.agent_id AND b.epoch=e.seq
                             AND b.state IN ('launch_pending', 'active', 'recovering')
                       ) AS has_binding
                FROM agent_harness_epochs e JOIN agents_meta m ON m.id=e.agent_id
                WHERE e.agent_id=%s AND e.harness=%s AND e.ended_at IS NULL
                """,
                (agent_id, harness.value),
            )
        return await aquery_one(
            conn,
            OpenEpochRow,
            """
            SELECT e.seq, e.harness, e.session_id, e.source_start,
                   m.fork_source_agent_id IS NOT NULL AS forked,
                   COALESCE((to_jsonb(m)->>'transfer_revision')::bigint, 0) AS placement_revision,
                   EXISTS (
                       SELECT 1 FROM runtime_record_bindings b
                       WHERE b.agent_id=e.agent_id AND b.epoch=e.seq
                         AND b.state IN ('launch_pending', 'active', 'recovering')
                   ) AS has_binding
            FROM agent_harness_epochs e JOIN agents_meta m ON m.id=e.agent_id
            WHERE e.agent_id=%s AND e.ended_at IS NULL
            """,
            (agent_id,),
        )

    def _validate_existing_session(
        self, agent_id: int, row: OpenEpochRow, stored: SessionRecord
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
            log_registry_failure(agent_id, exc)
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
        row: OpenEpochRow,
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
        self._backoff.clear("unbound", agent_id, row.seq)

    async def _register_existing_session(
        self,
        incarnation: RuntimeIncarnation,
        machine: str,
        row: OpenEpochRow,
        epoch_harness: Harness,
        stored: SessionRecord,
        *,
        reserve_fresh: bool,
    ) -> None:
        agent_id = incarnation.agent_id
        if not self._validate_existing_session(agent_id, row, stored):
            self._backoff.record("unbound", agent_id, row.seq)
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
                self._backoff.record("unbound", agent_id, row.seq)
            elif reserve_fresh:
                await self._reserve_pending_session(
                    incarnation, machine, row, epoch_harness, stored
                )
            else:
                self._backoff.record("unbound", agent_id, row.seq)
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
            build_launch_sources_safe,
            spec,
            stored,
            local,
            self._budget,
            source_start=row.source_start,
            prior=prior,
            existing_session=True,
        )
        if registration is None:
            self._backoff.record("unbound", agent_id, row.seq)
            return
        attached, sources = registration
        _ = await self._store.register(incarnation, attached, sources=sources, writer_closed=True)
        self._backoff.clear("unbound", agent_id, row.seq)

    async def attach(self, incarnation: RuntimeIncarnation, machine: str) -> None:
        async with self._store.pool.connection() as conn:
            if not await available(conn):
                return
            row = await aquery_one(
                conn,
                LaunchBindingRow,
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
        record = await asyncio.to_thread(self._matching_record, spec, warn_mismatch=True)
        if record is None:
            return
        if spec.session_id is None:
            spec = replace(spec, session_id=record.session_id)
            await self._store.identify_launch(incarnation, spec)
        local = await asyncio.to_thread(self._locate_safe, spec.agent_id, record)
        if local is None or not local.record.is_file():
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
            self._backoff.record("attach", spec.agent_id, spec.epoch)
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
            build_launch_sources_safe,
            spec,
            record,
            local,
            self._budget,
            source_start=row.source_start,
            prior=prior,
            existing_session=False,
        )
        if registration is None:
            self._backoff.record("attach", spec.agent_id, spec.epoch)
            return
        attached, sources = registration
        _ = await self._store.register(incarnation, attached, sources=sources, writer_closed=True)
        self._backoff.clear("attach", spec.agent_id, spec.epoch)

    async def wake_ids(self, machine: str, *, limit: int, interval_s: float) -> list[int]:
        async with async_write_transaction(self._store.pool) as conn:
            if not await available(conn):
                return []
            due = await aquery_all(
                conn,
                LaunchBindingRow,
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
                EndedWakeRow,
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
                FROM due WHERE b.binding_id=due.binding_id RETURNING b.agent_id, b.epoch
                """,
                (machine, limit, interval_s),
            )
            unbound = await aquery_all(
                conn,
                UnboundEpochRow,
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
                        AND b.state IN ('launch_pending', 'active', 'recovering')
                  )
                ORDER BY e.agent_id LIMIT %s
                """,
                (machine, limit),
            )
        due_eligible = [
            row for row in due if not self._backoff.is_backed_off("attach", row.agent_id, row.epoch)
        ]
        ended_eligible = [
            row.agent_id
            for row in ended
            if not self._backoff.is_backed_off("close", row.agent_id, row.epoch)
        ]
        unbound_eligible = [
            ep for ep in unbound if not self._backoff.is_backed_off("unbound", ep.agent_id, ep.seq)
        ]
        ready_launches = await asyncio.to_thread(self._ready, due_eligible)
        ready_unbound = await asyncio.to_thread(self._ready_unbound, unbound_eligible)
        return list(dict.fromkeys((*ready_launches, *ended_eligible, *ready_unbound)))

    def _ready(self, due: list[LaunchBindingRow]) -> list[int]:
        ready: list[int] = []
        for row in due:
            spec = row.spec()
            record = self._matching_record(spec, warn_mismatch=False)
            if record is not None and (
                spec.session_id is None or self._locate_ready(spec, record, row.source_start)
            ):
                ready.append(spec.agent_id)
        return ready

    def _ready_unbound(self, epochs: list[UnboundEpochRow]) -> list[int]:
        ready: list[int] = []
        for epoch in epochs:
            try:
                record = self._registry.load(epoch.agent_id, harness=epoch.harness)
                if record is None or (
                    epoch.session_id is not None and record.session_id != epoch.session_id
                ):
                    self._backoff.record("unbound", epoch.agent_id, epoch.seq)
                    continue
                local = locate_session(record, environ=self._environ, meiva_home=self._home)
                if local is not None and local.record.is_file():
                    ready.append(epoch.agent_id)
                else:
                    self._backoff.record("unbound", epoch.agent_id, epoch.seq)
            except (OSError, TypeError, ValueError) as exc:
                log_registry_failure(epoch.agent_id, exc)
                self._backoff.record("unbound", epoch.agent_id, epoch.seq)
        return ready

    def _locate_ready(
        self, spec: BindingSpec, record: SessionRecord, source_start: int | None
    ) -> bool:
        local = self._locate_safe(spec.agent_id, record)
        if local is None or not local.record.is_file():
            return False
        ref = None if local.fork_floor_ref is None else str(local.fork_floor_ref)
        if spec.clone_floor_ref != ref:
            return False
        try:
            return local.record.stat().st_size >= max(local.fork_floor or 0, source_start or 0)
        except OSError:
            return False

    def _locate_safe(self, agent_id: int, record: SessionRecord) -> LocalSessionSources | None:
        try:
            return locate_session(record, environ=self._environ, meiva_home=self._home)
        except (OSError, TypeError, ValueError) as exc:
            log_registry_failure(agent_id, exc)
            return None

    def _matching_record(self, spec: BindingSpec, *, warn_mismatch: bool) -> SessionRecord | None:
        try:
            record = self._registry.load(spec.agent_id, harness=spec.harness)
            if record is None:
                return None
            if matches_launch(record, spec):
                validate_session_id(record.session_id)
                return record
            if warn_mismatch:
                logger.warning(
                    "record launch attach deferred for agent {} epoch {} harness {}: "
                    "registry record (session={}, gen={}) does not match pending launch "
                    "(session={}, gen={})",
                    spec.agent_id,
                    spec.epoch,
                    spec.harness,
                    record.session_id,
                    record.generation,
                    spec.session_id,
                    spec.process_generation,
                )
        except (OSError, TypeError, ValueError) as exc:
            log_registry_failure(spec.agent_id, exc)
        return None
