# meiva:link docs/future/runner-local-authority.md

import asyncio
from asyncio import Event
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from sqlite3 import Connection
from typing import NamedTuple
from uuid import UUID

from loguru import logger

from base.agents.inbox.host_write import InboundRequest, NotCurrentHostError
from base.agents.inbox.sqlite_store import read_inbound_fact
from base.lm.harness import HarnessQuotaExhaustedError
from services.agent_runner.agent_host.invocation.host_local import (
    QUOTA_RETRY_KIND,
    HostLocalWrites,
    HostScopeCheck,
    client_owned_home,
    require_managed,
)
from services.agent_runner.agent_host.invocation.host_turn_claims import (
    claim_input,
    foreground_claim,
    next_steering_input,
)
from services.agent_runner.agent_host.invocation.host_turn_claims import (
    require_claim_receipt as _require_claim_receipt,
)
from services.agent_runner.agent_host.invocation.host_turn_claims import (
    require_running_claim as require_running_claim,
)
from services.agent_runner.agent_host.invocation.host_turn_facts import (
    read_interrupt_result,
    record_interrupt_result,
    start_turn_timing,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    accept_steered_turn,
    ensure_turn_schema,
    finish_steered_group,
    has_turn_schema,
    latest_turn,
    read_turn,
    record_cancel_request,
    record_directory_activity,
    release_steered_turn,
    reserve_steered_turn,
    set_running,
    steered_foreground,
    steered_turns,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostAgyStopWithoutProjectionError,
    HostChatSteering,
    HostTurnContractError,
    HostTurnFailure,
    HostTurnInput,
    HostTurnInterruptedError,
    HostTurnNotSubmittedError,
    HostTurnOutcomeUnknownError,
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnNotFoundError as HostTurnNotFoundError,
)
from services.agent_runner.agent_host.invocation.settlement.commit import finish_turn
from services.agent_runner.agent_host.invocation.settlement.execution import TurnExecution
from services.agent_runner.agent_host.invocation.settlement.stop_note import stage_stop_note


class _Terminal(NamedTuple):
    record: HostTurnRecord
    submitted: bool = False


def _not_submitted(running: HostTurnRecord, error: Exception) -> HostTurnRecord:
    logger.warning("Turn {} was not submitted: {}", running.inbox_operation_id, error)
    return replace(
        running,
        status=HostTurnStatus.FAILED,
        failure_reason=HostTurnFailure.NOT_SUBMITTED,
        failure_detail=str(error) or None,
    )


def _interrupted(running: HostTurnRecord, detail: str | None = None) -> HostTurnRecord:
    return replace(
        running,
        status=HostTurnStatus.FAILED,
        failure_reason=HostTurnFailure.INTERRUPTED,
        failure_detail=detail,
    )


@dataclass(frozen=True, slots=True)
class HostTurnExecutor:
    writes: HostLocalWrites
    execute: Callable[[HostTurnInput], Awaitable[HostTurnResult]]
    now: Callable[[], datetime]
    interrupt: Callable[[UUID], bool] | None = field(default=None, kw_only=True)
    on_timeline_head: Callable[[UUID], None] | None = field(default=None, kw_only=True)
    observe_activity: Callable[[UUID, HostTurnRecord], None] | None = field(
        default=None, kw_only=True
    )
    block_new_claims: Callable[[], bool] | None = field(default=None, kw_only=True)
    on_turn_finished: Callable[[], None] | None = field(default=None, kw_only=True)
    active_handoff: Callable[[UUID], tuple[int | None, bool]] = field(
        default=lambda _: (None, False), kw_only=True
    )
    admit_steering: Callable[[UUID], bool] | None = field(default=None, kw_only=True)
    _executions: dict[UUID, TurnExecution[_Terminal]] = field(
        default_factory=dict[UUID, TurnExecution[_Terminal]], init=False, compare=False
    )

    async def run_next(self, agent: UUID, *, wake: Event | None = None) -> HostTurnRecord | None:
        if self.block_new_claims is not None and self.block_new_claims():
            return None
        claim = self._claim_next(agent)
        if claim is None:
            return None
        running, turn_input = claim
        steering = self._claim_steering(agent, running, turn_input, wake)
        turn_input = replace(turn_input, steering=steering)
        await self._observe_activity(agent, running)
        self.notify_timeline(agent)
        async with asyncio.TaskGroup() as tasks:
            child = tasks.create_task(self._execute_claim(running, turn_input))
            interrupt = None if self.interrupt is None else partial(self.interrupt, agent)
            execution = TurnExecution(running.inbox_id, child, interrupt)
            self._executions[agent] = execution
            try:
                outcome = await child
            except asyncio.CancelledError:
                parent = asyncio.current_task()
                if parent is not None and parent.cancelling():
                    raise
                if not (execution.shutdown_cancelling or execution.cancelling):
                    raise
                outcome = _Terminal(_interrupted(running))
            finally:
                del self._executions[agent]
                if self.on_turn_finished is not None:
                    self.on_turn_finished()
        return await self._finish_claim(running, turn_input, outcome, execution)

    def _claim_steering(
        self,
        agent: UUID,
        running: HostTurnRecord,
        turn_input: HostTurnInput,
        wake: Event | None,
    ) -> HostChatSteering | None:
        if turn_input.handoff is not None or turn_input.inbound.kind == QUOTA_RETRY_KIND:
            return None
        return None if wake is None else self._steering(agent, running, wake)

    async def _finish_claim(
        self,
        running: HostTurnRecord,
        turn_input: HostTurnInput,
        outcome: _Terminal,
        execution: TurnExecution[_Terminal],
    ) -> HostTurnRecord:
        agent = turn_input.inbound.receipt.agent
        settled = self._settle(agent, running, outcome, turn_input.steering, execution)
        await self._observe_activity(agent, settled)
        self.notify_timeline(agent)
        return settled

    @property
    def running_count(self) -> int:
        return len(self._executions)

    def running_inbox(self, agent: UUID) -> int | None:
        execution = self._executions.get(agent)
        return None if execution is None else execution.inbox_id

    def cancel_for_shutdown(self) -> None:
        for execution in tuple(self._executions.values()):
            execution.shutdown_cancelling = True
            _ = execution.task.cancel()

    async def _observe_activity(self, agent: UUID, record: HostTurnRecord) -> None:
        if self.observe_activity is not None:
            await asyncio.to_thread(self.observe_activity, agent, record)

    def notify_timeline(self, agent: UUID) -> None:
        if self.on_timeline_head is not None:
            self.on_timeline_head(agent)

    async def _execute_claim(self, running: HostTurnRecord, turn_input: HostTurnInput) -> _Terminal:
        try:
            result = await self.execute(turn_input)
            result = HostTurnResult.model_validate(result)
        except HarnessQuotaExhaustedError as error:
            return _Terminal(
                replace(_interrupted(running), failure_detail=f"Quota exhausted: {error}")
            )
        except HostTurnNotSubmittedError as error:
            return _Terminal(_not_submitted(running, error))
        except (HostAgyStopWithoutProjectionError, HostTurnInterruptedError) as error:
            logger.warning("Host-local turn {}: {}", running.inbox_operation_id, error)
            return _Terminal(_interrupted(running), submitted=True)
        except HostTurnOutcomeUnknownError as error:
            logger.warning("Turn {} outcome is unknown: {}", running.inbox_operation_id, error)
            return _Terminal(_interrupted(running, str(error) or None))
        except HostTurnContractError as error:
            return _Terminal(_interrupted(running, str(error) or None), submitted=True)
        except Exception as error:
            logger.opt(exception=True).warning("Turn {} failed", running.inbox_operation_id)
            return _Terminal(_interrupted(running, f"{type(error).__name__}: {error}"))
        return _Terminal(replace(running, status=HostTurnStatus.COMPLETED, result=result))

    def request_cancel(
        self,
        agent: UUID,
        inbox_id: int,
        *,
        authorize: HostScopeCheck | None = None,
    ) -> HostTurnRecord:
        with self.writes.local_turn_transaction(agent, write=True, authorize=authorize) as (
            conn,
            state,
        ):
            if not state.writable:
                raise NotCurrentHostError(f"agent {agent} is not active on this host; re-route")
            require_managed(conn)
            record = read_turn(conn, inbox_id) if has_turn_schema(conn) else None
            if record is None:
                raise HostTurnNotFoundError("host turn has no matching claim")
            _require_claim_receipt(conn, agent, record)
            foreground = foreground_claim(conn, record)
            already_requested = foreground.cancel_requested
            foreground = record_cancel_request(conn, foreground)
            if foreground.inbox_id == record.inbox_id:
                record = foreground
            else:
                record = record_cancel_request(conn, record)
        if record.cancel_requested and not already_requested:
            self.notify_timeline(agent)
        self.signal_cancel(agent, foreground)
        return record

    def signal_cancel(self, agent: UUID, record: HostTurnRecord) -> None:
        if (execution := self._executions.get(agent)) is not None:
            execution.signal_cancel(record)

    def interrupt_with_reason(
        self, request: InboundRequest, *, selected: int | None, authorize: HostScopeCheck
    ) -> tuple[bool, HostTurnRecord | None]:
        with self.writes.local_turn_transaction(request.agent, write=True, authorize=authorize) as (
            conn,
            _,
        ):
            require_managed(conn)
            accepted = self.writes.stage_inbound(conn, request, target=request.agent)
            inbox_id = accepted.receipt.inbox_id
            if accepted.inserted:
                current = latest_turn(conn) if has_turn_schema(conn) else None
                stopped = None
                if (
                    current is not None
                    and current.status is HostTurnStatus.RUNNING
                    and selected is not None
                    and (
                        selected == current.inbox_id
                        or steered_foreground(conn, selected) == (current.inbox_id, True)
                    )
                ):
                    _require_claim_receipt(conn, request.agent, current)
                    stopped = record_cancel_request(conn, current)
                record_interrupt_result(
                    conn, inbox_id, None if stopped is None else stopped.inbox_id
                )
                result = stopped is not None
            else:
                stopped_inbox_id = read_interrupt_result(conn, inbox_id)
                result = stopped_inbox_id is not None
                stopped = None if stopped_inbox_id is None else read_turn(conn, stopped_inbox_id)
        if accepted.inserted:
            self.notify_timeline(request.agent)
        self.writes.waker.wake(request.agent)
        return result, stopped

    def _claim_next(self, agent: UUID) -> tuple[HostTurnRecord, HostTurnInput] | None:
        handoff_id, wake = self.active_handoff(agent)
        admit = partial(claim_input, handoff_id=handoff_id, handoff_wake=wake)
        with self.writes.local_turn_transaction(agent, write=False) as (conn, state):
            if not state.writable or admit(conn, agent) is None:
                return None
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            if not state.writable or client_owned_home(conn):
                return None
            claim = admit(conn, agent)
            if claim is None:
                return None
            ensure_turn_schema(conn)
            running = set_running(conn, claim.inbound)
            now = self.now()
            start_turn_timing(conn, running.inbox_id, now)
            record_directory_activity(conn, now)
            return running, claim

    def _settle(
        self,
        agent: UUID,
        running: HostTurnRecord,
        outcome: _Terminal,
        steering: HostChatSteering | None,
        execution: TurnExecution[_Terminal],
    ) -> HostTurnRecord:
        terminal = outcome.record
        with self.writes.local_turn_transaction(agent, write=True) as (conn, _):
            require_managed(conn)
            _require_claim_receipt(conn, agent, running)
            settled = finish_steered_group(
                conn,
                running,
                terminal,
                partial(self.finish, agent=agent, submitted=outcome.submitted),
                None if steering is None else steering.results,
            )
            fact = read_inbound_fact(conn, agent, settled.inbox_id)
            if fact is not None:
                if execution.shutdown_cancelling and settled.failure_reason is (
                    HostTurnFailure.INTERRUPTED
                ):
                    stage_stop_note(conn, agent, interrupted=fact, lost=())
                else:
                    stage_stop_note(
                        conn,
                        agent,
                        interrupted=None,
                        lost=(),
                        key=f"host-turn-stopped:{settled.inbox_operation_id}",
                    )
            return settled

    def _steering(self, agent: UUID, foreground: HostTurnRecord, wake: Event) -> HostChatSteering:
        return HostChatSteering(
            wake,
            lambda: self._reserve_steering(agent, foreground),
            lambda key: self._mark_steering(agent, foreground, key, accepted=True),
            lambda key: self._mark_steering(agent, foreground, key, accepted=False),
            {},
        )

    def _reserve_steering(self, agent: UUID, foreground: HostTurnRecord) -> HostTurnInput | None:
        if self.admit_steering is not None and not self.admit_steering(agent):
            return None
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            require_managed(conn)
            current = read_turn(conn, foreground.inbox_id)
            if (
                not state.writable
                or current is None
                or current.status is not HostTurnStatus.RUNNING
                or current.cancel_requested
            ):
                return None
            _require_claim_receipt(conn, agent, current)
            prior = steered_turns(conn, current.inbox_id)
            after = prior[-1].inbox_id if prior else current.inbox_id
            fact = next_steering_input(conn, agent, after_id=after)
            if fact is None:
                return None
            record = set_running(conn, fact)
            reserve_steered_turn(conn, current, record)
            return HostTurnInput(fact, None)

    def _mark_steering(
        self, agent: UUID, foreground: HostTurnRecord, key: str, *, accepted: bool
    ) -> None:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            if not state.writable:
                raise NotCurrentHostError("Steered input belongs to a frozen agent")
            require_managed(conn)
            root = read_turn(conn, foreground.inbox_id)
            if root is None or root.status is not HostTurnStatus.RUNNING:
                raise NotCurrentHostError("Steered input no longer has a running foreground")
            turn = next(
                turn
                for turn in steered_turns(conn, foreground.inbox_id)
                if turn.inbox_operation_id == key
            )
            _require_claim_receipt(conn, agent, turn)
            if accepted:
                accept_steered_turn(conn, turn)
                start_turn_timing(conn, turn.inbox_id, self.now())
            else:
                release_steered_turn(conn, turn)
        if accepted:
            self.notify_timeline(agent)

    def finish(
        self,
        conn: Connection,
        claim: HostTurnRecord,
        record: HostTurnRecord,
        *,
        agent: UUID,
        submitted: bool = False,
    ) -> HostTurnRecord:
        # An interrupted claim alone says nothing about provider submission.
        handoff_id = (
            self.active_handoff(agent)[0] if submitted or record.result is not None else None
        )
        return finish_turn(
            conn,
            claim,
            record,
            writes=self.writes,
            agent=agent,
            now=self.now(),
            handoff_id=handoff_id,
        )
