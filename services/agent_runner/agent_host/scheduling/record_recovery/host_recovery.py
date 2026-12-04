# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from agent.ownership.hosted import admit_record_writer
from agent.ownership.inbound import RuntimeOwnershipLostError
from base.agents.incarnation.write_lease import lock_runtime_writer
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.clock import Timers
from base.db.rows import IdRow, aquery_all
from base.db.transaction import async_write_transaction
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
from services.agent_runner.agent_host.runtime_timeline import (
    close_dangling_turns,
    seal_record_timeline,
    timeline_schema,
)
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import available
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

    async def run(self, *, interval: float, timers: Timers) -> None:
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
        try:
            dangling = await self._dangling_turn_wakes()
        except (DatabaseError, PoolTimeout) as exc:
            logger.warning("dangling turn scan deferred: {}", type(exc).__name__)
            dangling = []
        for agent_id in dict.fromkeys((*changed, *opened, *dangling)):
            await self._recover_idle(agent_id)
        try:
            await announce_refreshes(self._pool, self._bus, self._machine, _SCAN_PAGE)
        except (DatabaseError, PoolTimeout) as exc:
            logger.warning("record recovery refresh deferred: {}", type(exc).__name__)

    async def _dangling_turn_wakes(self) -> list[int]:
        async with self._pool.connection() as conn:
            if not await available(conn) or not await timeline_schema(conn):
                return []
            rows = await aquery_all(
                conn,
                IdRow,
                """
                SELECT m.id
                FROM agents_meta m
                JOIN agent_runtime_streams s ON s.agent_id=m.id AND s.active
                CROSS JOIN LATERAL (
                    SELECT opened.epoch, opened.context_id, opened.turn_id, opened.seq
                    FROM agent_runtime_events opened
                    WHERE opened.agent_id=m.id AND opened.kind='turn_opened'
                      AND opened.turn_id IS NOT NULL
                    ORDER BY opened.seq DESC LIMIT 1
                ) last_open
                JOIN agent_harness_epochs e ON e.agent_id=m.id AND e.seq=last_open.epoch
                WHERE m.machine=%s AND m.status='idling'
                  AND (e.ended_at IS NOT NULL OR m.harness<>'meiva')
                  AND NOT EXISTS (
                      SELECT 1 FROM agent_runtime_events closed
                      WHERE closed.agent_id=m.id
                        AND closed.context_id=last_open.context_id
                        AND closed.turn_id=last_open.turn_id
                        AND closed.kind='turn_ended'
                        AND closed.seq>last_open.seq
                  )
                ORDER BY m.id LIMIT %s
                """,
                (self._machine, _SCAN_PAGE),
            )
        return [row.id for row in rows]

    async def _recover_idle(self, agent_id: int) -> None:
        try:
            incarnation = await admit_record_writer(
                self._pool, agent_id, self._machine, self._runtime_owner, home=self._home
            )
        except (DatabaseError, PoolTimeout, StaleIncarnationError) as exc:
            logger.warning("idle record writer deferred: {}", type(exc).__name__)
            return
        if incarnation is not None:
            await self.recover(incarnation, close_current_epoch_turns=True)

    async def before_turn(
        self,
        incarnation: RuntimeIncarnation,
        harness: Harness,
    ) -> bool:
        await self.recover(incarnation, close_current_epoch_turns=True)
        try:
            await self._launches.reserve(incarnation, self._machine, harness)
        except (
            DatabaseError,
            PoolTimeout,
            RuntimeOwnershipLostError,
            StaleSourceError,
            StaleIncarnationError,
        ) as exc:
            logger.warning(
                "record launch intent deferred for agent {} harness {}: {}",
                incarnation.agent_id,
                harness.value,
                type(exc).__name__,
            )
            return False
        return True

    async def recover(
        self,
        incarnation: RuntimeIncarnation,
        *,
        close_current_epoch_turns: bool = False,
    ) -> None:
        try:
            await self._launches.close_ended(incarnation, self._machine)
            await self._launches.attach(incarnation, self._machine)
            await self._launches.ensure_current(incarnation, self._machine)
            await self._recovery.recover(incarnation, self._machine)
            await self._close_dangling_turns(
                incarnation, include_current_epoch=close_current_epoch_turns
            )
        except (
            DatabaseError,
            PoolTimeout,
            RuntimeOwnershipLostError,
            StaleSourceError,
            StaleIncarnationError,
        ) as exc:
            logger.warning(
                "record recovery deferred for agent {}: {}",
                incarnation.agent_id,
                type(exc).__name__,
            )

    async def _close_dangling_turns(
        self,
        incarnation: RuntimeIncarnation,
        *,
        include_current_epoch: bool,
    ) -> None:
        if incarnation.write_lease is None:
            return
        async with async_write_transaction(self._pool) as conn:
            if not await available(conn) or not await timeline_schema(conn):
                return
            _ = await lock_runtime_writer(conn, incarnation)
            head = await close_dangling_turns(
                conn,
                incarnation,
                self._delivery_mode,
                include_current_epoch=include_current_epoch,
            )
        if head is not None and self._publish_head is not None:
            await self._publish_head(incarnation.agent_id, head)
