# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Self
from uuid import UUID

from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from agent.ownership.hosted import admit_record_writer
from agent.ownership.inbound import RuntimeOwnershipLostError
from base.agents.epochs.extent import extent_reader
from base.agents.epochs.session_facts import record_session_creation, session_is_blocked
from base.agents.runtime_events.model import TimelineConflictError
from base.agents.runtime_events.timing import BlockIdentity, ObservationLedger
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import Timers
from base.db.scan import KeysetScan, has_infrastructure_error, isolated_item
from base.events.live.bus import EventBus
from base.lm.harness import HarnessBridge, TurnEngine
from base.lm.harness.antigravity.timing_store import MAX_SIDECAR_BYTES
from base.lm.harness.base_session import SessionAuthority
from base.lm.harness.registration import SecureRandom
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session.transcript.record_file import (
    BLOCK_BYTES,
    MAX_BLOCK_BYTES,
    UnreadRows,
)
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError
from base.telemetry.scan_metrics import report_scan
from services.agent_runner.agent_host.runtime_timeline import (
    PendingTurnEnds,
    close_dangling_turn,
    seal_record_timeline,
)
from services.agent_runner.agent_host.scheduling.record_recovery.effects import (
    RefreshKey,
    announce_refreshes,
    stage_refresh,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import ReadBudget
from services.agent_runner.agent_host.scheduling.record_recovery.launch_sources import (
    prepare_admitted_record,
)
from services.agent_runner.agent_host.scheduling.record_recovery.launches import Launches
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import (
    PublishHead,
    RecordStore,
    StaleSourceError,
)
from services.agent_runner.agent_host.scheduling.record_recovery.switch import SwitchWriter
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import RecordTimeline

# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md
_SOURCE_READ = ReadBudget(
    max_bytes=BLOCK_BYTES,
    max_rows=256,
    max_prefix_bytes=None,
    max_row_bytes=MAX_BLOCK_BYTES,
    max_sidecar_bytes=MAX_SIDECAR_BYTES,
)
_SCAN_PAGE = 64
_RESCAN_SECONDS = 1.0
_OWNERSHIP_ERRORS = (RuntimeOwnershipLostError, StaleIncarnationError)
_STEP_ERRORS = (
    DatabaseError,
    PoolTimeout,
    StaleSourceError,
    TimelineConflictError,
    ValueError,
)


@dataclass(frozen=True, slots=True)
class ResidentSession:
    session_id: str
    process_generation: int

    @classmethod
    def observe(cls, bridge: TurnEngine | None) -> Self | None:
        if isinstance(bridge, HarnessBridge) and (session_id := bridge.session_id) is not None:
            return cls(session_id, bridge.generation)
        return None


class HostRecordRecovery:
    def session_authority(self, owner: RuntimeIncarnation | None) -> SessionAuthority | None:
        if owner is None or (lease := owner.write_lease) is None:
            return None
        return SessionAuthority(
            partial(session_is_blocked, self._pool, owner.agent_id, lease.harness),
            partial(record_session_creation, self._pool, owner),
            lease.epoch,
        )

    def __init__(
        self,
        pool: AsyncConnectionPool[AsyncConnection],
        bus: EventBus,
        registry: FileSessionRegistry,
        *,
        home: Path,
        environ: Mapping[str, str],
        machine: str,
        rng: SecureRandom,
        runtime_owner: UUID,
        delivery_mode: UserDeliveryMode = UserDeliveryMode.SDK,
        publish_head: PublishHead | None = None,
        timers: Timers | None = None,
        observations: ObservationLedger | None = None,
    ) -> None:
        self._pool = pool
        self._bus = bus
        self._machine = machine
        self._home = home
        self._runtime_owner = runtime_owner
        self._delivery_mode = delivery_mode
        self._refresh_scan = KeysetScan[RefreshKey]()
        self._publish_head = publish_head
        store = RecordStore(
            pool,
            timeline=seal_record_timeline,
            produce_timeline=RecordTimeline(delivery_mode, UnreadRows(), observations),
            observations=observations,
            publish_head=publish_head,
        )

        def new_id() -> UUID:
            return UUID(bytes=rng.randbytes(16), version=4)

        self.prepare_admitted_record = partial(
            prepare_admitted_record,
            pool=pool,
            registry=registry,
            home=home,
            environ=environ,
            budget=_SOURCE_READ,
            new_id=new_id,
        )
        self._launches = Launches(
            store,
            registry,
            home=home,
            environ=environ,
            budget=_SOURCE_READ,
            new_id=new_id,
            timers=timers,
        )
        self._recovery = OwnerRecordRecovery(
            RecordRecovery(
                store,
                budget=_SOURCE_READ,
                scan_limit=_SCAN_PAGE,
                check_interval_s=_RESCAN_SECONDS,
                timers=timers,
            ),
            stage_refresh,
            new_id,
        )
        self.pending_ends = PendingTurnEnds()
        self.switch_writer = SwitchWriter(
            pool,
            self._launches,
            attach=partial(self._launches.attach, machine=machine),
            recover=partial(self._recovery.recover, machine=machine),
            budget=_SOURCE_READ,
            pending_ends=self.pending_ends,
            read_extent=extent_reader(registry, environ),
            mode=delivery_mode,
            new_id=new_id,
        )

    async def run(self, *, interval: float, timers: Timers) -> None:
        self._recovery.scanner.set_timers(timers)
        self._launches.set_timers(timers)
        while True:
            try:
                await self.recover_once()
                report_scan("record-refresh", self._refresh_scan, now=timers.monotonic())
            except Exception as exc:
                if not has_infrastructure_error(exc):
                    raise
                logger.warning("record recovery pass deferred: {}: {}", type(exc).__name__, exc)
            await timers.asleep(interval)

    async def recover_once(self) -> None:
        changed = await self._recovery.scanner.wake_ids(self._machine)
        opened = await self._launches.wake_ids(
            self._machine, limit=_SCAN_PAGE, interval_s=_RESCAN_SECONDS
        )
        for agent_id in dict.fromkeys((*changed, *opened)):
            with isolated_item("record-recovery", f"agent {agent_id}"):
                await self._recover_idle(agent_id)
        await announce_refreshes(
            self._pool, self._bus, self._machine, _SCAN_PAGE, self._refresh_scan
        )

    async def _recover_idle(self, agent_id: int) -> None:
        try:
            incarnation = await admit_record_writer(
                self._pool, agent_id, self._machine, self._runtime_owner, home=self._home
            )
        except _OWNERSHIP_ERRORS as exc:
            logger.warning(
                "idle record writer deferred for agent {}: {}", agent_id, type(exc).__name__
            )
            return
        if incarnation is not None:
            await self.recover(incarnation, background=True)
            _ = await self._close_previous_turn(incarnation, background=True)

    async def before_turn(
        self,
        incarnation: RuntimeIncarnation,
        harness: Harness,
        *,
        resident: ResidentSession | None = None,
    ) -> bool:
        attached = await self._resident_is_attached(incarnation, harness, resident)
        if attached:
            await self._recover_sources(incarnation)
        else:
            await self.recover(incarnation)
        if not await self._close_previous_turn(incarnation):
            return False
        if attached:
            return True
        try:
            await self._launches.reserve(incarnation, self._machine, harness)
        except _OWNERSHIP_ERRORS as exc:
            logger.warning(
                "record launch intent deferred for agent {} harness {}: {}",
                incarnation.agent_id,
                harness.value,
                type(exc).__name__,
            )
            return False
        except _STEP_ERRORS as exc:
            logger.warning(
                "record launch reserve failed for agent {} harness {} (continuing turn): {}: {}",
                incarnation.agent_id,
                harness.value,
                type(exc).__name__,
                exc,
            )
        return True

    async def _resident_is_attached(
        self, incarnation: RuntimeIncarnation, harness: Harness, resident: ResidentSession | None
    ) -> bool:
        if resident is None:
            return False
        try:
            return await self._launches.attached_to(
                incarnation,
                self._machine,
                harness,
                resident.session_id,
                resident.process_generation,
            )
        except _STEP_ERRORS:
            return False

    async def _close_previous_turn(
        self, incarnation: RuntimeIncarnation, *, background: bool = False
    ) -> bool:
        async def close() -> None:
            head = await close_dangling_turn(self._pool, incarnation, self._delivery_mode)
            if head is not None and self._publish_head is not None:
                await self._publish_head(incarnation.agent_id, head)

        return await self._run_step(
            incarnation.agent_id, "close_turn", close, background=background
        )

    async def persist_live(
        self,
        incarnation: RuntimeIncarnation,
        settled: Callable[[tuple[BlockIdentity, ...]], None],
        *,
        resident: Callable[[], ResidentSession | None] | None = None,
    ) -> bool:
        try:
            lease = incarnation.write_lease
            current = resident() if resident is not None else None
            attached = lease is not None and await self._resident_is_attached(
                incarnation, Harness(lease.harness), current
            )
            if not attached:
                await self._launches.attach(incarnation, self._machine)
                await self._launches.ensure_current(incarnation, self._machine)
            return await self._recovery.seal_live(incarnation, self._machine, settled)
        except (*_OWNERSHIP_ERRORS, *_STEP_ERRORS) as exc:
            logger.warning(
                "Live record seal deferred for agent {}: {}",
                incarnation.agent_id,
                type(exc).__name__,
            )
            return False

    async def recover(self, incarnation: RuntimeIncarnation, *, background: bool = False) -> None:
        agent_id = incarnation.agent_id
        launch_steps: tuple[tuple[str, Callable[[], Awaitable[object]]], ...] = (
            ("attach", lambda: self._launches.attach(incarnation, self._machine)),
            ("ensure_current", lambda: self._launches.ensure_current(incarnation, self._machine)),
        )
        for step_name, run in launch_steps:
            if not await self._run_step(agent_id, step_name, run, background=background):
                return
        await self._recover_sources(incarnation, background=background)

    async def _recover_sources(
        self, incarnation: RuntimeIncarnation, *, background: bool = False
    ) -> None:
        agent_id = incarnation.agent_id
        if not await self._run_step(
            agent_id,
            "seal",
            lambda: self._recovery.recover(incarnation, self._machine, background=background),
            background=background,
        ):
            return
        _ = await self._run_step(
            agent_id,
            "usage",
            lambda: self._recovery.scanner.store.retry_usage(
                incarnation, self._machine, background=background
            ),
            background=background,
        )

    async def _run_step(
        self,
        agent_id: int,
        step_name: str,
        run: Callable[[], Awaitable[object]],
        *,
        background: bool = False,
    ) -> bool:
        try:
            _ = await run()
        except _OWNERSHIP_ERRORS as exc:
            logger.warning(
                "record recovery {} stopped for agent {}: {}",
                step_name,
                agent_id,
                type(exc).__name__,
            )
            return False
        except Exception as exc:
            if background or not isinstance(exc, _STEP_ERRORS):
                raise
            logger.warning(
                "record recovery {} deferred for agent {}: {}: {}",
                step_name,
                agent_id,
                type(exc).__name__,
                exc,
            )
        return True
