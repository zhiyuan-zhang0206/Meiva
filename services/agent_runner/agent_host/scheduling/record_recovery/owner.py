# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout

from agent.ownership.inbound import RuntimeOwnershipLostError
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import StaleSourceError
from services.agent_runner.agent_host.scheduling.record_recovery.files import SourceStamp
from services.agent_runner.agent_host.scheduling.record_recovery.model import PreparedSource
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import Reducer


@dataclass(frozen=True, slots=True)
class RecoveryPassOutcome:
    ownership_lost: bool
    schema_available: bool
    has_bindings: bool
    deferred: bool
    worked: bool
    observed_stamps: tuple[tuple[Path, SourceStamp | None], ...]


@dataclass(frozen=True, slots=True)
class OwnerRecordRecovery:
    scanner: RecordRecovery
    reduce: Reducer
    new_seal_id: Callable[[], UUID]

    async def recover(self, incarnation: RuntimeIncarnation, machine: str) -> None:
        _ = await self._run(incarnation, machine, mid_turn=False)

    async def recover_mid_turn(
        self, incarnation: RuntimeIncarnation, machine: str
    ) -> RecoveryPassOutcome:
        return await self._run(incarnation, machine, mid_turn=True)

    async def _run(
        self, incarnation: RuntimeIncarnation, machine: str, *, mid_turn: bool
    ) -> RecoveryPassOutcome:
        deferred = False
        worked = False
        has_bindings = False
        observed_stamps: tuple[tuple[Path, SourceStamp | None], ...] = ()
        while True:
            try:
                scan = await self.scanner.prepare_pass(incarnation, machine, mid_turn=mid_turn)
            except (DatabaseError, PoolTimeout) as exc:
                logger.warning(
                    "record recovery could not load the source cursor: {}", type(exc).__name__
                )
                return RecoveryPassOutcome(
                    ownership_lost=False,
                    schema_available=True,
                    has_bindings=has_bindings,
                    deferred=True,
                    worked=worked,
                    observed_stamps=observed_stamps,
                )
            if not scan.schema_available:
                return RecoveryPassOutcome(
                    ownership_lost=False,
                    schema_available=False,
                    has_bindings=False,
                    deferred=False,
                    worked=worked,
                    observed_stamps=(),
                )
            has_bindings = scan.has_bindings
            observed_stamps = scan.observed_stamps
            if scan.deferred:
                deferred = True
            if not scan.prepared:
                return RecoveryPassOutcome(
                    ownership_lost=False,
                    schema_available=True,
                    has_bindings=has_bindings,
                    deferred=deferred,
                    worked=worked,
                    observed_stamps=observed_stamps,
                )
            worked = True
            progressed = False
            for source in scan.prepared:
                try:
                    sealed = await self.scanner.store.seal(
                        incarnation, source, self.new_seal_id(), reduce=self.reduce
                    )
                except (RuntimeOwnershipLostError, StaleIncarnationError):
                    return RecoveryPassOutcome(
                        ownership_lost=True,
                        schema_available=True,
                        has_bindings=has_bindings,
                        deferred=deferred,
                        worked=worked,
                        observed_stamps=observed_stamps,
                    )
                except StaleSourceError as exc:
                    deferred = True
                    logger.debug("record recovery will retry with a fresh source: {}", str(exc))
                    continue
                except (DatabaseError, PoolTimeout) as exc:
                    deferred = True
                    logger.warning("record recovery will retry its seal: {}", type(exc).__name__)
                    continue
                if _made_progress(source, sealed=sealed):
                    progressed = True
            if not progressed:
                return RecoveryPassOutcome(
                    ownership_lost=False,
                    schema_available=True,
                    has_bindings=has_bindings,
                    deferred=deferred,
                    worked=worked,
                    observed_stamps=observed_stamps,
                )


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
