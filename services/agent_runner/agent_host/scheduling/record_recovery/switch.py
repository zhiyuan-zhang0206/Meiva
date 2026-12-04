from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Protocol, TypeGuard
from uuid import UUID

from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg.errors import LockNotAvailable, UndefinedTable
from psycopg.rows import TupleRow, tuple_row
from psycopg_pool import PoolTimeout

from agent.ownership.hosted import PreparedHarnessSwitch
from base.agents.epochs.model import RecordExtent, RecordExtentReader, SwitchExtents
from base.agents.history.runtime_locators import source_key
from base.agents.runtime_events.boundaries import repair_turn_boundaries
from base.agents.runtime_events.model import GAP_REASONS, IndexedEvent, SealBatch, SealEvent
from base.agents.runtime_events.store import append_runtime_batch_locked
from base.api_contracts.runtime_event import RuntimeEventKind, RuntimeProvenance
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.protocols import AsyncConnectionLike
from base.db.transaction import AsyncConnectionSource
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation, RuntimeWriteLease
from services.agent_runner.agent_host.runtime_timeline import (
    PendingTurnEnds,
    active_scope,
    timeline_id,
)
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    bindings_for,
    insert_sources,
    publish_binding,
    require_separate_range,
    seal_open_prior_bindings,
    sources_for,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceCut,
    pin_complete_end,
    probe,
)
from services.agent_runner.agent_host.scheduling.record_recovery.launches import Launches
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    TIMING,
    BindingSpec,
    RecoveryBinding,
    SourceRegistration,
    SourceWatermark,
)
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import (
    FrozenSources,
    require_frozen_sources,
)
from services.agent_runner.agent_host.scheduling.record_recovery.sidecars import pin_timing_cut
from services.agent_runner.agent_host.scheduling.record_recovery.store import StaleSourceError


def _is_host_connection(conn: AsyncConnectionLike) -> TypeGuard[AsyncConnection[TupleRow]]:
    row_factory: object = getattr(conn, "row_factory", None)
    return isinstance(conn, AsyncConnection) and row_factory is tuple_row


@dataclass(frozen=True)
class DepartingProof:
    binding_revisions: tuple[tuple[UUID, int], ...]
    watermarks: tuple[SourceWatermark, ...]


class DrainTail(Protocol):
    def __call__(
        self, incarnation: RuntimeIncarnation, *, frozen: FrozenSources
    ) -> Awaitable[None]: ...


class SwitchWriter:
    def __init__(
        self,
        pool: AsyncConnectionSource,
        launches: Launches,
        *,
        attach: Callable[[RuntimeIncarnation], Awaitable[None]],
        recover: DrainTail,
        budget: ReadBudget,
        pending_ends: PendingTurnEnds,
        read_extent: RecordExtentReader,
        mode: UserDeliveryMode,
        new_id: Callable[[], UUID],
    ) -> None:
        self._pool = pool
        self._launches = launches
        self._attach = attach
        self._recover = recover
        self._budget = budget
        self._pending_ends = pending_ends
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
        *,
        abandon: Callable[[int], None] | None = None,
        force_exit: Callable[[int], Awaitable[bool]] | None = None,
        retire: Callable[[int], None] | None = None,
    ) -> PreparedHarnessSwitch:
        agent = incarnation.agent_id
        if target is None:
            if retire is not None:
                retire(agent)
            await join(agent)
            return PreparedHarnessSwitch(SwitchExtents())
        lease = incarnation.write_lease
        departure = await self._prepare_departure(
            incarnation, old, timeout, command, join, retire, force_exit
        )
        if isinstance(departure, PreparedHarnessSwitch):
            return departure
        graceful, stopped, gaps = departure
        after_commit = partial(abandon, agent) if abandon is not None and not graceful else None

        if lease is None or lease.epoch is None:
            return PreparedHarnessSwitch(SwitchExtents(), after_commit=after_commit)
        async with self._pool.connection() as conn:
            has_stream = await active_scope(conn, agent, self._mode) is not None
        if not has_stream:
            if gaps:
                self._warn(agent, lease.epoch, command, gaps)
            return PreparedHarnessSwitch(
                SwitchExtents(
                    await self._legacy_extent(agent, old, timeout),
                    await self._legacy_extent(agent, target, timeout),
                ),
                after_commit=after_commit,
            )

        observed, proof = await self._drain_old_tail(
            incarnation, old, timeout, gaps, stopped=stopped
        )
        epoch = lease.epoch + 1
        spec, arriving, sources = await self._prepare_target(
            agent, lease.machine, epoch, target, timeout, gaps
        )
        pending: tuple[SealEvent, ...] = ()

        async def commit(conn: AsyncConnectionLike) -> None:
            nonlocal pending
            if not _is_host_connection(conn):
                raise TypeError("a runtime timeline switch requires the host's Postgres connection")
            pending = await self._commit(
                conn,
                incarnation,
                command,
                epoch,
                clock(),
                spec,
                sources,
                observed,
                proof,
                tuple(gaps),
            )

        def committed() -> None:
            self._pending_ends.committed(agent, pending)
            if after_commit is not None:
                after_commit()

        return PreparedHarnessSwitch(SwitchExtents(observed, arriving), commit, committed)

    async def _prepare_departure(
        self,
        owner: RuntimeIncarnation,
        harness: str,
        timeout: float,
        command: int,
        join: Callable[[int], Awaitable[None]],
        retire: Callable[[int], None] | None,
        force_exit: Callable[[int], Awaitable[bool]] | None,
    ) -> tuple[bool, bool, list[str]] | PreparedHarnessSwitch:
        agent = owner.agent_id
        installed: tuple[str, ...] = ()
        if retire is not None:
            guard = await self._install_resume_fence(owner, harness, timeout)
            if isinstance(guard, str):
                return self._failed_switch(owner, command, guard)
            installed = guard
            retire(agent)
        graceful, stopped = await self._stop_departing(agent, join, force_exit, timeout)
        if stopped:
            gaps = await self._restore_resume_after_exit(owner, installed, timeout)
            return graceful, stopped, gaps
        if retire is None:
            guard = await self._install_resume_fence(owner, harness, timeout)
            if isinstance(guard, str):
                return self._failed_switch(owner, command, guard)
        return graceful, stopped, ["old writer did not confirm exit; its session cannot resume"]

    async def _restore_resume_after_exit(
        self, owner: RuntimeIncarnation, installed: tuple[str, ...], timeout: float
    ) -> list[str]:
        if not installed:
            return []
        try:
            async with asyncio.timeout(timeout):
                await self._launches.release_resume(owner, installed, timeout=timeout * 0.8)
        except (TimeoutError, DatabaseError, PoolTimeout):
            return ["old CLI exited but the resume fence could not be released"]
        return []

    def _failed_switch(
        self, owner: RuntimeIncarnation, command: int, failure: str
    ) -> PreparedHarnessSwitch:
        lease = owner.write_lease
        logger.warning(
            "Harness switch failed for agent {}: {}",
            owner.agent_id,
            failure,
            event="runtime_harness_switch_failed",
            agent_id=owner.agent_id,
            epoch=lease.epoch if lease is not None else None,
            command_id=command,
            reason=failure,
        )
        return PreparedHarnessSwitch(SwitchExtents(), failure=failure)

    async def _install_resume_fence(
        self, owner: RuntimeIncarnation, harness: str, timeout: float
    ) -> tuple[str, ...] | str:
        try:
            async with asyncio.timeout(timeout):
                fenced = await self._launches.block_resume(owner, harness, timeout=timeout * 0.8)
        except (TimeoutError, LockNotAvailable, PoolTimeout):
            return "the resume fence could not be secured before the lock deadline"
        except UndefinedTable:
            fenced = None
        if fenced is None:
            return "the session facts table is unavailable for a safe harness switch"
        return fenced

    async def _prepare_target(
        self, agent: int, machine: str, epoch: int, target: str, timeout: float, gaps: list[str]
    ) -> tuple[BindingSpec | None, RecordExtent | None, tuple[SourceRegistration, ...]]:
        arriving = None
        spec = None
        sources: tuple[SourceRegistration, ...] = ()
        if target != "meiva":
            spec = BindingSpec(self._new_id(), agent, epoch, None, target, machine, 0, 1, None)
            try:
                async with asyncio.timeout(timeout):
                    spec, record = await self._launches.resolve_switch_session(spec)
                    if record is not None:
                        spec, arriving, local = await self._launches.sample_switch_start(
                            spec, record
                        )
                        if arriving is None:
                            gaps.append(
                                "target session predates the epoch and its start is unproved"
                            )
                        elif local is not None:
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
        return spec, arriving, sources

    @staticmethod
    async def _stop_departing(
        agent: int,
        join: Callable[[int], Awaitable[None]],
        force_exit: Callable[[int], Awaitable[bool]] | None,
        timeout: float,
    ) -> tuple[bool, bool]:
        try:
            async with asyncio.timeout(timeout):
                await join(agent)
            return True, True
        except (TimeoutError, RuntimeError):
            if force_exit is not None:
                try:
                    async with asyncio.timeout(timeout):
                        return False, await force_exit(agent)
                except TimeoutError:
                    return False, False
            return False, False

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
    ) -> tuple[RecordExtent | None, DepartingProof | None]:
        agent = incarnation.agent_id
        observed = None
        proof = None
        if stopped and old != "meiva":
            try:
                async with asyncio.timeout(timeout):
                    observed = await asyncio.to_thread(self._read_extent, agent, old)
                    proof = await self._settle_sampled_tail(incarnation, observed)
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

        return observed, proof

    async def _departing_sources(
        self, owner: RuntimeIncarnation
    ) -> tuple[list[RecoveryBinding], list[SourceWatermark]]:
        lease = owner.write_lease
        if lease is None:
            return [], []
        async with self._pool.connection() as conn:
            bindings = await bindings_for(conn, owner.agent_id, lease.machine)
            current = [binding for binding in bindings if binding.epoch == lease.epoch]
            return current, await sources_for(conn, [binding.binding_id for binding in current])

    def _pin_sources(
        self, sources: list[SourceWatermark]
    ) -> tuple[FrozenSources, dict[tuple[UUID, str], SourceCut]]:
        frozen = {Path(row.locator): probe(Path(row.locator)) for row in sources}
        parents = {
            row.binding_id: Path(row.locator) for row in sources if row.source_kind == RECORD
        }
        cuts = {
            (row.binding_id, row.source_kind): self._pin_one(row, parents, frozen)
            for row in sources
        }
        require_frozen_sources(frozen)
        return frozen, cuts

    def _pin_one(
        self, row: SourceWatermark, parents: dict[UUID, Path], frozen: FrozenSources
    ) -> SourceCut:
        path = Path(row.locator)
        if frozen[path] is None:
            return ZERO_CUT
        if row.source_kind == TIMING:
            return pin_timing_cut(parents[row.binding_id], budget=self._budget)
        return pin_complete_end(path, self._budget)

    async def _settle_sampled_tail(
        self, owner: RuntimeIncarnation, observed: RecordExtent | None
    ) -> DepartingProof:
        await self._attach(owner)
        bindings, sources = await self._departing_sources(owner)
        frozen, sampled = await asyncio.to_thread(self._pin_sources, sources)
        await self._recover(owner, frozen=frozen)
        final_bindings, final_sources = await self._departing_sources(owner)
        if bindings != final_bindings:
            raise StaleSourceError("departing binding changed during the drain")
        actual = {(row.binding_id, row.source_kind): row.cut for row in final_sources}
        if sampled != actual or any(row.pending_refs for row in final_sources):
            raise StaleSourceError("the departing record or sidecar did not reach its sampled cut")
        main = next((row for row in final_sources if row.source_kind == RECORD), None)
        if (
            observed
            and observed.offset
            and (main is None or main.complete_position != observed.offset)
        ):
            raise StaleSourceError("the departing record contains data beyond its verified cut")
        return DepartingProof(
            tuple((binding.binding_id, binding.revision) for binding in final_bindings),
            tuple(final_sources),
        )

    @staticmethod
    async def _revalidate_tail(conn: AsyncConnection, proof: DepartingProof) -> bool:
        ids = [key for key, _ in proof.binding_revisions]
        cur = await conn.execute(
            "SELECT binding_id,revision FROM runtime_record_bindings WHERE binding_id=ANY(%s) "
            "ORDER BY binding_id FOR UPDATE",
            (ids,),
        )
        if set(await cur.fetchall()) != set(proof.binding_revisions):
            return False
        return tuple(await sources_for(conn, ids)) == proof.watermarks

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
        proof: DepartingProof | None,
        gaps: tuple[str, ...],
    ) -> tuple[SealEvent, ...]:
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
        _, pending = await self._pending_ends.flush_locked(conn, incarnation, scope)
        _ = await repair_turn_boundaries(conn, agent)
        if proof is not None and not await self._revalidate_tail(conn, proof):
            gaps = (*gaps, "departing binding revision or source watermark changed before commit")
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
        return pending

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
