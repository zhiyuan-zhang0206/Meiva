# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from uuid import UUID

from psycopg import AsyncConnection, sql

from agent.ownership.inbound import RuntimeOwnershipLostError
from base.agents.epochs.model import RecordExtent
from base.agents.epochs.session_facts import (
    block_session_resumes,
    read_session_facts,
    release_session_resumes,
    session_is_blocked,
)
from base.agents.history.transcript_timeline.record.fork_floor import fork_floor_path
from base.api_contracts.agent_contract import Harness
from base.clock import Timers
from base.db.rows import aquery_all, aquery_one
from base.db.transaction import async_write_transaction
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    available,
    prior_range,
    timeline_streams_available,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ReadBudget,
    complete_end_position,
)
from services.agent_runner.agent_host.scheduling.record_recovery.launch_sources import (
    LaunchBindingRow,
    OpenEpochRow,
    UnboundBackoff,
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
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    BindingSpec,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore

_COLUMNS = """
    b.binding_id,b.agent_id,b.epoch,b.session_id,b.harness,b.machine,
    b.placement_revision,b.process_generation,b.clone_floor_ref
"""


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
        self._backoff = UnboundBackoff(timers)

    def set_timers(self, timers: Timers) -> None:
        self._backoff.set_timers(timers)

    async def block_resume(
        self, owner: RuntimeIncarnation, harness: str, *, timeout: float
    ) -> tuple[str, ...] | None:
        lease = owner.write_lease
        if lease is None or lease.epoch is None or lease.harness != harness:
            return ()
        record = await asyncio.to_thread(self._registry.load, owner.agent_id, harness=harness)
        sessions = {lease.session_id, record.session_id if record is not None else None}
        return await block_session_resumes(
            self._store.pool,
            owner,
            tuple(sorted(session for session in sessions if session is not None)),
            lock_timeout=timeout,
        )

    async def release_resume(
        self, owner: RuntimeIncarnation, sessions: tuple[str, ...], *, timeout: float
    ) -> None:
        await release_session_resumes(self._store.pool, owner, sessions, lock_timeout=timeout)

    async def _load_resumable(self, agent_id: int, harness: str) -> SessionRecord | None:
        stored = await asyncio.to_thread(self._registry.load, agent_id, harness=harness)
        if stored is not None and await session_is_blocked(
            self._store.pool, agent_id, harness, stored.session_id
        ):
            return None
        return stored

    async def resolve_switch_session(
        self, spec: BindingSpec
    ) -> tuple[BindingSpec, SessionRecord | None]:
        stored = await self._load_resumable(spec.agent_id, spec.harness)
        if stored is None:
            return spec, None
        if (stored.agent_id, stored.harness) != (spec.agent_id, spec.harness):
            raise ValueError("switch target registry record belongs to another agent or harness")
        validate_session_id(stored.session_id)
        return replace(
            spec, session_id=stored.session_id, process_generation=stored.generation
        ), stored

    async def sample_switch_start(
        self, spec: BindingSpec, record: SessionRecord
    ) -> tuple[BindingSpec, RecordExtent | None, LocalSessionSources | None]:
        local = await asyncio.to_thread(
            locate_session, record, environ=self._environ, meiva_home=self._home
        )
        if local is not None:
            try:
                end = await asyncio.to_thread(complete_end_position, local.record)
            except FileNotFoundError:
                logger.debug("Switch target record has not appeared for agent {}", spec.agent_id)
            else:
                ref = None if local.fork_floor_ref is None else str(local.fork_floor_ref)
                return (
                    replace(spec, clone_floor_ref=ref),
                    RecordExtent(record.session_id, end),
                    local,
                )
        async with self._store.pool.connection() as conn:
            prior = await prior_range(
                conn,
                spec.agent_id,
                spec.machine,
                f"{spec.harness}:{record.session_id}",
                "",
            )
        extent = None if prior is None else RecordExtent(record.session_id, prior.effective_end)
        return spec, extent, None

    async def prove_switch_start(
        self,
        spec: BindingSpec,
        record: SessionRecord,
        extent: RecordExtent,
        local: LocalSessionSources,
    ) -> tuple[BindingSpec, tuple[SourceRegistration, ...]]:
        async with self._store.pool.connection() as conn:
            prior = await prior_range(
                conn,
                spec.agent_id,
                spec.machine,
                f"{spec.harness}:{record.session_id}",
                str(local.record),
            )
        registration = await asyncio.to_thread(
            build_launch_sources_safe,
            spec,
            record,
            local,
            self._budget,
            source_start=extent.offset,
            prior=prior,
            session_new_in_epoch=False,
        )
        return registration if registration is not None else (spec, ())

    async def attached_to(
        self,
        incarnation: RuntimeIncarnation,
        machine: str,
        harness: Harness,
        session_id: str,
        process_generation: int,
    ) -> bool:
        lease = incarnation.write_lease
        if lease is None or lease.epoch is None or lease.harness != harness.value:
            return False
        async with self._store.pool.connection() as conn:
            if not await available(conn):
                return False
            cursor = await conn.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM agents_meta m
                    JOIN agent_harness_epochs e ON e.agent_id=m.id AND e.ended_at IS NULL
                    JOIN runtime_record_bindings b ON (b.agent_id,b.epoch)=(e.agent_id,e.seq)
                    WHERE m.id=%(agent)s AND m.machine=%(machine)s AND m.harness=%(harness)s
                      AND m.status='running' AND m.runtime_owner=%(owner)s
                      AND m.runtime_generation=%(generation)s AND m.write_lease_id=%(lease)s
                      AND m.runtime_activation_version=%(activation)s
                      AND e.seq=%(epoch)s AND e.harness=m.harness
                      AND e.session_id IS NOT DISTINCT FROM %(lease_session)s
                      AND (e.session_id IS NULL OR e.session_id=b.session_id)
                      AND b.state='active' AND b.machine=m.machine AND b.harness=e.harness
                      AND b.session_id=%(session)s AND b.process_generation=%(process_generation)s
                      AND NOT EXISTS (
                          SELECT 1 FROM runtime_record_bindings other
                          WHERE other.agent_id=m.id AND other.machine=m.machine
                            AND other.state IN ('launch_pending','recovering')
                      )
                )
                """,
                {
                    "agent": incarnation.agent_id,
                    "machine": machine,
                    "harness": harness.value,
                    "owner": incarnation.owner,
                    "generation": incarnation.generation,
                    "lease": lease.id,
                    "activation": lease.activation_version,
                    "epoch": lease.epoch,
                    "lease_session": lease.session_id,
                    "session": session_id,
                    "process_generation": process_generation,
                },
            )
            return await cursor.fetchone() == (True,)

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
        if not reserve_fresh and not row.stream_active:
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
            self._backoff.record(agent_id, row.seq)
            return
        try:
            stored = await self._load_resumable(agent_id, row.harness)
        except (OSError, TypeError, ValueError) as exc:
            log_registry_failure(agent_id, exc)
            self._backoff.record(agent_id, row.seq)
            return
        if stored is None:
            await self._reserve_when_no_registry(
                incarnation, machine, row, epoch_harness, reserve_fresh=reserve_fresh
            )
            return
        if not row.stream_active:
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
            self._backoff.record(agent_id, row.seq)
            return
        if not reserve_fresh:
            return
        ref = fork_floor_path(self._home, agent_id, epoch_harness) if row.forked else None
        spec = BindingSpec(
            self._new_id(),
            agent_id,
            row.seq,
            None,
            row.harness,
            machine,
            0,
            1,
            None if ref is None else str(ref),
        )
        try:
            _ = await self._store.register(incarnation, spec, writer_closed=True)
        except (RuntimeOwnershipLostError, StaleIncarnationError):
            raise
        except Exception:
            self._backoff.record(agent_id, row.seq)
            raise
        self._backoff.clear(agent_id, row.seq)

    async def _load_open_epoch(
        self,
        conn: AsyncConnection,
        agent_id: int,
        harness: Harness | None,
    ) -> OpenEpochRow | None:
        has_streams = await timeline_streams_available(conn)
        stream_expr = (
            "EXISTS (SELECT 1 FROM agent_runtime_streams s "
            "WHERE s.agent_id=e.agent_id AND s.active)"
            if has_streams
            else "FALSE"
        )
        if harness is not None:
            return await aquery_one(
                conn,
                OpenEpochRow,
                sql.SQL("""
                SELECT e.seq, e.harness, e.session_id, e.source_start,
                       m.fork_source_agent_id IS NOT NULL AS forked,
                       EXISTS (
                           SELECT 1 FROM runtime_record_bindings b
                           WHERE b.agent_id=e.agent_id AND b.epoch=e.seq
                             AND b.state IN ('launch_pending', 'active', 'recovering')
                       ) AS has_binding,
                       {stream_active} AS stream_active
                FROM agent_harness_epochs e JOIN agents_meta m ON m.id=e.agent_id
                WHERE e.agent_id=%s AND e.harness=%s AND e.ended_at IS NULL
                """).format(stream_active=sql.SQL(stream_expr)),
                (agent_id, harness.value),
            )
        if not has_streams:
            return None
        return await aquery_one(
            conn,
            OpenEpochRow,
            """
            SELECT e.seq, e.harness, e.session_id, e.source_start,
                   m.fork_source_agent_id IS NOT NULL AS forked,
                   EXISTS (
                       SELECT 1 FROM runtime_record_bindings b
                       WHERE b.agent_id=e.agent_id AND b.epoch=e.seq
                         AND b.state IN ('launch_pending', 'active', 'recovering')
                   ) AS has_binding,
                   TRUE AS stream_active
            FROM agent_harness_epochs e
            JOIN agents_meta m ON m.id=e.agent_id
            JOIN agent_runtime_streams s ON s.agent_id=e.agent_id AND s.active
            WHERE e.agent_id=%s AND e.ended_at IS NULL AND e.harness<>'meiva'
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
        ref = fork_floor_path(self._home, agent_id, epoch_harness) if row.forked else None
        pending = BindingSpec(
            self._new_id(),
            agent_id,
            row.seq,
            None,
            row.harness,
            machine,
            0,
            stored.generation,
            None if ref is None else str(ref),
        )
        try:
            _ = await self._store.register(incarnation, pending, writer_closed=True)
            await self._store.identify_launch(
                incarnation, replace(pending, session_id=stored.session_id)
            )
        except (RuntimeOwnershipLostError, StaleIncarnationError):
            raise
        except Exception:
            self._backoff.record(agent_id, row.seq)
            raise
        self._backoff.clear(agent_id, row.seq)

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
            self._backoff.record(agent_id, row.seq)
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
                self._backoff.record(agent_id, row.seq)
            elif reserve_fresh:
                await self._reserve_pending_session(
                    incarnation, machine, row, epoch_harness, stored
                )
            else:
                self._backoff.record(agent_id, row.seq)
            return
        main_identity = f"{row.harness}:{stored.session_id}"
        async with self._store.pool.connection() as conn:
            prior = await prior_range(conn, agent_id, machine, main_identity, str(local.record))
            facts = await read_session_facts(conn, agent_id, row.harness, stored.session_id)
        session_new = prior is None and facts.created_epoch == row.seq
        spec = BindingSpec(
            self._new_id(),
            agent_id,
            row.seq,
            stored.session_id,
            row.harness,
            machine,
            0,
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
            session_new_in_epoch=session_new,
        )
        if registration is None:
            self._backoff.record(agent_id, row.seq)
            return
        attached, sources = registration
        try:
            _ = await self._store.register(
                incarnation, attached, sources=sources, writer_closed=True
            )
        except (RuntimeOwnershipLostError, StaleIncarnationError):
            raise
        except Exception:
            self._backoff.record(agent_id, row.seq)
            raise
        self._backoff.clear(agent_id, row.seq)

    async def attach(self, incarnation: RuntimeIncarnation, machine: str) -> None:
        async with self._store.pool.connection() as conn:
            if not await available(conn):
                return
            row = await aquery_one(
                conn,
                LaunchBindingRow,
                sql.SQL("""
                SELECT {}, e.source_start, e.switched_by <> 'birth' AS switched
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
        if self._backoff.is_backed_off(spec.agent_id, spec.epoch):
            return
        record = await self._match_resumable(spec, switched=row.switched)
        if record is None:
            return
        if spec.session_id is None:
            reserved_generation = spec.process_generation
            spec = replace(spec, session_id=record.session_id, process_generation=record.generation)
            await self._store.identify_launch(
                incarnation, spec, reserved_generation=reserved_generation
            )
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
            facts = await read_session_facts(conn, spec.agent_id, spec.harness, record.session_id)
        registration = await asyncio.to_thread(
            build_launch_sources_safe,
            spec,
            record,
            local,
            self._budget,
            source_start=row.source_start,
            prior=prior,
            session_new_in_epoch=prior is None and facts.created_epoch == spec.epoch,
        )
        if registration is None:
            return
        attached, sources = registration
        try:
            _ = await self._store.register(
                incarnation, attached, sources=sources, writer_closed=True
            )
        except (RuntimeOwnershipLostError, StaleIncarnationError):
            raise
        except Exception:
            self._backoff.record(spec.agent_id, spec.epoch)
            raise
        self._backoff.clear(spec.agent_id, spec.epoch)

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
                RETURNING {}, e.source_start, e.switched_by <> 'birth' AS switched
                """).format(sql.SQL(_COLUMNS)),
                (machine, limit, interval_s),
            )
            unbound: list[UnboundEpochRow] = []
            if await timeline_streams_available(conn):
                skip_agents, skip_epochs = self._backoff.active_pairs()
                unbound = await aquery_all(
                    conn,
                    UnboundEpochRow,
                    """
                    SELECT e.agent_id, e.seq, e.harness, e.session_id
                    FROM agent_harness_epochs e
                    JOIN agents_meta m ON m.id=e.agent_id
                    JOIN agent_runtime_streams s ON s.agent_id=e.agent_id AND s.active
                    WHERE m.machine=%s AND m.status IN ('idling','running')
                      AND e.ended_at IS NULL AND e.harness<>'meiva'
                      AND NOT EXISTS (
                          SELECT 1 FROM runtime_record_bindings b
                          WHERE b.agent_id=e.agent_id AND b.epoch=e.seq
                            AND b.state IN ('launch_pending', 'active', 'recovering')
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM unnest(%s::bigint[], %s::int[]) AS skipped(agent_id, seq)
                          WHERE skipped.agent_id=e.agent_id AND skipped.seq=e.seq
                      )
                    ORDER BY e.agent_id LIMIT %s
                    """,
                    (machine, skip_agents, skip_epochs, limit),
                )
        ready_launches = await asyncio.to_thread(self._ready, due)
        ready_unbound = await asyncio.to_thread(self._ready_unbound, unbound)
        return list(dict.fromkeys((*ready_launches, *ready_unbound)))

    def _ready(self, due: list[LaunchBindingRow]) -> list[int]:
        ready: list[int] = []
        for row in due:
            spec = row.spec()
            if self._backoff.is_backed_off(spec.agent_id, spec.epoch):
                continue
            record = self._matching_record(spec, warn_mismatch=False, switched=row.switched)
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
                    self._backoff.record(epoch.agent_id, epoch.seq)
                    continue
                local = locate_session(record, environ=self._environ, meiva_home=self._home)
                if local is not None and local.record.is_file():
                    ready.append(epoch.agent_id)
                else:
                    self._backoff.record(epoch.agent_id, epoch.seq)
            except (OSError, TypeError, ValueError) as exc:
                log_registry_failure(epoch.agent_id, exc)
                self._backoff.record(epoch.agent_id, epoch.seq)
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

    async def _match_resumable(self, spec: BindingSpec, *, switched: bool) -> SessionRecord | None:
        record = await asyncio.to_thread(
            self._matching_record, spec, warn_mismatch=True, switched=switched
        )
        if record is not None and await session_is_blocked(
            self._store.pool, spec.agent_id, spec.harness, record.session_id
        ):
            return None
        return record

    def _matching_record(
        self, spec: BindingSpec, *, warn_mismatch: bool, switched: bool
    ) -> SessionRecord | None:
        try:
            record = self._registry.load(spec.agent_id, harness=spec.harness)
            if record is None:
                return None
            if matches_launch(record, spec, switched=switched):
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
