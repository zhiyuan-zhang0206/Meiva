"""Fair admission gate for hosted turns.

The gate bounds how many turns execute concurrently on one host; excess turns
queue and are served in arrival order. It deliberately does not reimplement
scheduling: ``TurnScheduler`` (``services/agent_runner/agent_host/dispatcher.py``) already
guarantees at most one turn task per agent, so each agent holds at most one
ticket, and a completed turn's next request is a new ticket at the tail.
Together that is ticket rotation — arrival-order service, per-agent single
flight, no starvation across agents.

The queue primitive stays ``asyncio.Semaphore``, whose waiters wake in FIFO
order (CPython 3.12 wakes the oldest live waiter; locked by the wake-order test
in services/agent_runner/agent_host/tests/dispatch/test_turn_admission.py). This class adds what the bare
semaphore cannot express:

- **The waiting state.** A waiter is registered in this gate
  BEFORE the acquire await, so there is no window in which a parked turn is
  invisible to the beat loop's queue report.
- **Observability.** Queue depth, current waiter ages and served-wait counters
  feed the daemon's ``/stats``; the beat loop reports each waiter that crosses
  the alert bound once per episode as the ``host_admission_wait_exceeded``
  anomaly event. Metrics are read-only; the event is a signal, never a
  cancellation.

``limit <= 0`` disables the gate: ``admit()`` yields without touching any
state, preserving the documented zero-limit semantics.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from random import Random
from uuid import UUID

from loguru import logger
from psycopg import OperationalError

from agent.ownership.hosted import (
    AdmittedRecordChangedError,
    PreparedRecordActivation,
    ResidentAdmissionNeedsPreflightError,
    admit_hosted_runtime,
)
from base.clock.ids import new_uuid
from base.db.protocols import AsyncPool, DatabaseLike
from base.native_process.runtime_incarnation import RuntimeIncarnation


class TurnAdmission:
    """Slot gate plus wait bookkeeping for one host process's hosted turns."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._slots = asyncio.Semaphore(limit) if limit > 0 else None
        # agent_id -> wait start (time.monotonic()) while parked at the gate.
        self._waiting: dict[int, float] = {}
        # Agents already reported for their CURRENT wait episode (alert dedup).
        self._alerted: set[int] = set()
        self.waits_total = 0
        self.wait_seconds_total = 0.0
        self.wait_seconds_max = 0.0

    @property
    def enabled(self) -> bool:
        return self._slots is not None

    @property
    def waiting(self) -> int:
        return len(self._waiting)

    @asynccontextmanager
    async def admit(self, agent_id: int) -> AsyncGenerator[None, None]:
        """Hold one slot for this turn, queuing first-in-first-out when full.

        Registration precedes the acquire await by construction: the ``queued``
        check and the registration run with no await between them and
        the semaphore's own fast path is synchronous, so a registered waiter is
        exactly a turn that had to queue.
        """
        if self._slots is None:
            yield
            return
        started = time.monotonic()
        queued = self._slots.locked()
        if queued:
            self._waiting[agent_id] = started
        try:
            await self._slots.acquire()
        except BaseException:
            if queued:
                self._leave_queue(agent_id)
            raise
        if queued:
            self._leave_queue(agent_id)
            waited = time.monotonic() - started
            self.waits_total += 1
            self.wait_seconds_total += waited
            self.wait_seconds_max = max(self.wait_seconds_max, waited)
        try:
            yield
        finally:
            self._slots.release()

    def _leave_queue(self, agent_id: int) -> None:
        self._waiting.pop(agent_id, None)
        self._alerted.discard(agent_id)

    def is_waiting(self, agent_id: int) -> bool:
        """True while ``agent_id``'s turn queues at the gate.

        Wait length is observability (``/stats`` + the ``host_admission_wait_exceeded`` event),
        never a cancellation trigger.
        """
        return agent_id in self._waiting

    def long_waiters(self, threshold_s: float) -> list[tuple[int, float]]:
        """Waiters at or past ``threshold_s``, each reported once per episode.

        Called from the daemon's beat loop; a still-queued waiter is marked, so
        it does not re-fire on the next beat, and the mark clears when the wait
        ends (served or cancelled) so its NEXT wait can alert again.
        """
        now = time.monotonic()
        reported: list[tuple[int, float]] = []
        for agent_id, started in self._waiting.items():
            waited = now - started
            if waited >= threshold_s and agent_id not in self._alerted:
                self._alerted.add(agent_id)
                reported.append((agent_id, waited))
        return reported

    def payload(self) -> dict[str, object]:
        """The ``/stats`` admission block."""
        now = time.monotonic()
        return {
            "admission_limit": self.limit,
            "admission_waiting": len(self._waiting),
            "admission_waiting_agents": {
                str(agent_id): round(now - started, 1)
                for agent_id, started in sorted(self._waiting.items())
            },
            "admission_waits_total": self.waits_total,
            "admission_wait_seconds_total": round(self.wait_seconds_total, 1),
            "admission_wait_seconds_max": round(self.wait_seconds_max, 1),
        }


type ReadAdmissionRecord = Callable[[], Awaitable[PreparedRecordActivation | None]]
type PrepareAdmissionRecord = Callable[[int, str], ReadAdmissionRecord]

# meiva:link agent/ownership/README.md
_RECORD_PREFLIGHT_ATTEMPTS = 3


class AdmissionAttempts:
    def __init__(
        self,
        rng: Random,
        pool: AsyncPool,
        *,
        home: Path,
        prepare_admitted_record: PrepareAdmissionRecord | None = None,
    ) -> None:
        self._rng = rng
        self._pool = pool
        self._home = home
        self._prepare_admitted_record = prepare_admitted_record
        self._unresolved: dict[int, UUID] = {}

    async def claim(
        self,
        agent_id: int,
        machine: str,
        owner: UUID,
        *,
        db: DatabaseLike,
        resident: RuntimeIncarnation | None,
    ) -> RuntimeIncarnation | None:
        previous = self._unresolved.get(agent_id)
        attempt_id = previous if previous is not None else new_uuid(self._rng)
        commit = partial(
            admit_hosted_runtime,
            self._pool,
            agent_id,
            machine,
            owner,
            db=db,
            home=self._home,
            resident=resident,
            admission_attempt_id=attempt_id,
            check_receipt=previous is not None,
        )
        try:
            admitted = await self._admit(
                agent_id,
                machine,
                commit,
                try_resident=previous is None
                and resident is not None
                and resident.write_lease is not None,
            )
        except BlockingIOError:
            return None
        except (OperationalError, asyncio.CancelledError):
            self._unresolved[agent_id] = attempt_id
            raise
        _ = self._unresolved.pop(agent_id, None)
        return admitted

    async def _admit(
        self,
        agent_id: int,
        machine: str,
        commit: Callable[..., Awaitable[RuntimeIncarnation | None]],
        *,
        try_resident: bool,
    ) -> RuntimeIncarnation | None:
        if try_resident and self._prepare_admitted_record is not None:
            try:
                return await commit(require_active_resident=True)
            except ResidentAdmissionNeedsPreflightError:
                return await self._admit_with_preflight(agent_id, machine, commit)
        return await self._admit_with_preflight(agent_id, machine, commit)

    async def _admit_with_preflight(
        self,
        agent_id: int,
        machine: str,
        commit: Callable[..., Awaitable[RuntimeIncarnation | None]],
    ) -> RuntimeIncarnation | None:
        if self._prepare_admitted_record is None:
            return await commit()
        sample = self._prepare_admitted_record(agent_id, machine)
        for _ in range(_RECORD_PREFLIGHT_ATTEMPTS):
            try:
                prepared = await sample()
            except (OSError, ValueError) as exc:
                logger.warning(
                    "Agent {} could not prepare runtime stream admission: {}", agent_id, exc
                )
                return await commit()
            try:
                return await commit(prepared_record=prepared)
            except AdmittedRecordChangedError:
                continue
        logger.warning(
            "Agent {} runtime stream activation deferred: external record changed in {} consecutive attempts",
            agent_id,
            _RECORD_PREFLIGHT_ATTEMPTS,
        )
        return await commit()
