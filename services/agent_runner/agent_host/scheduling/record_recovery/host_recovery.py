# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from agent.ownership.hosted import admit_record_writer
from agent.ownership.inbound import RuntimeOwnershipLostError
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import Timers
from base.events.live.bus import EventBus
from base.lm.harness.antigravity.timing_store import MAX_SIDECAR_BYTES
from base.lm.harness.registration import SecureRandom
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session.transcript.record_file import (
    BLOCK_BYTES,
    MAX_BLOCK_BYTES,
    UnreadRows,
)
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError
from services.agent_runner.agent_host.runtime_timeline import seal_record_timeline
from services.agent_runner.agent_host.scheduling.record_recovery.effects import (
    announce_refreshes,
    stage_refresh,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import ReadBudget
from services.agent_runner.agent_host.scheduling.record_recovery.launches import Launches
from services.agent_runner.agent_host.scheduling.record_recovery.mid_turn import (
    MidTurnPassResult,
    MidTurnRecovery,
    MidTurnRecoveryPolicy,
)
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import (
    PublishHead,
    RecordStore,
    StaleSourceError,
)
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
_MID_TURN_POLICY = MidTurnRecoveryPolicy()


class HostRecordRecovery:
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
    ) -> None:
        self._pool = pool
        self._bus = bus
        self._machine = machine
        self._home = home
        self._runtime_owner = runtime_owner
        self._timers = timers
        self._delivery_mode = delivery_mode
        self._publish_head = publish_head
        store = RecordStore(
            pool,
            timeline=seal_record_timeline,
            produce_timeline=RecordTimeline(delivery_mode, UnreadRows()),
            publish_head=publish_head,
        )

        def new_id() -> UUID:
            return UUID(bytes=rng.randbytes(16), version=4)

        self._launches = Launches(
            store, registry, home=home, environ=environ, budget=_SOURCE_READ, new_id=new_id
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

    @property
    def pool(self) -> AsyncConnectionPool[AsyncConnection]:
        return self._pool

    @property
    def delivery_mode(self) -> UserDeliveryMode:
        return self._delivery_mode

    @property
    def publish_head(self) -> PublishHead | None:
        return self._publish_head

    async def run(self, *, interval: float, timers: Timers) -> None:
        self._timers = timers
        self._recovery.scanner.set_timers(timers)
        while True:
            await self.recover_once()
            await timers.asleep(interval)

    async def recover_once(self) -> None:
        try:
            changed = await self._recovery.scanner.wake_ids(self._machine)
        except (DatabaseError, PoolTimeout) as exc:
            logger.warning("record recovery scan deferred: {}", type(exc).__name__)
            changed = []
        try:
            opened = await self._launches.wake_ids(
                self._machine, limit=_SCAN_PAGE, interval_s=_RESCAN_SECONDS
            )
        except (DatabaseError, PoolTimeout) as exc:
            logger.warning("record launch scan deferred: {}", type(exc).__name__)
            opened = []
        for agent_id in dict.fromkeys((*changed, *opened)):
            await self._recover_idle(agent_id)
        try:
            await announce_refreshes(self._pool, self._bus, self._machine, _SCAN_PAGE)
        except (DatabaseError, PoolTimeout) as exc:
            logger.warning("record recovery refresh deferred: {}", type(exc).__name__)

    async def _recover_idle(self, agent_id: int) -> None:
        try:
            incarnation = await admit_record_writer(
                self._pool, agent_id, self._machine, self._runtime_owner, home=self._home
            )
        except (DatabaseError, PoolTimeout, StaleIncarnationError) as exc:
            logger.warning("idle record writer deferred: {}", type(exc).__name__)
            return
        if incarnation is not None:
            await self.recover(incarnation)

    async def before_turn(
        self,
        incarnation: RuntimeIncarnation,
        harness: Harness,
    ) -> bool:
        await self.recover(incarnation)
        try:
            await self._launches.reserve(incarnation, self._machine, harness)
        except (
            DatabaseError,
            PoolTimeout,
            RuntimeOwnershipLostError,
            StaleSourceError,
            StaleIncarnationError,
        ) as exc:
            logger.warning("record launch intent deferred: {}", type(exc).__name__)
            return False
        return True

    async def recover(self, incarnation: RuntimeIncarnation) -> None:
        try:
            _ = await self._launches.attach(incarnation, self._machine)
            await self._recovery.recover(incarnation, self._machine)
        except (
            DatabaseError,
            PoolTimeout,
            RuntimeOwnershipLostError,
            StaleSourceError,
            StaleIncarnationError,
        ) as exc:
            logger.warning("record recovery deferred: {}", type(exc).__name__)

    def mid_turn(
        self,
        incarnation: RuntimeIncarnation,
        *,
        timers: Timers | None = None,
        policy: MidTurnRecoveryPolicy = _MID_TURN_POLICY,
    ) -> MidTurnRecovery:
        clock = timers or self._timers
        if clock is None:
            raise RuntimeError("mid-turn record recovery requires timers")

        async def run_pass(*, check_launch: bool) -> MidTurnPassResult:
            return await self._recover_mid_turn_once(incarnation, check_launch=check_launch)

        return MidTurnRecovery(run_pass, timers=clock, policy=policy)

    async def _recover_mid_turn_once(
        self, incarnation: RuntimeIncarnation, *, check_launch: bool
    ) -> MidTurnPassResult:
        launch_pending = False
        if check_launch:
            try:
                launch_pending = await self._launches.attach(
                    incarnation, self._machine, mid_turn=True
                )
            except (RuntimeOwnershipLostError, StaleIncarnationError):
                return MidTurnPassResult(keep_watching=False)
            except (DatabaseError, PoolTimeout, StaleSourceError) as exc:
                logger.debug("mid-turn record launch attach deferred: {}", type(exc).__name__)
                return MidTurnPassResult(
                    keep_watching=True,
                    launch_pending=True,
                    retry_needed=True,
                )
        outcome = await self._recovery.recover_mid_turn(incarnation, self._machine)
        if outcome.ownership_lost or not outcome.schema_available:
            return MidTurnPassResult(keep_watching=False)
        if not outcome.has_bindings and not launch_pending:
            return MidTurnPassResult(keep_watching=False)
        return MidTurnPassResult(
            keep_watching=True,
            observed_stamps=outcome.observed_stamps,
            launch_pending=launch_pending,
            retry_needed=outcome.deferred or launch_pending,
            worked=outcome.worked,
        )
