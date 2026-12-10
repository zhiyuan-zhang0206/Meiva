# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

import time
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout

from agent.ownership.inbound import RuntimeOwnershipLostError
from base.agents.runtime_events.timing import BlockIdentity
from base.deploy.timing import LIVE_SEAL_SOFT_BUDGET_S
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import StaleSourceError
from services.agent_runner.agent_host.scheduling.record_recovery.model import PreparedSource
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import (
    FrozenSources,
    RecordRecovery,
)
from services.agent_runner.agent_host.scheduling.record_recovery.store import Reducer


@dataclass(frozen=True, slots=True)
class OwnerRecordRecovery:
    scanner: RecordRecovery
    reduce: Reducer
    new_seal_id: Callable[[], UUID]

    async def recover(
        self, incarnation: RuntimeIncarnation, machine: str, *, frozen: FrozenSources | None = None
    ) -> None:
        _ = await self._seal(incarnation, machine, frozen=frozen)

    async def seal_live(
        self,
        incarnation: RuntimeIncarnation,
        machine: str,
        settled: Callable[[tuple[BlockIdentity, ...]], None],
        *,
        soft_budget_seconds: float | None = LIVE_SEAL_SOFT_BUDGET_S,
    ) -> bool:
        lease = incarnation.write_lease
        if lease is None or lease.epoch is None:
            return False
        return await self._seal(
            incarnation,
            machine,
            epoch=lease.epoch,
            settled=settled,
            soft_budget_seconds=soft_budget_seconds,
        )

    async def _seal(
        self,
        incarnation: RuntimeIncarnation,
        machine: str,
        *,
        epoch: int | None = None,
        frozen: FrozenSources | None = None,
        settled: Callable[[tuple[BlockIdentity, ...]], None] | None = None,
        soft_budget_seconds: float | None = None,
    ) -> bool:
        deadline = None if soft_budget_seconds is None else time.monotonic() + soft_budget_seconds
        while True:
            try:
                prepared = await self.scanner.prepare(
                    incarnation, machine, epoch=epoch, frozen=frozen
                )
            except (DatabaseError, PoolTimeout) as exc:
                logger.warning(
                    "record writer could not load the source cursor: {}", type(exc).__name__
                )
                return False
            if not prepared:
                return True
            progressed = False
            deferred = False
            for source in prepared:
                try:
                    sealed = await self.scanner.store.seal(
                        incarnation, source, self.new_seal_id(), reduce=self.reduce, settled=settled
                    )
                except (RuntimeOwnershipLostError, StaleIncarnationError) as exc:
                    self.scanner.note_seal_result(source, exc)
                    return False
                except (StaleSourceError, DatabaseError, PoolTimeout, ValueError) as exc:
                    self.scanner.note_seal_result(source, exc)
                    deferred = True
                    continue
                advanced = _made_progress(source, sealed=sealed)
                if sealed or advanced:
                    self.scanner.note_seal_result(source)
                    progressed = progressed or advanced
                else:
                    self.scanner.note_seal_result(
                        source, StaleSourceError("record seal did not commit")
                    )
                    deferred = True
            if not progressed:
                return not deferred
            if deadline is not None and time.monotonic() >= deadline:
                return False


def _made_progress(source: PreparedSource, *, sealed: bool) -> bool:
    if not sealed:
        check = source.batch.checkpoint
        return (
            check is not None
            and not check.complete
            and source.observation != source.watermark.observation
        )
    return (
        source.batch.cut != source.watermark.cut
        or source.observation != source.watermark.observation
    )
