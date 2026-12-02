# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from uuid import UUID

from psycopg import sql

from base.agents.history.transcript_timeline.record.fork_floor import fork_floor_path
from base.api_contracts.agent_contract import Harness
from base.db.rows import aquery_all, aquery_one
from base.db.transaction import async_write_transaction
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import RecordReadBudgetError
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import available
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceUnprovenError,
    pin_cut,
)
from services.agent_runner.agent_host.scheduling.record_recovery.locators import (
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

    async def reserve(
        self,
        incarnation: RuntimeIncarnation,
        machine: str,
        harness: Harness,
    ) -> None:
        if harness is Harness.MEIVA:
            return
        async with self._store.pool.connection() as conn:
            if not await available(conn):
                return
            row = await (
                await conn.execute(
                    """
                    SELECT e.seq, m.fork_source_agent_id IS NOT NULL AS forked
                    FROM agent_harness_epochs e JOIN agents_meta m ON m.id=e.agent_id
                    WHERE e.agent_id=%s AND e.harness=%s AND e.ended_at IS NULL
                      AND e.session_id IS NULL AND e.source_start IS NULL
                      AND NOT EXISTS (SELECT 1 FROM runtime_record_bindings b
                                      WHERE b.agent_id=e.agent_id AND b.epoch=e.seq)
                      AND NOT EXISTS (SELECT 1 FROM agent_harness_epochs prior
                                      WHERE prior.agent_id=e.agent_id AND prior.seq<>e.seq
                                        AND prior.harness=e.harness)
                    """,
                    (incarnation.agent_id, harness.value),
                )
            ).fetchone()
        if row is None or not isinstance(row[0], int):
            return
        try:
            stored = await asyncio.to_thread(
                self._registry.load, incarnation.agent_id, harness=harness.value
            )
        except (OSError, TypeError, ValueError) as exc:
            _log_registry_failure(incarnation.agent_id, exc)
            return
        if stored is not None:
            return
        ref = fork_floor_path(self._home, incarnation.agent_id, harness) if row[1] is True else None
        spec = BindingSpec(
            self._new_id(),
            incarnation.agent_id,
            row[0],
            None,
            harness.value,
            machine,
            0,
            1,
            None if ref is None else str(ref),
        )
        _ = await self._store.register(incarnation, spec, writer_closed=True)

    async def attach(
        self, incarnation: RuntimeIncarnation, machine: str, *, mid_turn: bool = False
    ) -> bool:
        async with self._store.pool.connection() as conn:
            if not await available(conn):
                return False
            spec = await aquery_one(
                conn,
                BindingSpec,
                sql.SQL("""
                SELECT {}
                FROM runtime_record_bindings b
                JOIN agent_harness_epochs e ON (e.agent_id,e.seq)=(b.agent_id,b.epoch)
                WHERE b.agent_id=%s AND b.machine=%s AND b.state='launch_pending'
                  AND e.ended_at IS NULL
                """).format(sql.SQL(_COLUMNS)),
                (incarnation.agent_id, machine),
            )
        if spec is None:
            return False
        record = await asyncio.to_thread(self._matching_record, spec)
        if record is None:
            return True
        if spec.session_id is None:
            spec = replace(spec, session_id=record.session_id)
            await self._store.identify_launch(incarnation, spec)
        registration = await asyncio.to_thread(
            self._proved_registration, spec, record, mid_turn=mid_turn
        )
        if registration is not None:
            attached, sources = registration
            _ = await self._store.register(
                incarnation, attached, sources=sources, writer_closed=True
            )
            return False
        return True

    async def wake_ids(self, machine: str, *, limit: int, interval_s: float) -> list[int]:
        async with async_write_transaction(self._store.pool) as conn:
            if not await available(conn):
                return []
            due = await aquery_all(
                conn,
                BindingSpec,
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
                FROM due WHERE b.binding_id=due.binding_id RETURNING {}
                """).format(sql.SQL(_COLUMNS)),
                (machine, limit, interval_s),
            )
        return await asyncio.to_thread(self._ready, due)

    def _ready(self, due: list[BindingSpec]) -> list[int]:
        ready: list[int] = []
        for spec in due:
            record = self._matching_record(spec)
            if record is not None and (
                spec.session_id is None or self._proved_registration(spec, record) is not None
            ):
                ready.append(spec.agent_id)
        return ready

    def _matching_record(self, spec: BindingSpec) -> SessionRecord | None:
        try:
            record = self._registry.load(spec.agent_id, harness=spec.harness)
            if record is not None and _matches_launch(record, spec):
                validate_session_id(record.session_id)
                return record
        except (OSError, TypeError, ValueError) as exc:
            _log_registry_failure(spec.agent_id, exc)
        return None

    def _proved_registration(
        self,
        spec: BindingSpec,
        record: SessionRecord,
        *,
        mid_turn: bool = False,
    ) -> tuple[BindingSpec, tuple[SourceRegistration, ...]] | None:
        try:
            return self._prepare(spec, record)
        except (OSError, TypeError, ValueError, RecordReadBudgetError) as exc:
            if mid_turn and isinstance(exc, SourceUnprovenError):
                logger.debug(
                    "mid-turn record launch registration deferred for agent {}: {}",
                    spec.agent_id,
                    str(exc),
                )
            else:
                _log_registry_failure(spec.agent_id, exc)
            return None

    def _prepare(
        self,
        spec: BindingSpec,
        record: SessionRecord,
    ) -> tuple[BindingSpec, tuple[SourceRegistration, ...]] | None:
        local = locate_session(record, environ=self._environ, meiva_home=self._home)
        if local is None:
            return None
        ref = None if local.fork_floor_ref is None else str(local.fork_floor_ref)
        if spec.clone_floor_ref != ref:
            return None
        start = (
            ZERO_CUT
            if local.fork_floor is None
            else pin_cut(local.record, local.fork_floor, self._budget)
        )
        attached = replace(spec, session_id=record.session_id)
        main = SourceRegistration(
            RECORD,
            f"{spec.harness}:{record.session_id}",
            local.record,
            record.session_id,
            start,
            start,
            start,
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
