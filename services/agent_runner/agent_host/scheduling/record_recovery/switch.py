from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from hashlib import sha256
from typing import TypeGuard
from uuid import UUID

from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg.rows import TupleRow, tuple_row
from psycopg_pool import PoolTimeout

from agent.ownership.hosted import PreparedHarnessSwitch
from base.agents.epochs.model import RecordExtent, RecordExtentReader, SwitchExtents
from base.agents.history.runtime_locators import source_key
from base.agents.runtime_events.boundaries import repair_turn_boundaries
from base.agents.runtime_events.model import GAP_REASONS, IndexedEvent, SealBatch
from base.agents.runtime_events.store import append_runtime_batch_locked
from base.api_contracts.runtime_event import RuntimeEventKind, RuntimeProvenance
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.protocols import AsyncConnectionLike
from base.db.transaction import AsyncConnectionSource
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation, RuntimeWriteLease
from services.agent_runner.agent_host.runtime_timeline import active_scope, timeline_id
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    bindings_for,
    insert_sources,
    publish_binding,
    require_separate_range,
    seal_open_prior_bindings,
    sources_for,
)
from services.agent_runner.agent_host.scheduling.record_recovery.launches import Launches
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    BindingSpec,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.store import StaleSourceError


def _is_host_connection(conn: AsyncConnectionLike) -> TypeGuard[AsyncConnection[TupleRow]]:
    row_factory: object = getattr(conn, "row_factory", None)
    return isinstance(conn, AsyncConnection) and row_factory is tuple_row


class SwitchWriter:
    def __init__(
        self,
        pool: AsyncConnectionSource,
        launches: Launches,
        *,
        recover: Callable[[RuntimeIncarnation], Awaitable[None]],
        read_extent: RecordExtentReader,
        mode: UserDeliveryMode,
        new_id: Callable[[], UUID],
    ) -> None:
        self._pool = pool
        self._launches = launches
        self._recover = recover
        self._read_extent = read_extent
        self._mode = mode
        self._new_id = new_id

    async def prepare(
        self,
        incarnation: RuntimeIncarnation,
        join: Callable[[int], Awaitable[None]],
        timeout: float,
        clock: Callable[[], datetime],
        command: int,
        old: str,
        target: str | None,
    ) -> PreparedHarnessSwitch:
        agent = incarnation.agent_id
        if target is None:
            await join(agent)
            return PreparedHarnessSwitch(SwitchExtents())
        lease = incarnation.write_lease
        gaps: list[str] = []
        stopped = False
        try:
            async with asyncio.timeout(timeout):
                await join(agent)
            stopped = True
        except (TimeoutError, RuntimeError) as exc:
            gaps.append(f"old writer did not confirm exit: {type(exc).__name__}")

        if lease is None or lease.epoch is None:
            return PreparedHarnessSwitch(SwitchExtents())
        async with self._pool.connection() as conn:
            has_stream = await active_scope(conn, agent, self._mode) is not None
        if not has_stream:
            if gaps:
                self._warn(agent, lease.epoch, command, gaps)
            return PreparedHarnessSwitch(
                SwitchExtents(
                    await self._legacy_extent(agent, old, timeout),
                    await self._legacy_extent(agent, target, timeout),
                )
            )

        observed, committed = await self._drain_old_tail(
            incarnation, old, timeout, gaps, stopped=stopped
        )
        epoch = lease.epoch + 1
        arriving = None
        spec = None
        sources: tuple[SourceRegistration, ...] = ()
        if target != "meiva":
            spec = BindingSpec(
                self._new_id(), agent, epoch, None, target, lease.machine, 0, 1, None
            )
            try:
                async with asyncio.timeout(timeout):
                    spec, record = await self._launches.resolve_switch_session(spec)
                    if record is not None:
                        spec, arriving, local = await self._launches.sample_switch_start(
                            spec, record
                        )
                        spec, sources = await self._launches.prove_switch_start(
                            spec, record, arriving, local
                        )
            except (
                TimeoutError,
                OSError,
                DatabaseError,
                PoolTimeout,
                StaleSourceError,
                ValueError,
            ) as exc:
                gaps.append(
                    f"target start will be pinned at complete EOF on attach: {type(exc).__name__}"
                )
            else:
                if spec.session_id is not None and not sources:
                    gaps.append("target record start will be verified on attach")

        async def commit(conn: AsyncConnectionLike) -> None:
            if not _is_host_connection(conn):
                raise TypeError("a runtime timeline switch requires the host's Postgres connection")
            await self._commit(
                conn,
                incarnation,
                command,
                epoch,
                clock(),
                spec,
                sources,
                observed,
                tuple(gaps),
            )

        return PreparedHarnessSwitch(SwitchExtents(committed, arriving), commit)

    async def _legacy_extent(self, agent: int, harness: str, timeout: float) -> RecordExtent | None:
        try:
            async with asyncio.timeout(timeout):
                return await asyncio.to_thread(self._read_extent, agent, harness)
        except TimeoutError:
            logger.warning(
                "Legacy harness switch extent timed out for agent {}, harness {}", agent, harness
            )
            return None

    async def _drain_old_tail(
        self,
        incarnation: RuntimeIncarnation,
        old: str,
        timeout: float,
        gaps: list[str],
        *,
        stopped: bool,
    ) -> tuple[RecordExtent | None, RecordExtent | None]:
        agent = incarnation.agent_id
        observed = None
        committed = None
        if stopped and old != "meiva":
            try:
                async with asyncio.timeout(timeout):
                    observed = await asyncio.to_thread(self._read_extent, agent, old)
                    await self._recover(incarnation)
                    committed = await self._verify_tail(incarnation, observed)
            except (
                TimeoutError,
                OSError,
                DatabaseError,
                PoolTimeout,
                StaleSourceError,
                ValueError,
            ) as exc:
                gaps.append(f"old tail did not settle: {type(exc).__name__}")
        elif old != "meiva":
            gaps.append("old tail beyond its committed cut was skipped")

        return observed, committed

    async def _verify_tail(
        self, incarnation: RuntimeIncarnation, observed: RecordExtent | None
    ) -> RecordExtent | None:
        lease = incarnation.write_lease
        if lease is None:
            return None
        async with self._pool.connection() as conn:
            bindings = await bindings_for(conn, incarnation.agent_id, lease.machine)
            current = [binding for binding in bindings if binding.epoch == lease.epoch]
            rows = await sources_for(conn, [binding.binding_id for binding in current])
        if any(row.pending_refs for row in rows):
            raise StaleSourceError("the departing record has unsettled references")
        main = next((row for row in rows if row.source_kind == RECORD), None)
        if main is None:
            if observed and observed.offset:
                raise StaleSourceError("the departing record has no attached binding")
            return observed
        sessions = {binding.binding_id: binding.session_id for binding in current}
        if observed != RecordExtent(sessions[main.binding_id], main.complete_position):
            raise StaleSourceError("the departing record does not match its verified cut")
        return observed

    async def _commit(
        self,
        conn: AsyncConnection[TupleRow],
        incarnation: RuntimeIncarnation,
        command: int,
        epoch: int,
        at: datetime,
        spec: BindingSpec | None,
        sources: tuple[SourceRegistration, ...],
        observed: RecordExtent | None,
        gaps: tuple[str, ...],
    ) -> None:
        agent = incarnation.agent_id
        lease = incarnation.write_lease
        if lease is None:
            raise StaleSourceError("switch lost the old runtime lease")
        scope = await active_scope(conn, agent, self._mode)
        if scope is None:
            raise StaleSourceError("switch lost the active timeline")
        current = await (
            await conn.execute(
                "SELECT seq FROM agent_harness_epochs WHERE agent_id=%s AND ended_at IS NULL",
                (agent,),
            )
        ).fetchone()
        if current != (epoch,):
            raise StaleSourceError("switch prepared for a different target epoch")
        _ = await repair_turn_boundaries(conn, agent)
        cut, departure_gaps = await self._close_departing(conn, agent, lease, epoch, observed)
        target_gaps = await self._publish_target(conn, spec, sources)
        gaps = (*gaps, *departure_gaps, *target_gaps)
        context = timeline_id(f"{agent}/{epoch}", "context")
        events = [self._marker(agent, command, epoch, context, at, RuntimeEventKind.HARNESS_SWITCH)]
        if gaps:
            events.append(
                self._marker(agent, command, epoch, context, at, RuntimeEventKind.HISTORY_GAP)
            )
            self._warn(
                agent,
                lease.epoch,
                command,
                gaps,
                cut,
                observed.offset if observed else None,
            )
        _ = await append_runtime_batch_locked(
            conn, agent, SealBatch(epoch=epoch, context_id=context, events=tuple(events))
        )

    @staticmethod
    async def _close_departing(
        conn: AsyncConnection[TupleRow],
        agent: int,
        lease: RuntimeWriteLease,
        epoch: int,
        observed: RecordExtent | None,
    ) -> tuple[int | None, tuple[str, ...]]:
        gaps: list[str] = []
        summary = await seal_open_prior_bindings(conn, agent, lease.machine, epoch)
        closed_main = next(
            (
                row
                for row in summary.sealed
                if row.epoch == lease.epoch and row.source_kind == RECORD
            ),
            None,
        )
        if closed_main is not None:
            _ = await conn.execute(
                "UPDATE agent_harness_epochs SET source_end=%s WHERE (agent_id,seq)=(%s,%s)",
                (closed_main.range_end, agent, closed_main.epoch),
            )
        if (
            observed is not None
            and observed.offset > 0
            and (closed_main is None or observed.offset != closed_main.range_end)
        ):
            gaps.append("departing range closed before the observed record end")
        if summary.skipped_unbound:
            gaps.append("departing epoch had no binding for its record")
        return closed_main.range_end if closed_main is not None else None, tuple(gaps)

    @staticmethod
    async def _publish_target(
        conn: AsyncConnection[TupleRow],
        spec: BindingSpec | None,
        sources: tuple[SourceRegistration, ...],
    ) -> tuple[str, ...]:
        if spec is None:
            return ()
        gaps: tuple[str, ...] = ()
        if sources:
            try:
                await require_separate_range(conn, spec, sources[0])
            except StaleSourceError:
                sources = ()
                gaps = ("target source proof changed before the switch committed",)
        if not await publish_binding(conn, spec, "active" if sources else "launch_pending"):
            raise StaleSourceError("the switch target binding already exists")
        await insert_sources(conn, spec.binding_id, sources)
        return gaps

    @staticmethod
    def _marker(
        agent: int, command: int, epoch: int, context: UUID, at: datetime, kind: RuntimeEventKind
    ) -> IndexedEvent:
        key = source_key(agent, "lifecycle", str(command), kind.value)
        return IndexedEvent(
            epoch=epoch,
            context_id=context,
            kind=kind,
            visible=True,
            provenance=RuntimeProvenance.HOST,
            source_key=key,
            semantic_digest=sha256(key.encode()).hexdigest(),
            started_at=at,
            ended_at=at,
            fact_code=GAP_REASONS.index("unrecoverable")
            if kind is RuntimeEventKind.HISTORY_GAP
            else None,
        )

    @staticmethod
    def _warn(
        agent: int,
        epoch: int | None,
        command: int,
        gaps: list[str] | tuple[str, ...],
        cut: int | None = None,
        observed: int | None = None,
    ) -> None:
        logger.warning(
            "Harness switch for agent {} epoch {} degraded: {} (committed cut {}, observed end {})",
            agent,
            epoch,
            "; ".join(gaps),
            cut,
            observed,
            event="runtime_harness_switch_gap",
            agent_id=agent,
            epoch=epoch,
            command_id=command,
            committed_cut=cut,
            observed_end=observed,
            reasons=tuple(gaps),
        )
