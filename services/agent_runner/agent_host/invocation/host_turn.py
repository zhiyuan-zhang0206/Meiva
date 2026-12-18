# meiva:link docs/future/runner-local-authority.md

import asyncio
from asyncio import Event
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from sqlite3 import Connection
from typing import Literal, NamedTuple
from uuid import UUID

from loguru import logger

from base.agents.inbox.host_write import AgentFrozenError, InboundRequest, NotCurrentHostError
from base.agents.inbox.sqlite_store import read_inbound_facts
from base.agents.incarnation.prior_messages import read_latest_prior_reply
from base.api_contracts.runtime_event import MAX_SEQ
from base.lm.harness import HarnessQuotaExhaustedError
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    read_client_binding,
    require_managed,
)
from services.agent_runner.agent_host.invocation.host_native_stop import has_native_admission
from services.agent_runner.agent_host.invocation.host_turn_claims import (
    INBOX_PAGE_SIZE as _INBOX_PAGE_SIZE,
)
from services.agent_runner.agent_host.invocation.host_turn_claims import (
    claim_input,
    foreground_claim,
    next_steering_input,
)
from services.agent_runner.agent_host.invocation.host_turn_claims import (
    is_restart_recoverable as _is_restart_recoverable,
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
    HostTimelineEntry as HostTimelineEntry,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    accept_steered_turn,
    ensure_turn_schema,
    finish_steered_group,
    has_turn_schema,
    latest_completed,
    latest_turn,
    latest_turn_with_reply,
    read_turn,
    reconciled_outcomes,
    record_cancel_request,
    record_directory_activity,
    release_steered_turn,
    reserve_steered_turn,
    set_running,
    steered_foreground,
    steered_turns,
    timeline_entries,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HARNESS_HANDOFF_DELIVERED_KIND,
    QUOTA_RETRY_KIND,
    HostAgyStopWithoutProjectionError,
    HostChatSteering,
    HostScopeCheck,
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
from services.agent_runner.agent_host.invocation.settlement.cli_turns import latest_cli_turn
from services.agent_runner.agent_host.invocation.settlement.commit import finish_turn
from services.agent_runner.agent_host.invocation.settlement.execution import TurnExecution
from services.agent_runner.agent_host.invocation.settlement.recovery import (
    ConsumedInputs,
    interrupted,
    native_admission_seal,
    not_submitted,
    note_turn_stop,
    quarantine,
    release_unconsumed,
    stage_quota_retry,
    startup_terminal,
    unreadable,
)
from services.agent_runner.agent_host.invocation.settlement.replay import (
    HostWorkOutput,
    Replay,
    SettledReplayCache,
    replay_key,
)

type CompletionProof = Callable[[UUID, HostTurnResult | None, str], HostTurnResult | None]


# meiva:note
# The settled terminal and whether its writer is confirmed isolated, so a steered input that
# never reached provider context settles interrupted instead of uncertain.
class _Terminal(NamedTuple):
    record: HostTurnRecord
    isolated: bool = False
    retry_quota: bool = False
    submitted: bool = False


@dataclass(frozen=True, slots=True)
class HostTurnExecutor:
    writes: HostLocalWrites
    execute: Callable[[HostTurnInput], Awaitable[HostTurnResult]]
    now: Callable[[], datetime]
    resolve_reply: Callable[[UUID, HostTurnResult], Awaitable[str]] | None = None
    resolve_work_steps: Callable[[UUID, HostTurnResult, str], HostWorkOutput | None] | None = field(
        default=None, kw_only=True
    )
    resolve_input_timestamp: Callable[[UUID, HostTurnResult, str], str | None] | None = field(
        default=None, kw_only=True
    )
    cooperative_cancel: Callable[[UUID], bool] | None = field(default=None, kw_only=True)
    interrupt: Callable[[UUID], bool] | None = field(default=None, kw_only=True)
    on_timeline_head: Callable[[UUID], None] | None = field(default=None, kw_only=True)
    observe_activity: Callable[[UUID, HostTurnRecord], None] | None = field(
        default=None, kw_only=True
    )
    block_new_claims: Callable[[], bool] | None = field(default=None, kw_only=True)
    on_turn_finished: Callable[[], None] | None = field(default=None, kw_only=True)
    # meiva:note
    # Writer isolation (five-station decision, Station 2): reap the old provider process group and
    # revoke its handles before a recovery settles the turn. None means no external writer.
    isolate_writer: Callable[[UUID], Awaitable[bool]] | None = field(default=None, kw_only=True)
    isolate_startup_writer: Callable[[UUID], bool] | None = field(default=None, kw_only=True)
    prove_completion: CompletionProof | None = field(default=None, kw_only=True)
    # The background work a stop ended under the turn, for the one note its settlement writes.
    stopped_work: Callable[[UUID], tuple[str, ...]] | None = field(default=None, kw_only=True)
    consumed_inputs: ConsumedInputs | None = field(default=None, kw_only=True)
    active_handoff: Callable[[UUID], tuple[int | None, bool]] = field(
        default=lambda _: (None, False), kw_only=True
    )
    quota_retry: Callable[[UUID], bool] | None = field(default=None, kw_only=True)
    admit_steering: Callable[[UUID], bool] | None = field(default=None, kw_only=True)
    _executions: dict[UUID, TurnExecution[_Terminal]] = field(
        default_factory=dict[UUID, TurnExecution[_Terminal]], init=False, compare=False
    )
    _replay_cache: SettledReplayCache = field(
        default_factory=SettledReplayCache, init=False, compare=False, repr=False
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
        cooperative = self.cooperative_cancel is not None and self.cooperative_cancel(agent)
        async with asyncio.TaskGroup() as tasks:
            child = tasks.create_task(self._execute_claim(running, turn_input))
            interrupt = None if self.interrupt is None else partial(self.interrupt, agent)
            execution = TurnExecution(running.inbox_id, child, cooperative, interrupt)
            self._executions[agent] = execution
            try:
                outcome = await child
            except asyncio.CancelledError:
                parent = asyncio.current_task()
                if parent is not None and parent.cancelling():
                    raise
                if not (execution.shutdown_cancelling or execution.cancelling):
                    raise
                outcome = await self._stopped(agent, running)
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
        if outcome.isolated and not outcome.retry_quota:
            await release_unconsumed(self.writes, running, turn_input, self.consumed_inputs)
        settled = self._settle(agent, running, outcome, turn_input.steering, execution)
        await self._observe_activity(agent, settled)
        self.notify_timeline(agent)
        return settled

    @property
    def running_count(self) -> int:
        return len(self._executions)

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
        agent = turn_input.inbound.receipt.agent
        try:
            result = await self.execute(turn_input)
            result = HostTurnResult.model_validate(result)
        except HarnessQuotaExhaustedError as error:
            recovery = await self._recover_unknown(agent, running, turn_input)
            if recovery.record.status is not HostTurnStatus.FAILED:
                return recovery
            terminal = replace(recovery.record, failure_detail=f"Quota exhausted: {error}")
            retry = error.replayable and self.quota_retry is not None and self.quota_retry(agent)
            return _Terminal(terminal, isolated=recovery.isolated, retry_quota=retry)
        except HostTurnNotSubmittedError as error:
            return _Terminal(not_submitted(running, error))
        except (HostAgyStopWithoutProjectionError, HostTurnInterruptedError) as error:
            logger.warning("Host-local turn {}: {}", running.inbox_operation_id, error)
            return _Terminal(interrupted(running), submitted=True)
        except HostTurnOutcomeUnknownError as error:
            logger.warning("Turn {} outcome is unknown: {}", running.inbox_operation_id, error)
            return await self._recover_unknown(agent, running, turn_input)
        except HostTurnContractError as error:
            # The provider ended the turn and only our reading of it failed: its writer is done.
            return _Terminal(unreadable(agent, running, str(error)), submitted=True)
        except Exception as error:
            logger.opt(exception=True).warning("Turn {} failed", running.inbox_operation_id)
            if not await self._isolate(agent):
                return _Terminal(
                    quarantine(agent, running, "provider writer isolation unconfirmed")
                )
            return _Terminal(
                unreadable(agent, running, f"{type(error).__name__}: {error}"), isolated=True
            )
        return _Terminal(replace(running, status=HostTurnStatus.COMPLETED, result=result))

    async def _isolate(self, agent: UUID) -> bool:
        if self.isolate_writer is None:
            return True
        try:
            return await self.isolate_writer(agent)
        except (OSError, RuntimeError, ValueError):
            logger.opt(exception=True).warning("Agent {} writer isolation failed", agent)
            return False

    async def _stopped(self, agent: UUID, running: HostTurnRecord) -> _Terminal:
        if await self._isolate(agent):
            return _Terminal(interrupted(running), isolated=True)
        return _Terminal(quarantine(agent, running, "provider writer isolation unconfirmed"))

    def _prove(
        self, agent: UUID, previous: HostTurnResult | None, key: str, prove: CompletionProof | None
    ) -> HostTurnResult | None:
        try:
            return None if prove is None else prove(agent, previous, key)
        except (OSError, RuntimeError, ValueError) as error:
            logger.info("Turn {} has no provable result: {}", key, type(error).__name__)
            return None

    async def _recover_unknown(
        self, agent: UUID, running: HostTurnRecord, turn_input: HostTurnInput
    ) -> _Terminal:
        if not await self._isolate(agent):
            return _Terminal(quarantine(agent, running, "provider writer isolation unconfirmed"))
        key, prove = running.inbox_operation_id, self.prove_completion
        proven = await asyncio.to_thread(self._prove, agent, turn_input.previous, key, prove)
        if proven is None:
            return _Terminal(interrupted(running), isolated=True)
        if turn_input.steering is not None and proven.input_keys:
            turn_input.steering.results.update(reconciled_outcomes(proven, proven.input_keys))
        return _Terminal(
            replace(running, status=HostTurnStatus.COMPLETED, result=proven), isolated=True
        )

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
                raise AgentFrozenError(f"agent {agent} is frozen for transfer; retry later")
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

    def recover(self, agent: UUID) -> HostTurnRecord | None:
        if self.is_drained(agent):
            return None
        with self.writes.local_turn_transaction(agent, write=True) as (conn, _):
            current = latest_turn(conn) if has_turn_schema(conn) else None
            if current is None or current.status is not HostTurnStatus.RUNNING:
                return None
            _require_claim_receipt(conn, agent, current)
            recovered = finish_steered_group(
                conn,
                current,
                replace(
                    current,
                    status=HostTurnStatus.RECONCILIATION_REQUIRED,
                    failure_reason=HostTurnFailure.DAEMON_RESTART,
                ),
                partial(self.finish, agent=agent),
            )
        if self.observe_activity is not None:
            self.observe_activity(agent, recovered)
        return recovered

    def recover_startup(
        self, agent: UUID, *, prove_completion: CompletionProof | None = None
    ) -> HostTurnRecord | None:
        """Path B on host daemon startup: isolate the old writer, then settle from the record."""
        isolated = self.isolate_startup_writer is None or self.isolate_startup_writer(agent)
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            current = latest_turn(conn) if has_turn_schema(conn) else None
            if not _is_restart_recoverable(current):
                return None
            _require_claim_receipt(conn, agent, current)
            native = has_native_admission(conn, current.inbox_id)
            proven = native_admission_seal(conn, current.inbox_id) if native else None
            previous_record = latest_completed(conn)
            previous = None if previous_record is None else previous_record.result
        if isolated and not native:
            prove = prove_completion or self.prove_completion
            proven = self._prove(agent, previous, current.inbox_operation_id, prove)
        with self.writes.local_turn_transaction(agent, write=True) as (conn, _):
            claimed = latest_turn(conn) if has_turn_schema(conn) else None
            if not _is_restart_recoverable(claimed) or claimed != current:
                return None
            _require_claim_receipt(conn, agent, current)
            terminal = startup_terminal(agent, current, isolated=isolated, proven=proven)
            settled = finish_steered_group(
                conn,
                current,
                terminal,
                partial(self.finish, agent=agent),
                settle_unconfirmed_interrupted=True,
            )
        if self.observe_activity is not None:
            self.observe_activity(agent, settled)
        return settled

    def is_drained(self, agent: UUID) -> bool:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            current = latest_turn(conn) if has_turn_schema(conn) else None
            return current is None or current.status is not HostTurnStatus.RUNNING

    def reconcile(
        self,
        agent: UUID,
        inbox_id: int,
        *,
        proven_outcome: HostTurnResult | Literal[HostTurnFailure.NOT_SUBMITTED],
    ) -> HostTurnRecord:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            if not state.writable:
                raise AgentFrozenError(f"agent {agent} is frozen for transfer; retry later")
            current = latest_turn(conn) if has_turn_schema(conn) else None
            if (
                current is None
                or current.inbox_id != inbox_id
                or current.status is not HostTurnStatus.RECONCILIATION_REQUIRED
            ):
                raise LookupError("no unresolved host turn matches the inbox cursor")
            _require_claim_receipt(conn, agent, current)
            if has_native_admission(conn, inbox_id):
                raise ValueError("An admitted Native turn requires checkpoint reconciliation")
            if proven_outcome is HostTurnFailure.NOT_SUBMITTED:
                terminal = replace(
                    current, status=HostTurnStatus.FAILED, failure_reason=proven_outcome
                )
            else:
                result = HostTurnResult.model_validate(proven_outcome)
                if result.harness == "meiva":
                    raise ValueError("Native completion must commit with its checkpoint")
                terminal = replace(
                    current, status=HostTurnStatus.COMPLETED, result=result, failure_reason=None
                )
            settled = finish_steered_group(
                conn, current, terminal, partial(self.finish, agent=agent)
            )
        self.record_external_settlement(agent, settled)
        return settled

    def record_external_settlement(self, agent: UUID, settled: HostTurnRecord) -> None:
        if self.observe_activity is not None:
            self.observe_activity(agent, settled)
        self.writes.waker.wake(agent)
        self.notify_timeline(agent)

    def read(self, agent: UUID, inbox_id: int) -> HostTurnRecord | None:
        if type(inbox_id) is not int or not 0 < inbox_id <= MAX_SEQ:
            raise ValueError("invalid numeric inbox cursor")
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            record = read_turn(conn, inbox_id) if has_turn_schema(conn) else None
            if record is not None:
                _require_claim_receipt(conn, agent, record)
            return record

    async def read_reply(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        turn = self.read(agent, inbox_id)
        if turn is None:
            return None
        key = replay_key(agent, turn)
        cached = self._replay_cache.get(key).reply
        reply = cached if cached is not None else await self._reply(agent, turn)
        if authorize is not None:
            await asyncio.to_thread(self._recheck_timeline_input, agent, turn, authorize)
        if cached is None and reply is not None:
            self._replay_cache.put(key, Replay(reply=reply))
        return reply

    async def read_latest_reply(self, agent: UUID, *, authorize: HostScopeCheck) -> str | None:
        def snapshot() -> tuple[HostTurnRecord | HostTurnResult | None, str | None]:
            with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
                conn,
                _,
            ):
                record = latest_turn_with_reply(conn) if has_turn_schema(conn) else None
                cli = latest_cli_turn(conn)
                if cli is not None and cli.publication_id > (
                    (record and record.publication_id) or 0
                ):
                    return cli.result, None
                if record is not None:
                    _require_claim_receipt(conn, agent, record)
                    return record, None
                return None, read_latest_prior_reply(conn, agent)

        record, prior = await asyncio.to_thread(snapshot)
        if record is None:
            return prior
        reply = await self._reply(agent, record)
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize):
            return reply or None

    def read_page(
        self,
        agent: UUID,
        *,
        after_id: int = 0,
        limit: int,
        before_id: int | None = None,
        descending: bool = False,
        authorize: HostScopeCheck | None = None,
        replay_work: bool = False,
    ) -> tuple[HostTimelineEntry, ...]:
        if (
            type(after_id) is not int
            or not 0 <= after_id <= MAX_SEQ
            or type(limit) is not int
            or not 0 < limit <= _INBOX_PAGE_SIZE
        ):
            raise ValueError("invalid host turn page")
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            facts = read_inbound_facts(
                conn,
                agent,
                after_id=after_id,
                limit=limit,
                before_id=before_id,
                descending=descending,
                exclude_kind=HARNESS_HANDOFF_DELIVERED_KIND,
            )
            return timeline_entries(
                conn,
                facts,
                may_replay_work=replay_work and self.resolve_work_steps is not None,
            )

    async def replay_input_timestamp(
        self, agent: UUID, turn: HostTurnRecord, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        resolve, result = self.resolve_input_timestamp, turn.result
        if resolve is None or result is None:
            return None
        key = replay_key(agent, turn)
        cached = self._replay_cache.get(key).timestamp
        try:
            timestamp = (
                await asyncio.to_thread(resolve, agent, result, turn.inbox_operation_id)
                if cached is None
                else cached[0]
            )
            if (cached is not None or timestamp is not None) and authorize is not None:
                await asyncio.to_thread(self._recheck_timeline_input, agent, turn, authorize)
            if cached is None:
                self._replay_cache.put(key, Replay(timestamp=(timestamp,)))
            return timestamp
        except (LookupError, OSError, RuntimeError, ValueError) as error:
            logger.debug("Host input timestamp evidence is unavailable: {}", type(error).__name__)
            return None

    def _recheck_timeline_input(
        self, agent: UUID, turn: HostTurnRecord, authorize: HostScopeCheck
    ) -> None:
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            _require_claim_receipt(conn, agent, turn)
            if read_turn(conn, turn.inbox_id) != turn:
                raise HostTurnNotFoundError("operator input history no longer has this turn")

    async def replay_timeline_work(
        self, agent: UUID, turn: HostTurnRecord, *, authorize: HostScopeCheck
    ) -> HostWorkOutput | None:
        resolve, result = self.resolve_work_steps, turn.result
        if resolve is None or result is None:
            return None
        key = replay_key(agent, turn)
        cached = self._replay_cache.get(key).work
        try:
            output = (
                cached
                if cached is not None
                else await asyncio.to_thread(resolve, agent, result, turn.inbox_operation_id)
            )
        except (LookupError, OSError, RuntimeError, ValueError) as error:
            logger.debug("Host work evidence is unavailable: {}", type(error).__name__)
            return None
        if output is not None:
            await asyncio.to_thread(self._recheck_timeline_work, agent, turn, authorize)
            if cached is None:
                self._replay_cache.put(key, Replay(work=output))
        return output

    def _recheck_timeline_work(
        self, agent: UUID, turn: HostTurnRecord, authorize: HostScopeCheck
    ) -> None:
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            _require_claim_receipt(conn, agent, turn)
            if read_turn(conn, turn.inbox_id) != turn:
                raise HostTurnNotFoundError("work history no longer has this turn")

    async def _reply(
        self, agent: UUID, record: HostTurnRecord | HostTurnResult | None
    ) -> str | None:
        result = record.result if isinstance(record, HostTurnRecord) else record
        if result is None or result.reply_ref is None:
            return None
        if self.resolve_reply is None:
            raise LookupError("host-local reply resolver is unavailable")
        return await self.resolve_reply(agent, result)

    def _claim_next(self, agent: UUID) -> tuple[HostTurnRecord, HostTurnInput] | None:
        handoff_id, wake = self.active_handoff(agent)
        admit = partial(claim_input, handoff_id=handoff_id, handoff_wake=wake)
        with self.writes.local_turn_transaction(agent, write=False) as (conn, state):
            if (
                not state.writable
                or read_client_binding(conn) is not None
                or admit(conn, agent) is None
            ):
                return None
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            if not state.writable or read_client_binding(conn) is not None:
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
            _require_claim_receipt(conn, agent, running)
            committed = read_turn(conn, running.inbox_id)
            if (
                committed is not None
                and committed.status is HostTurnStatus.COMPLETED
                and committed.result is not None
                and committed.result.harness == "meiva"
            ):
                _require_claim_receipt(conn, agent, committed)
                without_handoff = {"handoff_inbox_id": None}
                if terminal.result is not None and terminal.result.model_copy(
                    update=without_handoff
                ) != committed.result.model_copy(update=without_handoff):
                    raise ValueError("Native outcome differs from the committed checkpoint")
                return committed
            if terminal.result is not None and terminal.result.harness == "meiva":
                terminal = quarantine(agent, running, "Native result outside its checkpoint")
            settled = finish_steered_group(
                conn,
                running,
                terminal,
                partial(self.finish, agent=agent, submitted=outcome.submitted),
                None if steering is None else steering.results,
                settle_unconfirmed_interrupted=outcome.isolated,
            )
            if outcome.retry_quota:
                stage_quota_retry(conn, agent, settled)
            lost = () if self.stopped_work is None else self.stopped_work(agent)
            note_turn_stop(conn, agent, settled, shutdown=execution.shutdown_cancelling, lost=lost)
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

    def commit_native_checkpoint(
        self, conn: Connection, request: HostTurnInput, result: HostTurnResult
    ) -> None:
        if result.harness != "meiva":
            raise ValueError("Native checkpoint requires a Native turn result")
        claim = require_running_claim(conn, request)
        terminal = replace(claim, status=HostTurnStatus.COMPLETED, result=result)
        _ = self.finish(conn, claim, terminal, agent=request.inbound.receipt.agent)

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
