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
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import Reducer


@dataclass(frozen=True, slots=True)
class OwnerRecordRecovery:
    scanner: RecordRecovery
    reduce: Reducer
    new_seal_id: Callable[[], UUID]

    async def recover(self, incarnation: RuntimeIncarnation, machine: str) -> None:
        try:
            prepared = await self.scanner.prepare(incarnation, machine)
        except (DatabaseError, PoolTimeout) as exc:
            logger.warning(
                "record recovery could not load the source cursor: {}", type(exc).__name__
            )
            return
        for source in prepared:
            try:
                _ = await self.scanner.store.seal(
                    incarnation, source, self.new_seal_id(), reduce=self.reduce
                )
            except (RuntimeOwnershipLostError, StaleIncarnationError):
                return
            except StaleSourceError as exc:
                logger.debug("record recovery will retry with a fresh source: {}", str(exc))
            except (DatabaseError, PoolTimeout) as exc:
                logger.warning("record recovery will retry its seal: {}", type(exc).__name__)


async def merge_wakes(
    inbound: list[int],
    machine: str,
    recovery: OwnerRecordRecovery | None,
) -> list[int]:
    if recovery is None:
        return inbound
    try:
        sources = await recovery.scanner.wake_ids(machine)
    except (DatabaseError, PoolTimeout) as exc:
        logger.warning("record recovery wake scan deferred: {}", type(exc).__name__)
        return inbound
    return list(dict.fromkeys((*inbound, *sources)))
