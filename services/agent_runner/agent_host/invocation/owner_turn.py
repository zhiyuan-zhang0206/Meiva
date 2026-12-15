# meiva:link docs/future/runner-local-authority.md

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from threading import Lock
from typing import Literal
from uuid import UUID

from loguru import logger

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import AgentFrozenError, InboundRequest, NotCurrentHostError
from base.agents.inbox.sqlite_store import (
    HostInboundFact,
    read_inbound_fact,
    read_inbound_facts,
)
from base.agents.incarnation.prior_messages import read_latest_prior_reply
from base.agents.to_user.delivery.sqlite_store import append_publication_reference
from base.api_contracts.runtime_event import MAX_SEQ
from base.db.sqlite.agent_migration import migrate_agent_db
from base.host.boundary.untyped import object_of
from base.telemetry.host_telemetry import emit_turn
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_native_stop import has_native_admission
from services.agent_runner.agent_host.invocation.owner_turn_store import (
    OwnerTimelineEntry as OwnerTimelineEntry,
)
from services.agent_runner.agent_host.invocation.owner_turn_store import (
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
    upgrade_turn_schema_for_interruption,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerAgyStopWithoutProjectionError,
    OwnerChatSteering,
    OwnerScopeCheck,
    OwnerTurnFailure,
    OwnerTurnInput,
    OwnerTurnNotSubmittedError,
    OwnerTurnRecord,
    OwnerTurnResult,
    OwnerTurnStatus,
)

_TURN_INBOUND_KINDS = frozenset({"chat", "message"})
_INBOX_PAGE_SIZE = 128
_BLOCKS_ADMISSION = frozenset({OwnerTurnStatus.RUNNING, OwnerTurnStatus.RECONCILIATION_REQUIRED})


class OwnerTurnNotFoundError(LookupError): ...


class OwnerTurnGenerationMismatchError(ValueError): ...


type OwnerWorkOutput = tuple[str | None, tuple[TimelineItem, ...]]


type _ReplayKey = tuple[UUID, int, int, str, OwnerTurnResult]


@dataclass(frozen=True, slots=True)
class _Replay:
    work: OwnerWorkOutput | None = None
    reply: str | None = None
    timestamp: tuple[str | None] | None = None


class _SettledReplayCache:
    def __init__(self) -> None:
        self._entries: OrderedDict[_ReplayKey, _Replay] = OrderedDict()
        self._lock = Lock()

    def get(self, key: _ReplayKey | None) -> _Replay:
        with self._lock:
            if key is not None and key in self._entries:
                self._entries.move_to_end(key)
                return self._entries[key]
            return _Replay()

    def put(self, key: _ReplayKey | None, value: _Replay) -> None:
        if key is None:
            return
        with self._lock:
            prior = self._entries.get(key, _Replay())
            self._entries[key] = _Replay(
                value.work if value.work is not None else prior.work,
                value.reply if value.reply is not None else prior.reply,
                value.timestamp if value.timestamp is not None else prior.timestamp,
            )
            self._entries.move_to_end(key)
            if len(self._entries) > 512:
                _ = self._entries.popitem(last=False)


def _replay_key(agent: UUID, turn: OwnerTurnRecord) -> _ReplayKey | None:
    if turn.status is OwnerTurnStatus.COMPLETED and turn.result is not None:
        return agent, turn.generation, turn.inbox_id, turn.inbox_operation_id, turn.result
    return None


@dataclass(slots=True)
class _TurnExecution:
    inbox_id: int
    generation: int
    task: asyncio.Task[OwnerTurnRecord]
    cooperative_cancel: bool
    cancelling: bool = False

    def signal_cancel(self, record: OwnerTurnRecord) -> None:
        if (
            not self.cooperative_cancel
            and not self.cancelling
            and record.status is OwnerTurnStatus.RUNNING
            and (record.inbox_id, record.generation) == (self.inbox_id, self.generation)
        ):
            self.cancelling = self.task.cancel()


@dataclass(frozen=True, slots=True)
class OwnerTurnExecutor:
    writes: OwnerLocalWrites
    execute: Callable[[OwnerTurnInput], Awaitable[OwnerTurnResult]]
    now: Callable[[], datetime]
    resolve_reply: Callable[[UUID, OwnerTurnResult], Awaitable[str]] | None = None
    resolve_work_steps: Callable[[UUID, OwnerTurnResult, str], OwnerWorkOutput | None] | None = (
        field(default=None, kw_only=True)
    )
    resolve_input_timestamp: Callable[[UUID, OwnerTurnResult, str], str | None] | None = field(
        default=None, kw_only=True
    )
    cooperative_cancel: Callable[[UUID], bool] | None = field(default=None, kw_only=True)
    on_timeline_head: Callable[[UUID, int], None] | None = field(default=None, kw_only=True)
    observe_activity: Callable[[UUID, OwnerTurnRecord], None] | None = field(
        default=None, kw_only=True
    )
    _executions: dict[UUID, _TurnExecution] = field(
        default_factory=dict[UUID, _TurnExecution], init=False, compare=False
    )
    _replay_cache: _SettledReplayCache = field(
        default_factory=_SettledReplayCache, init=False, compare=False, repr=False
    )

    async def run_next(
        self, agent: UUID, *, wake: asyncio.Event | None = None
    ) -> OwnerTurnRecord | None:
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
            execution = _TurnExecution(running.inbox_id, running.generation, child, cooperative)
            self._executions[agent] = execution
            try:
                terminal = await child
            except asyncio.CancelledError:
                parent = asyncio.current_task()
                if not execution.cancelling or (parent is not None and parent.cancelling()):
                    raise
                terminal = _uncertain(running)
            finally:
                del self._executions[agent]
        settled = self._settle(agent, running, terminal, steering)
        emit_turn(self.writes.node.local_node, agent, turn_input, settled, started, self.now())
        await self._observe_activity(agent, settled)
        self._notify_timeline(agent, running.generation)
        return settled

    @property
    def running_count(self) -> int:
        return len(self._executions)

    async def _observe_activity(self, agent: UUID, record: OwnerTurnRecord) -> None:
        if self.observe_activity is not None:
            await asyncio.to_thread(self.observe_activity, agent, record)

    def _notify_timeline(self, agent: UUID, generation: int) -> None:
        if self.on_timeline_head is not None:
            self.on_timeline_head(agent, generation)

    async def _execute_claim(
        self, running: OwnerTurnRecord, turn_input: OwnerTurnInput
    ) -> OwnerTurnRecord:
        try:
            result = await self.execute(turn_input)
            result = OwnerTurnResult.model_validate(result)
        except OwnerTurnNotSubmittedError:
            terminal = replace(
                running,
                status=OwnerTurnStatus.FAILED,
                failure_reason=OwnerTurnFailure.NOT_SUBMITTED,
            )
        except OwnerAgyStopWithoutProjectionError as error:
            logger.warning("Owner-local turn {}: {}", running.inbox_operation_id, error)
            terminal = replace(
                running,
                status=OwnerTurnStatus.FAILED,
                failure_reason=OwnerTurnFailure.INTERRUPTED,
            )
        except Exception:
            logger.opt(exception=True).warning(
                "Owner-local turn {} requires reconciliation", running.inbox_operation_id
            )
            terminal = _uncertain(running)
        else:
            terminal = replace(running, status=OwnerTurnStatus.COMPLETED, result=result)
        return terminal

    def request_cancel(
        self,
        agent: UUID,
        inbox_id: int,
        *,
        generation: int,
        authorize: OwnerScopeCheck | None = None,
    ) -> OwnerTurnRecord:
        with self.writes.local_turn_transaction(agent, write=True, authorize=authorize) as (
            conn,
            state,
        ):
            if not state.writable:
                raise AgentFrozenError(f"agent {agent} is frozen for transfer; retry later")
            record = read_turn(conn, inbox_id) if has_turn_schema(conn) else None
            if record is None:
                raise OwnerTurnNotFoundError("owner turn has no matching claim")
            _validate_claim(conn, agent, record, current_generation=state.placement.generation)
            if generation != record.generation or generation != state.placement.generation:
                raise OwnerTurnGenerationMismatchError("owner turn belongs to another generation")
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

    def signal_cancel(self, agent: UUID, record: OwnerTurnRecord) -> None:
        execution = self._executions.get(agent)
        if execution is not None:
            execution.signal_cancel(record)

    def interrupt_with_reason(
        self, request: InboundRequest, *, selected: int | None, authorize: OwnerScopeCheck
    ) -> tuple[bool, OwnerTurnRecord | None]:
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
                    and current.status is OwnerTurnStatus.RUNNING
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
                        raise ValueError("owner interrupt receipt has no original outcome")
        if accepted.inserted:
            self._notify_timeline(request.agent, accepted.receipt.generation)
        self.writes.waker.wake(request.agent)
        return result, stopped

    def recover(self, agent: UUID) -> OwnerTurnRecord | None:
        if self.is_drained(agent):
            return None
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            current = latest_turn(conn) if has_turn_schema(conn) else None
            if current is None or current.status is not OwnerTurnStatus.RUNNING:
                return None
            _validate_claim(conn, agent, current, current_generation=state.placement.generation)
            recovered = finish_steered_group(
                conn,
                current,
                replace(
                    current,
                    status=OwnerTurnStatus.RECONCILIATION_REQUIRED,
                    failure_reason=OwnerTurnFailure.DAEMON_RESTART,
                ),
                self._finish,
            )
        if self.observe_activity is not None:
            self.observe_activity(agent, recovered)
        return recovered

    def is_drained(self, agent: UUID) -> bool:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            current = latest_turn(conn) if has_turn_schema(conn) else None
            return current is None or current.status is not OwnerTurnStatus.RUNNING

    def reconcile(
        self,
        agent: UUID,
        inbox_id: int,
        *,
        proven_outcome: OwnerTurnResult | Literal[OwnerTurnFailure.NOT_SUBMITTED],
    ) -> OwnerTurnRecord:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            if not state.writable:
                raise AgentFrozenError(f"agent {agent} is frozen for transfer; retry later")
            current = latest_turn(conn) if has_turn_schema(conn) else None
            if (
                current is None
                or current.inbox_id != inbox_id
                or current.status is not OwnerTurnStatus.RECONCILIATION_REQUIRED
            ):
                raise LookupError("no unresolved owner turn matches the inbox cursor")
            _validate_claim(conn, agent, current, current_generation=state.placement.generation)
            if has_native_admission(conn, inbox_id):
                raise ValueError("An admitted Native turn requires checkpoint reconciliation")
            if proven_outcome is OwnerTurnFailure.NOT_SUBMITTED:
                terminal = replace(
                    current, status=OwnerTurnStatus.FAILED, failure_reason=proven_outcome
                )
            else:
                result = OwnerTurnResult.model_validate(proven_outcome)
                if result.harness == "meiva":
                    raise ValueError("Native completion must commit with its checkpoint")
                terminal = replace(
                    current,
                    status=OwnerTurnStatus.COMPLETED,
                    result=result,
                    failure_reason=None,
                )
            settled = finish_steered_group(conn, current, terminal, self._finish)
        if self.observe_activity is not None:
            self.observe_activity(agent, settled)
        self.writes.waker.wake(agent)
        self._notify_timeline(agent, settled.generation)
        return settled

    def read(self, agent: UUID, inbox_id: int) -> OwnerTurnRecord | None:
        if type(inbox_id) is not int or not 0 < inbox_id <= MAX_SEQ:
            raise ValueError("invalid numeric inbox cursor")
        with self.writes.local_turn_transaction(agent, write=False) as (conn, state):
            record = read_turn(conn, inbox_id) if has_turn_schema(conn) else None
            if record is not None:
                _validate_claim(conn, agent, record, current_generation=state.placement.generation)
            return record

    async def read_reply(
        self, agent: UUID, inbox_id: int, *, authorize: OwnerScopeCheck | None = None
    ) -> str | None:
        turn = self.read(agent, inbox_id)
        if turn is None:
            return None
        key = _replay_key(agent, turn)
        cached = self._replay_cache.get(key).reply
        reply = cached if cached is not None else await self._reply(agent, turn)
        if authorize is not None:
            await asyncio.to_thread(self._recheck_timeline_input, agent, turn, authorize)
        if cached is None and reply is not None:
            self._replay_cache.put(key, _Replay(reply=reply))
        return reply

    async def read_latest_reply(self, agent: UUID, *, authorize: OwnerScopeCheck) -> str | None:
        def snapshot() -> tuple[OwnerTurnRecord | None, str | None]:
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
        authorize: OwnerScopeCheck | None = None,
        current_generation_only: bool = False,
    ) -> tuple[OwnerTimelineEntry, ...]:
        if (
            type(after_id) is not int
            or not 0 <= after_id <= MAX_SEQ
            or type(limit) is not int
            or not 0 < limit <= _INBOX_PAGE_SIZE
        ):
            raise ValueError("invalid owner turn page")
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
        self, agent: UUID, turn: OwnerTurnRecord, *, authorize: OwnerScopeCheck | None = None
    ) -> str | None:
        resolve, result = self.resolve_input_timestamp, turn.result
        if resolve is None or result is None:
            return None
        key = _replay_key(agent, turn)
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
                self._replay_cache.put(key, _Replay(timestamp=(timestamp,)))
            return timestamp
        except (LookupError, OSError, RuntimeError, ValueError) as error:
            logger.debug("Owner input timestamp evidence is unavailable: {}", type(error).__name__)
            return None

    def _recheck_timeline_input(
        self, agent: UUID, turn: OwnerTurnRecord, authorize: OwnerScopeCheck
    ) -> None:
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            state,
        ):
            _validate_claim(conn, agent, turn, current_generation=state.placement.generation)
            if read_turn(conn, turn.inbox_id) != turn:
                raise OwnerTurnNotFoundError("operator input history no longer has this turn")

    async def replay_timeline_work(
        self, agent: UUID, turn: OwnerTurnRecord, *, authorize: OwnerScopeCheck
    ) -> OwnerWorkOutput | None:
        resolve, result = self.resolve_work_steps, turn.result
        if resolve is None or result is None:
            return None
        key = _replay_key(agent, turn)
        cached = self._replay_cache.get(key).work
        try:
            output = (
                cached
                if cached is not None
                else await asyncio.to_thread(resolve, agent, result, turn.inbox_operation_id)
            )
        except (LookupError, OSError, RuntimeError, ValueError) as error:
            logger.debug("Owner work evidence is unavailable: {}", type(error).__name__)
            return None
        if output is not None:
            await asyncio.to_thread(self._recheck_timeline_work, agent, turn, authorize)
            if cached is None:
                self._replay_cache.put(key, _Replay(work=output))
        return output

    def _recheck_timeline_work(
        self, agent: UUID, turn: OwnerTurnRecord, authorize: OwnerScopeCheck
    ) -> None:
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            state,
        ):
            if state.placement.generation != turn.generation:
                raise OwnerTurnGenerationMismatchError("operator work history scope changed")
            _require_claim_receipt(conn, agent, turn)
            if read_turn(conn, turn.inbox_id) != turn:
                raise OwnerTurnNotFoundError("work history no longer has this turn")

    async def read_publication_reply(self, agent: UUID, runtime_source_key: bytes) -> str | None:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, state):
            record = (
                read_by_publication(conn, runtime_source_key) if has_turn_schema(conn) else None
            )
            if record is not None:
                _validate_claim(conn, agent, record, current_generation=state.placement.generation)
        return await self._reply(agent, record)

    async def _reply(self, agent: UUID, record: OwnerTurnRecord | None) -> str | None:
        result = None if record is None else record.result
        if result is None or result.reply_ref is None:
            return None
        if self.resolve_reply is None:
            raise LookupError("owner-local reply resolver is unavailable")
        return await self.resolve_reply(agent, result)

    def _claim_next(self, agent: UUID) -> tuple[OwnerTurnRecord, OwnerTurnInput] | None:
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
        running: OwnerTurnRecord,
        terminal: OwnerTurnRecord,
        steering: OwnerChatSteering | None,
    ) -> OwnerTurnRecord:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            if state.placement.generation != running.generation:
                raise NotCurrentHostError("turn claim belongs to a superseded owner generation")
            _require_claim_receipt(conn, agent, running)
            committed = read_turn(conn, running.inbox_id)
            if (
                committed is not None
                and committed.generation == running.generation
                and committed.status is OwnerTurnStatus.COMPLETED
                and committed.result is not None
                and committed.result.harness == "meiva"
            ):
                _require_claim_receipt(conn, agent, committed)
                if terminal.result is not None and terminal.result != committed.result:
                    raise ValueError("Native outcome differs from the committed checkpoint")
                return committed
            if terminal.result is not None and terminal.result.harness == "meiva":
                terminal = _uncertain(running)
            return finish_steered_group(
                conn,
                running,
                terminal,
                self._finish,
                None if steering is None else steering.results,
            )

    def _steering(
        self, agent: UUID, foreground: OwnerTurnRecord, wake: asyncio.Event
    ) -> OwnerChatSteering:
        return OwnerChatSteering(
            wake,
            lambda: self._reserve_steering(agent, foreground),
            lambda key: self._mark_steering(agent, foreground, key, accepted=True),
            lambda key: self._mark_steering(agent, foreground, key, accepted=False),
            {},
        )

    def _reserve_steering(self, agent: UUID, foreground: OwnerTurnRecord) -> OwnerTurnInput | None:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            current = read_turn(conn, foreground.inbox_id)
            if (
                not state.writable
                or state.placement.generation != foreground.generation
                or current is None
                or current.status is not OwnerTurnStatus.RUNNING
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
            return OwnerTurnInput(fact, current.generation, None)

    def _mark_steering(
        self, agent: UUID, foreground: OwnerTurnRecord, key: str, *, accepted: bool
    ) -> None:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            if state.placement.generation != foreground.generation or not state.writable:
                raise NotCurrentHostError("Steered input belongs to another owner generation")
            root = read_turn(conn, foreground.inbox_id)
            if root is None or root.status is not OwnerTurnStatus.RUNNING:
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
        self, conn: Connection, request: OwnerTurnInput, result: OwnerTurnResult
    ) -> None:
        if result.harness != "meiva":
            raise ValueError("Native checkpoint requires a Native turn result")
        claim = require_running_claim(conn, request)
        terminal = replace(claim, status=OwnerTurnStatus.COMPLETED, result=result)
        _ = self._finish(conn, claim, terminal)

    def _finish(
        self, conn: Connection, claim: OwnerTurnRecord, record: OwnerTurnRecord
    ) -> OwnerTurnRecord:
        now = self.now()
        if record.failure_reason is OwnerTurnFailure.INTERRUPTED and not _allow_interruption(conn):
            record = _uncertain(claim)
        if record.status is not OwnerTurnStatus.RECONCILIATION_REQUIRED:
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


def _foreground_claim(conn: Connection, record: OwnerTurnRecord) -> OwnerTurnRecord:
    parent = steered_foreground(conn, record.inbox_id)
    if parent is None or record.status is not OwnerTurnStatus.RUNNING:
        return record
    root = read_turn(conn, parent[0])
    if root is None or not parent[1]:
        raise OwnerTurnNotFoundError("Steered input has no active foreground claim")
    return root


def require_running_claim(conn: Connection, request: OwnerTurnInput) -> OwnerTurnRecord:
    receipt = request.inbound.receipt
    claim = read_turn(conn, receipt.inbox_id)
    if (
        claim is None
        or claim.status is not OwnerTurnStatus.RUNNING
        or claim.generation != request.generation
        or not claim.matches(request.inbound.receipt)
        or read_inbound_fact(conn, receipt.agent, receipt.inbox_id) != request.inbound
    ):
        raise NotCurrentHostError("No matching owner turn claim")
    return claim


def _allow_interruption(conn: Connection) -> bool:
    _ = conn.execute("SAVEPOINT owner_turn_interruption")
    try:
        upgrade_turn_schema_for_interruption(conn)
    except (SQLiteError, ValueError):
        _ = conn.execute("ROLLBACK TO owner_turn_interruption")
        logger.opt(exception=True).warning(
            "Could not upgrade the owner turn journal for interruption"
        )
        return False
    finally:
        _ = conn.execute("RELEASE owner_turn_interruption")
    return True


def _uncertain(running: OwnerTurnRecord) -> OwnerTurnRecord:
    return replace(
        running,
        status=OwnerTurnStatus.RECONCILIATION_REQUIRED,
        failure_reason=OwnerTurnFailure.EXECUTION_UNCERTAIN,
    )


def _require_claim_receipt(conn: Connection, agent: UUID, claim: OwnerTurnRecord) -> None:
    fact = read_inbound_fact(conn, agent, claim.inbox_id)
    if fact is None or not claim.matches(fact.receipt):
        raise ValueError("owner turn no longer matches its accepted inbox receipt")


def _validate_claim(
    conn: Connection, agent: UUID, claim: OwnerTurnRecord, *, current_generation: int
) -> None:
    if claim.generation > current_generation:
        raise ValueError("owner turn was claimed by an uncommitted generation")
    _require_claim_receipt(conn, agent, claim)


def _next_inbound(conn: Connection, agent: UUID, *, after_id: int) -> HostInboundFact | None:
    while rows := read_inbound_facts(conn, agent, after_id=after_id, limit=_INBOX_PAGE_SIZE):
        for row in rows:
            if row.kind in _TURN_INBOUND_KINDS:
                return row
        after_id = rows[-1].receipt.inbox_id
    return None


def _claim_input(conn: Connection, agent: UUID, generation: int) -> OwnerTurnInput | None:
    existing = has_turn_schema(conn)
    current = latest_turn(conn) if existing else None
    if current is not None:
        _validate_claim(conn, agent, current, current_generation=generation)
        if current.status in _BLOCKS_ADMISSION:
            return None
    fact = _next_inbound(conn, agent, after_id=0 if current is None else current.inbox_id)
    if fact is None:
        return None
    if fact.receipt.generation > generation:
        raise ValueError("inbox receipt belongs to a future owner generation")
    previous = current if current is not None and current.result else None
    if previous is None and existing:
        previous = latest_completed(conn)
    if previous is not None and previous is not current:
        _validate_claim(conn, agent, previous, current_generation=generation)
    return OwnerTurnInput(fact, generation, None if previous is None else previous.result)
