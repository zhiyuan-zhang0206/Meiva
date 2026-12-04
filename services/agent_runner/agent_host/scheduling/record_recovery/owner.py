# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout

from agent.ownership.inbound import RuntimeOwnershipLostError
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
        while True:
            try:
                if frozen is None:
                    prepared = await self.scanner.prepare(incarnation, machine)
                else:
                    prepared = await self.scanner.prepare(incarnation, machine, frozen=frozen)
            except (DatabaseError, PoolTimeout) as exc:
                logger.warning(
                    "record recovery could not load the source cursor: {}", type(exc).__name__
                )
                return
            if not prepared:
                return
            progressed = False
            for source in prepared:
                try:
                    sealed = await self.scanner.store.seal(
                        incarnation, source, self.new_seal_id(), reduce=self.reduce
                    )
                except (RuntimeOwnershipLostError, StaleIncarnationError):
                    return
                except StaleSourceError as exc:
                    logger.debug("record recovery will retry with a fresh source: {}", str(exc))
                    continue
                except (DatabaseError, PoolTimeout) as exc:
                    logger.warning("record recovery will retry its seal: {}", type(exc).__name__)
                    continue
                if _made_progress(source, sealed=sealed):
                    progressed = True
            if not progressed:
                return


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
