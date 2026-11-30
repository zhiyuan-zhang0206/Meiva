# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from agent.ownership.inbound import RuntimeOwnershipLostError
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.events.live.bus import EventBus
from base.lm.harness.registration import SecureRandom
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session.transcript.record_file import BLOCK_BYTES, UnreadRows
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError
from services.agent_runner.agent_host.runtime_timeline import seal_record_timeline
from services.agent_runner.agent_host.scheduling.record_recovery.effects import (
    announce_refreshes,
    stage_refresh,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import ReadBudget
from services.agent_runner.agent_host.scheduling.record_recovery.launches import Launches
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import (
    PublishHead,
    RecordStore,
    StaleSourceError,
)
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import RecordTimeline

_SOURCE_READ = ReadBudget(max_bytes=BLOCK_BYTES, max_rows=256, max_prefix_bytes=BLOCK_BYTES)
_SCAN_PAGE = 64
_RESCAN_SECONDS = 1.0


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
        delivery_mode: UserDeliveryMode = UserDeliveryMode.SDK,
        publish_head: PublishHead | None = None,
    ) -> None:
        self._pool = pool
        self._bus = bus
        self._machine = machine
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
        self.owner = OwnerRecordRecovery(
            RecordRecovery(
                store, budget=_SOURCE_READ, scan_limit=_SCAN_PAGE, check_interval_s=_RESCAN_SECONDS
            ),
            stage_refresh,
            new_id,
        )

    async def supplement_wakes(self, wakes: list[int]) -> list[int]:
        try:
            opened = await self._launches.wake_ids(
                self._machine, limit=_SCAN_PAGE, interval_s=_RESCAN_SECONDS
            )
        except (DatabaseError, PoolTimeout) as exc:
            logger.warning("record launch scan deferred: {}", type(exc).__name__)
            return wakes
        try:
            await announce_refreshes(self._pool, self._bus, self._machine, _SCAN_PAGE)
        except (DatabaseError, PoolTimeout) as exc:
            logger.warning("record recovery refresh deferred: {}", type(exc).__name__)
        return list(dict.fromkeys((*wakes, *opened)))

    async def before_turn(
        self,
        incarnation: RuntimeIncarnation,
        harness: Harness,
    ) -> bool:
        await self.after_turn(incarnation)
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

    async def after_turn(self, incarnation: RuntimeIncarnation) -> None:
        try:
            await self._launches.attach(incarnation, self._machine)
            await self.owner.recover(incarnation, self._machine)
        except (
            DatabaseError,
            PoolTimeout,
            RuntimeOwnershipLostError,
            StaleSourceError,
            StaleIncarnationError,
        ) as exc:
            logger.warning("record recovery deferred: {}", type(exc).__name__)
