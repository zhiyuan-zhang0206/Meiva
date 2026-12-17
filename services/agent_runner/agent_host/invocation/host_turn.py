# meiva:link docs/future/runner-local-authority.md

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from loguru import logger

from base.agents.inbox.host_write import AgentFrozenError, InboundRequest, NotCurrentHostError
from base.agents.inbox.sqlite_store import read_inbound_facts
from base.agents.incarnation.prior_messages import read_latest_prior_reply
from base.agents.to_user.delivery.sqlite_store import append_publication_reference
from base.api_contracts.runtime_event import MAX_SEQ
from base.db.sqlite.agent_migration import migrate_agent_db
from base.host.boundary.untyped import object_of
from base.telemetry.host_telemetry import emit_turn
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_native_stop import has_native_admission
from services.agent_runner.agent_host.invocation.host_turn_claims import (
    INBOX_PAGE_SIZE as _INBOX_PAGE_SIZE,
)
from services.agent_runner.agent_host.invocation.host_turn_claims import (
    allow_interruption as _allow_interruption,
)
from services.agent_runner.agent_host.invocation.host_turn_claims import (
    claim_input as _claim_input,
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
from services.agent_runner.agent_host.invocation.host_turn_claims import (
    uncertain_turn as _uncertain,
)
from services.agent_runner.agent_host.invocation.host_turn_claims import (
    validate_claim as _validate_claim,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    HostTimelineEntry as HostTimelineEntry,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    accept_steered_turn,
    end_turn_timing,
    ensure_turn_schema,
    finish_steered_group,
    has_turn_schema,
    latest_completed,
    latest_turn,
    latest_turn_with_reply,
    publication_key,
    publication_source_key,
    read_by_publication,
    read_turn,
    reconciled_outcomes,
    record_cancel_request,
    record_directory_activity,
    release_steered_turn,
    reserve_steered_turn,
    set_running,
    settle_turn,
    start_turn_timing,
    steered_foreground,
    steered_turns,
    timeline_entries,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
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
from services.agent_runner.agent_host.invocation.settlement.execution import TurnExecution
from services.agent_runner.agent_host.invocation.settlement.recovery import (
    ConsumedInputs,
    interrupted,
    native_admission_seal,
    note_turn_stop,
    quarantine,
    release_unconsumed,
    unreadable,
)
from services.agent_runner.agent_host.invocation.settlement.replay import (
    HostWorkOutput,
    Replay,
    SettledReplayCache,
    replay_key,
)


class HostTurnNotFoundError(LookupError): ...


class HostTurnGenerationMismatchError(ValueError): ...


type CompletionProof = Callable[[UUID, HostTurnResult | None, str], HostTurnResult | None]
# meiva:note
# The settled terminal and whether its writer is confirmed isolated, so a steered input that
# never reached provider context settles interrupted instead of uncertain.
type _Terminal = tuple[HostTurnRecord, bool]


def _startup_terminal(
    agent: UUID, current: HostTurnRecord, *, isolated: bool, proven: HostTurnResult | None
) -> HostTurnRecord:
    """The terminal record a restart settles an unfinished turn into."""
    if not isolated:
        return quarantine(agent, current, "old provider writer survived the restart")
    if proven is not None:
        return replace(current, status=HostTurnStatus.COMPLETED, result=proven, failure_reason=None)
    return interrupted(current)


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
    on_timeline_head: Callable[[UUID, int], None] | None = field(default=None, kw_only=True)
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
    _executions: dict[UUID, TurnExecution[_Terminal]] = field(
        default_factory=dict[UUID, TurnExecution[_Terminal]], init=False, compare=False
    )
    _replay_cache: SettledReplayCache = field(
        default_factory=SettledReplayCache, init=False, compare=False, repr=False
    )

    async def run_next(
        self, agent: UUID, *, wake: asyncio.Event | None = None
    ) -> HostTurnRecord | None:
        if self.block_new_claims is not None and self.block_new_claims():
            return None
        claim = self._claim_next(agent)
        if claim is None:
            return None
        running, turn_input = claim
        started = self.now()
        steering = None if wake is None else self._steering(agent, running, wake)
        turn_input = replace(turn_input, steering=steering)
        await self._observe_activity(agent, running)
        self._notify_timeline(agent, running.generation)
        cooperative = self.cooperative_cancel is not None and self.cooperative_cancel(agent)
        async with asyncio.TaskGroup() as tasks:
            child = tasks.create_task(self._execute_claim(running, turn_input))
            interrupt = None if self.interrupt is None else partial(self.interrupt, agent)
            execution = TurnExecution(
                running.inbox_id, running.generation, child, cooperative, interrupt
            )
            self._executions[agent] = execution
            try:
                terminal, isolated = await child
            except asyncio.CancelledError:
                parent = asyncio.current_task()
                if parent is not None and parent.cancelling():
                    raise
                if not (execution.shutdown_cancelling or execution.cancelling):
                    raise
                terminal, isolated = await self._stopped(agent, running)
            finally:
                del self._executions[agent]
                if self.on_turn_finished is not None:
                    self.on_turn_finished()
        if isolated:
            await release_unconsumed(self.writes, running, turn_input, self.consumed_inputs)
        settled = self._settle(agent, running, terminal, steering, execution, isolated=isolated)
        emit_turn(self.writes.node.local_node, agent, turn_input, settled, started, self.now())
        await self._observe_activity(agent, settled)
        self._notify_timeline(agent, running.generation)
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

    def _notify_timeline(self, agent: UUID, generation: int) -> None:
        if self.on_timeline_head is not None:
            self.on_timeline_head(agent, generation)

    async def _execute_claim(self, running: HostTurnRecord, turn_input: HostTurnInput) -> _Terminal:
        agent = turn_input.inbound.receipt.agent
        try:
            result = await self.execute(turn_input)
            result = HostTurnResult.model_validate(result)
        except HostTurnNotSubmittedError:
            failure = HostTurnFailure.NOT_SUBMITTED
            return replace(running, status=HostTurnStatus.FAILED, failure_reason=failure), False
        except (HostAgyStopWithoutProjectionError, HostTurnInterruptedError) as error:
            logger.warning("Host-local turn {}: {}", running.inbox_operation_id, error)
            return interrupted(running), False
        except HostTurnOutcomeUnknownError as error:
            logger.warning("Turn {} outcome is unknown: {}", running.inbox_operation_id, error)
            return await self._recover_unknown(agent, running, turn_input)
        except HostTurnContractError as error:
            # The provider ended the turn and only our reading of it failed: its writer is done.
            return unreadable(agent, running, str(error)), False
        except Exception as error:
            logger.opt(exception=True).warning("Turn {} failed", running.inbox_operation_id)
            if not await self._isolate(agent):
                return quarantine(agent, running, "provider writer isolation unconfirmed"), False
            return unreadable(agent, running, f"{type(error).__name__}: {error}"), True
        return replace(running, status=HostTurnStatus.COMPLETED, result=result), False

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
            return interrupted(running), True
        return quarantine(agent, running, "provider writer isolation unconfirmed"), False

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
            return quarantine(agent, running, "provider writer isolation unconfirmed"), False
        key, prove = running.inbox_operation_id, self.prove_completion
        proven = await asyncio.to_thread(self._prove, agent, turn_input.previous, key, prove)
        if proven is None:
            return interrupted(running), True
        if turn_input.steering is not None and proven.input_keys:
            turn_input.steering.results.update(reconciled_outcomes(proven, proven.input_keys))
        return replace(running, status=HostTurnStatus.COMPLETED, result=proven), True

    def request_cancel(
        self,
        agent: UUID,
        inbox_id: int,
        *,
        generation: int | None = None,
        authorize: HostScopeCheck | None = None,
    ) -> HostTurnRecord:
        """Cancel one turn; `generation`, when a caller pins one, must still be the current one.

        Without a pin the turn must belong to the current placement: a turn claimed under a
        superseded placement is refused rather than asking the caller for a generation.
        """
        with self.writes.local_turn_transaction(agent, write=True, authorize=authorize) as (
            conn,
            state,
        ):
            if not state.writable:
                raise AgentFrozenError(f"agent {agent} is frozen for transfer; retry later")
            record = read_turn(conn, inbox_id) if has_turn_schema(conn) else None
            if record is None:
                raise HostTurnNotFoundError("host turn has no matching claim")
            _validate_claim(conn, agent, record, current_generation=state.placement.generation)
            current = state.placement.generation
            if record.generation != current or generation not in (None, current):
                raise HostTurnGenerationMismatchError("host turn belongs to a superseded placement")
            foreground = _foreground_claim(conn, record)
            already_requested = foreground.cancel_requested
            foreground = record_cancel_request(conn, foreground)
            if foreground.inbox_id == record.inbox_id:
                record = foreground
            else:
                record = record_cancel_request(conn, record)
        if record.cancel_requested and not already_requested:
            self._notify_timeline(agent, record.generation)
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
            state,
        ):
            accepted = self.writes.stage_inbound(conn, request, target=request.agent)
            inbox_id = accepted.receipt.inbox_id
            if accepted.inserted:
                current = latest_turn(conn) if has_turn_schema(conn) else None
                stopped = None
                if (
                    current is not None
                    and current.status is HostTurnStatus.RUNNING
                    and current.generation == state.placement.generation
                    and selected is not None
                    and (
                        selected == current.inbox_id
                        or steered_foreground(conn, selected) == (current.inbox_id, True)
                    )
                ):
                    _validate_claim(
                        conn, request.agent, current, current_generation=request.routed_generation
                    )
                    stopped = record_cancel_request(conn, current)
                _ = migrate_agent_db(conn)
                _ = conn.execute("""
                    CREATE TABLE IF NOT EXISTS host_interrupt_results (
                        reason_inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox(id),
                        stopped_inbox_id INTEGER REFERENCES host_turns(inbox_id)
                    ) STRICT
                    """)
                _ = conn.execute(
                    "INSERT INTO host_interrupt_results (reason_inbox_id, stopped_inbox_id) "
                    "VALUES (?, ?)",
                    (inbox_id, None if stopped is None else stopped.inbox_id),
                )
                result = stopped is not None
            else:
                prior = object_of(
                    conn.execute(
                        "SELECT stopped_inbox_id FROM host_interrupt_results WHERE reason_inbox_id = ?",
                        (inbox_id,),
                    ).fetchone
                )
                match prior:
                    case (None,):
                        result, stopped = False, None
                    case (int() as stopped_inbox_id,):
                        result, stopped = True, read_turn(conn, stopped_inbox_id)
                    case _:
                        raise ValueError("host interrupt receipt has no original outcome")
        if accepted.inserted:
            self._notify_timeline(request.agent, accepted.receipt.generation)
        self.writes.waker.wake(request.agent)
        return result, stopped

    def recover(self, agent: UUID) -> HostTurnRecord | None:
        if self.is_drained(agent):
            return None
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            current = latest_turn(conn) if has_turn_schema(conn) else None
            if current is None or current.status is not HostTurnStatus.RUNNING:
                return None
            _validate_claim(conn, agent, current, current_generation=state.placement.generation)
            recovered = finish_steered_group(
                conn,
                current,
                replace(
                    current,
                    status=HostTurnStatus.RECONCILIATION_REQUIRED,
                    failure_reason=HostTurnFailure.DAEMON_RESTART,
                ),
                self.finish,
            )
        if self.observe_activity is not None:
            self.observe_activity(agent, recovered)
        return recovered

    def recover_startup(
        self, agent: UUID, *, prove_completion: CompletionProof | None = None
    ) -> HostTurnRecord | None:
        """Path B on host daemon startup: isolate the old writer, then settle from the record."""
        isolated = self.isolate_startup_writer is None or self.isolate_startup_writer(agent)
        with self.writes.local_turn_transaction(agent, write=False) as (conn, state):
            current = latest_turn(conn) if has_turn_schema(conn) else None
            if not _is_restart_recoverable(current):
                return None
            _validate_claim(conn, agent, current, current_generation=state.placement.generation)
            native = has_native_admission(conn, current.inbox_id)
            proven = native_admission_seal(conn, current.inbox_id) if native else None
            previous_record = latest_completed(conn)
            previous = None if previous_record is None else previous_record.result
        if isolated and not native:
            prove = prove_completion or self.prove_completion
            proven = self._prove(agent, previous, current.inbox_operation_id, prove)
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            claimed = latest_turn(conn) if has_turn_schema(conn) else None
            if not _is_restart_recoverable(claimed) or claimed != current:
                return None
            _validate_claim(conn, agent, current, current_generation=state.placement.generation)
            terminal = _startup_terminal(agent, current, isolated=isolated, proven=proven)
            settled = finish_steered_group(
                conn, current, terminal, self.finish, settle_unconfirmed_interrupted=True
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
            _validate_claim(conn, agent, current, current_generation=state.placement.generation)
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
            settled = finish_steered_group(conn, current, terminal, self.finish)
        self.record_external_settlement(agent, settled)
        return settled

    def record_external_settlement(self, agent: UUID, settled: HostTurnRecord) -> None:
        if self.observe_activity is not None:
            self.observe_activity(agent, settled)
        self.writes.waker.wake(agent)
        self._notify_timeline(agent, settled.generation)

    def read(self, agent: UUID, inbox_id: int) -> HostTurnRecord | None:
        if type(inbox_id) is not int or not 0 < inbox_id <= MAX_SEQ:
            raise ValueError("invalid numeric inbox cursor")
        with self.writes.local_turn_transaction(agent, write=False) as (conn, state):
            record = read_turn(conn, inbox_id) if has_turn_schema(conn) else None
            if record is not None:
                _validate_claim(conn, agent, record, current_generation=state.placement.generation)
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
        def snapshot() -> tuple[HostTurnRecord | None, str | None]:
            with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
                conn,
                state,
            ):
                record = latest_turn_with_reply(conn) if has_turn_schema(conn) else None
                if record is not None:
                    _validate_claim(
                        conn, agent, record, current_generation=state.placement.generation
                    )
                    return record, None
                return None, read_latest_prior_reply(conn, agent, state.placement.generation)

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
        current_generation_only: bool = False,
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
            state,
        ):
            facts = read_inbound_facts(
                conn,
                agent,
                after_id=after_id,
                limit=limit,
                before_id=before_id,
                descending=descending,
                generation=state.placement.generation if current_generation_only else None,
            )
            return timeline_entries(
                conn,
                facts,
                state.placement.generation,
                may_replay_work=current_generation_only and self.resolve_work_steps is not None,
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
            state,
        ):
            _validate_claim(conn, agent, turn, current_generation=state.placement.generation)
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
            state,
        ):
            if state.placement.generation != turn.generation:
                raise HostTurnGenerationMismatchError("operator work history scope changed")
            _require_claim_receipt(conn, agent, turn)
            if read_turn(conn, turn.inbox_id) != turn:
                raise HostTurnNotFoundError("work history no longer has this turn")

    async def read_publication_reply(self, agent: UUID, runtime_source_key: bytes) -> str | None:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, state):
            record = (
                read_by_publication(conn, runtime_source_key) if has_turn_schema(conn) else None
            )
            if record is not None:
                _validate_claim(conn, agent, record, current_generation=state.placement.generation)
        return await self._reply(agent, record)

    async def _reply(self, agent: UUID, record: HostTurnRecord | None) -> str | None:
        result = None if record is None else record.result
        if result is None or result.reply_ref is None:
            return None
        if self.resolve_reply is None:
            raise LookupError("host-local reply resolver is unavailable")
        return await self.resolve_reply(agent, result)

    def _claim_next(self, agent: UUID) -> tuple[HostTurnRecord, HostTurnInput] | None:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, state):
            if not state.writable or _claim_input(conn, agent, state.placement.generation) is None:
                return None
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            if not state.writable:
                return None
            claim = _claim_input(conn, agent, state.placement.generation)
            if claim is None:
                return None
            ensure_turn_schema(conn)
            running = set_running(conn, claim.inbound, generation=claim.generation)
            now = self.now()
            start_turn_timing(conn, running.inbox_id, now)
            record_directory_activity(conn, now)
            return running, claim

    def _settle(
        self,
        agent: UUID,
        running: HostTurnRecord,
        terminal: HostTurnRecord,
        steering: HostChatSteering | None,
        execution: TurnExecution[_Terminal],
        *,
        isolated: bool,
    ) -> HostTurnRecord:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            if state.placement.generation != running.generation:
                raise NotCurrentHostError("turn claim belongs to a superseded host generation")
            _require_claim_receipt(conn, agent, running)
            committed = read_turn(conn, running.inbox_id)
            if (
                committed is not None
                and committed.generation == running.generation
                and committed.status is HostTurnStatus.COMPLETED
                and committed.result is not None
                and committed.result.harness == "meiva"
            ):
                _require_claim_receipt(conn, agent, committed)
                if terminal.result is not None and terminal.result != committed.result:
                    raise ValueError("Native outcome differs from the committed checkpoint")
                return committed
            if terminal.result is not None and terminal.result.harness == "meiva":
                terminal = quarantine(agent, running, "Native result outside its checkpoint")
            settled = finish_steered_group(
                conn,
                running,
                terminal,
                self.finish,
                None if steering is None else steering.results,
                settle_unconfirmed_interrupted=isolated,
            )
            lost = () if self.stopped_work is None else self.stopped_work(agent)
            note_turn_stop(conn, agent, settled, shutdown=execution.shutdown_cancelling, lost=lost)
            return settled

    def _steering(
        self, agent: UUID, foreground: HostTurnRecord, wake: asyncio.Event
    ) -> HostChatSteering:
        return HostChatSteering(
            wake,
            lambda: self._reserve_steering(agent, foreground),
            lambda key: self._mark_steering(agent, foreground, key, accepted=True),
            lambda key: self._mark_steering(agent, foreground, key, accepted=False),
            {},
        )

    def _reserve_steering(self, agent: UUID, foreground: HostTurnRecord) -> HostTurnInput | None:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            current = read_turn(conn, foreground.inbox_id)
            if (
                not state.writable
                or state.placement.generation != foreground.generation
                or current is None
                or current.status is not HostTurnStatus.RUNNING
                or current.cancel_requested
            ):
                return None
            _require_claim_receipt(conn, agent, current)
            prior = steered_turns(conn, current.inbox_id)
            after = prior[-1].inbox_id if prior else current.inbox_id
            facts = read_inbound_facts(conn, agent, after_id=after, limit=1)
            fact = facts[0] if facts else None
            if fact is None or fact.kind != "chat" or fact.receipt.generation != current.generation:
                return None
            record = set_running(conn, fact, generation=current.generation)
            reserve_steered_turn(conn, current, record)
            return HostTurnInput(fact, current.generation, None)

    def _mark_steering(
        self, agent: UUID, foreground: HostTurnRecord, key: str, *, accepted: bool
    ) -> None:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            if state.placement.generation != foreground.generation or not state.writable:
                raise NotCurrentHostError("Steered input belongs to another host generation")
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
            self._notify_timeline(agent, foreground.generation)

    def commit_native_checkpoint(
        self, conn: Connection, request: HostTurnInput, result: HostTurnResult
    ) -> None:
        if result.harness != "meiva":
            raise ValueError("Native checkpoint requires a Native turn result")
        claim = require_running_claim(conn, request)
        terminal = replace(claim, status=HostTurnStatus.COMPLETED, result=result)
        _ = self.finish(conn, claim, terminal)

    def finish(
        self, conn: Connection, claim: HostTurnRecord, record: HostTurnRecord
    ) -> HostTurnRecord:
        now = self.now()
        if record.failure_reason is HostTurnFailure.INTERRUPTED and not _allow_interruption(conn):
            record = _uncertain(claim)
        if record.status is not HostTurnStatus.RECONCILIATION_REQUIRED:
            end_turn_timing(conn, claim.inbox_id, now)
        record_directory_activity(conn, now)
        if record.result is not None and record.result.reply_ref is not None:
            publication = append_publication_reference(
                conn,
                publication_source_key(record),
                publication_key(record),
                mode=record.result.reply_mode or "naive",
                created_at=now,
            )
            record = replace(record, publication_id=publication.id)
        return settle_turn(conn, claim, record)


def _foreground_claim(conn: Connection, record: HostTurnRecord) -> HostTurnRecord:
    parent = steered_foreground(conn, record.inbox_id)
    if parent is None or record.status is not HostTurnStatus.RUNNING:
        return record
    root = read_turn(conn, parent[0])
    if root is None or not parent[1]:
        raise HostTurnNotFoundError("Steered input has no active foreground claim")
    return root
