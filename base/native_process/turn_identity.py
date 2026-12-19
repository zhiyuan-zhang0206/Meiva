"""The actual resources retained by one hosted turn's composition root."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Literal, Never
from uuid import UUID

from base.log import logger
from base.native_process.runtime_incarnation import (
    CheckpointSeal,
    ClaimAttempt,
    RowDisposition,
    RowVerdict,
    StopReceipt,
    StopRequest,
    StopTarget,
)
from base.native_process.stop_timing import CANCEL_UNWIND_TIMEOUT_S


@dataclass(frozen=True)
class ClaimedInput:
    item_id: str
    text: str
    source: str | None
    inbound_id: int | None
    browser_send_id: str | None = None


# meiva:note
# The identity of one hosted turn Task within its service; never held by the model cache.
@dataclass
class HostedTurnResources:
    service: HostedServiceResources | None = None
    meiva_harness_turn: MeivaHarnessTurn | None = None
    observe_claimed_input: Callable[[ClaimedInput], None] | None = None

    def require_service(self) -> HostedServiceResources:
        """Late work needs the actual service lifespan, beyond this turn's return."""
        if self.service is None:
            raise RuntimeError("hosted asynchronous resources require their service owner")
        return self.service


class HostedServiceResources:
    """The host's cross-turn completion span, joined before its database pools close.

    A late failure is retained and reported immediately without cancelling other
    turns. Only service stop/join raises it. Its original resource scope stays
    alive with the failure; observing an error never certifies resource cleanup.
    """

    def __init__(self) -> None:
        self._tasks = asyncio.TaskGroup()
        self._started = False
        self._closed = False
        self._joined = False
        self._pending: set[asyncio.Task[object]] = set()
        self._turns: set[asyncio.Task[object]] = set()
        self.failures: list[tuple[HostedTurnResources, BaseException]] = []

    async def turn(self) -> HostedTurnResources:
        if self._closed:
            raise RuntimeError("hosted resource service is already closed")
        if not self._started:
            await self._tasks.__aenter__()
            self._started = True
        return HostedTurnResources(service=self)

    @contextmanager
    def hold_turn(self, task: asyncio.Task[object] | None) -> Generator[None]:
        """Pool closure also waits for the actual roots that can create more resource work."""
        if task is None:
            raise RuntimeError("a hosted turn requires its actual task owner")
        self._turns.add(task)
        try:
            yield
        finally:
            self._turns.discard(task)

    def watch(self, operation: Coroutine[object, Never, None], *, name: str) -> asyncio.Task[None]:
        """Start a subscription whose invocation consumes its observed result."""
        task = self._tasks.create_task(operation, name=name)
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        return task

    def _require_task_scope(self, scope: HostedTurnResources) -> None:
        if scope.service is not self:
            raise RuntimeError("a hosted task requires its original service scope")
        if self._closed and self.joined:
            raise RuntimeError("hosted resource service has already joined")

    # meiva:note
    # Keep a foreground child inside the service join span while its caller classifies its outcome.
    # meiva:link base/native_process/README.md
    def hold_task(self, scope: HostedTurnResources, task: asyncio.Task[object]) -> None:
        self._require_task_scope(scope)
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    # meiva:note
    # Retain an original turn child without changing its result or cancelling siblings.
    # Existing turns may create settlement work after service stop begins; `_pending` keeps
    # that actual `Task` inside the join deadline even if its caller returned or raised, while
    # `settled` excludes bounded handled aborts from `failures`.
    # meiva:link base/native_process/README.md
    def retain_task(
        self,
        scope: HostedTurnResources,
        task: asyncio.Task[object],
        *,
        settled: tuple[type[BaseException], ...] = (),
    ) -> None:
        self._require_task_scope(scope)
        self._pending.add(task)
        task.add_done_callback(partial(self._collect_task, scope, settled))

    def _collect_task(
        self,
        scope: HostedTurnResources,
        settled: tuple[type[BaseException], ...],
        task: asyncio.Task[object],
    ) -> None:
        self._pending.discard(task)
        if not task.cancelled():
            error = task.exception()
            if error is not None and not isinstance(error, settled):
                self.record_failure(scope, error, name=task.get_name())

    def record_failure(
        self, scope: HostedTurnResources, error: BaseException, *, name: str
    ) -> None:
        if any(prior is scope and previous is error for prior, previous in self.failures):
            return
        self.failures.append((scope, error))
        logger.opt(exception=error).error(
            "late hosted resource failure retained until service stop/join: {name}", name=name
        )

    @property
    def joined(self) -> bool:
        return self._joined or (not self._started and not self._turns and not self._pending)

    async def _wait_until_deadline(
        self, deadline: float
    ) -> tuple[set[asyncio.Task[object]], asyncio.CancelledError | None]:
        loop = asyncio.get_running_loop()
        cancellation: asyncio.CancelledError | None = None
        pending: set[asyncio.Task[object]] = {
            task for task in self._pending | self._turns if not task.done()
        }
        while pending and loop.time() < deadline:
            try:
                await asyncio.wait(pending, timeout=max(0, deadline - loop.time()))
                pending = {task for task in self._pending | self._turns if not task.done()}
            except asyncio.CancelledError as error:
                cancellation = error
                pending = {task for task in self._pending | self._turns if not task.done()}
        return pending, cancellation

    async def aclose(self, *, deadline: float | None = None) -> None:
        """Bound actual join by the host's remaining cancellation-diagnostic budget.

        On expiry the group and exact tasks stay owned. The daemon must leave
        their clients/pools open for its existing hard-exit boundary; a timed
        wait cannot make an unfinished poll or domain close safe to release.
        """
        self._closed = True
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + CANCEL_UNWIND_TIMEOUT_S
        pending, cancellation = await self._wait_until_deadline(deadline)
        errors = [error for _scope, error in self.failures]
        if cancellation is not None:
            errors.insert(0, cancellation)
        if pending:
            error = TimeoutError(
                "hosted resource service join remains unfinished: "
                + ", ".join(sorted(task.get_name() for task in pending))
            )
            logger.opt(exception=error).error(
                "hosted resource service exhausted its join budget; "
                "original tasks and clients remain owned until host hard exit"
            )
            errors.append(error)
        elif self._started and not self._joined:
            await self._tasks.__aexit__(None, None, None)
            self._joined = True
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("late hosted resource failures", errors)


class MeivaHarnessTurn:
    def __init__(
        self,
        agent_id: int,
        lease_id: UUID,
        turn: int,
        poll_stop: Callable[[Literal["restart"] | None], Awaitable[StopRequest | None]],
        *,
        started_at: datetime | None = None,
        generation: UUID | None = None,
    ) -> None:
        self.agent_id = agent_id
        self.lease_id = lease_id
        self.turn = turn
        self.started_at: datetime | None = started_at
        self._stop_target = StopTarget(generation, lease_id, turn)
        self.context_version = 0
        self.poll_stop = poll_stop
        self.deliver_stop: Callable[[StopRequest], bool] = self.accept_stop
        self._verdicts: dict[ClaimAttempt, RowDisposition] = {}
        self._requests: dict[int, StopRequest] = {}
        self._effective_stops: set[int] = set()
        self.active_stop: StopRequest | None = None
        self.first_stop: StopRequest | None = None

    def record(self, attempt: ClaimAttempt, disposition: RowDisposition) -> None:
        self._verdicts[attempt] = disposition

    def unsettled_attempts(self, row_ids: list[int]) -> tuple[ClaimAttempt, ...]:
        selected = set(row_ids)
        attempts = tuple(
            attempt
            for attempt, disposition in self._verdicts.items()
            if attempt.row_id in selected and disposition is RowDisposition.UNKNOWN
        )
        if len(attempts) != len(selected):
            raise ValueError("Meiva Harness graph did not reserve every row in its verdict")
        return attempts

    def accept_stop(self, request: StopRequest) -> bool:
        if not self._stop_target.matches_turn(request.target):
            return False
        if request.command_id in self._effective_stops or self.active_stop is not None:
            return False
        saved = self._requests.setdefault(request.command_id, request)
        if saved != request:
            raise ValueError("Meiva Harness stop claim changed after assignment")
        self.active_stop = request
        return True

    def settle_stop(self, request: StopRequest, *, effective: bool) -> None:
        if self._requests.get(request.command_id) != request:
            raise ValueError("Meiva Harness stop must be claimed before settlement")
        if self.active_stop == request:
            self.active_stop = None
        if effective:
            self._effective_stops.add(request.command_id)
            if self.first_stop is None:
                self.first_stop = request

    def stop_receipts(self, *, final: bool) -> tuple[StopReceipt, ...]:
        return tuple(
            StopReceipt(
                request=request,
                state="stopped" if request.command_id in self._effective_stops else "target_gone",
            )
            for request in self._requests.values()
            if final or request.command_id in self._effective_stops
        )

    def checkpoint(self, *, final: bool, publish_deferrals: bool = False) -> dict[str, object]:
        verdicts = self._checkpoint_verdicts(publish_deferrals=publish_deferrals)
        return CheckpointSeal(
            agent_id=self.agent_id,
            lease_id=self.lease_id,
            turn=self.turn,
            final=final,
            verdicts=verdicts,
            first_stop=self.first_stop,
            stop_receipts=self.stop_receipts(final=final),
        ).model_dump(mode="json")

    def _checkpoint_verdicts(self, *, publish_deferrals: bool) -> tuple[RowVerdict, ...]:
        verdicts: list[RowVerdict] = []
        for attempt, disposition in tuple(self._verdicts.items()):
            published_disposition = disposition
            if disposition is RowDisposition.DEFER:
                if publish_deferrals:
                    del self._verdicts[attempt]
                else:
                    published_disposition = RowDisposition.UNKNOWN
            verdicts.append(RowVerdict(attempt=attempt, disposition=published_disposition))
        return tuple(verdicts)
