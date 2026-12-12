# meiva:link docs/future/runner-local-authority.md

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from loguru import logger

from base.agents.inbox.owner_write import AgentFrozenError, NotCurrentOwnerError
from base.agents.inbox.sqlite_store import OwnerInboundFact, read_inbound_fact, read_inbound_facts
from base.agents.to_user.delivery.sqlite_store import append_publication_reference
from base.api_contracts.runtime_event import MAX_SEQ
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn_store import (
    ensure_turn_schema,
    has_turn_schema,
    latest_completed,
    latest_turn,
    publication_key,
    read_by_publication,
    read_turn,
    set_running,
    settle_turn,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import (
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


@dataclass(frozen=True, slots=True)
class OwnerTurnExecutor:
    writes: OwnerLocalWrites
    execute: Callable[[OwnerTurnInput], Awaitable[OwnerTurnResult]]
    now: Callable[[], datetime]
    resolve_reply: Callable[[UUID, OwnerTurnResult], Awaitable[str]] | None = None

    async def run_next(self, agent: UUID) -> OwnerTurnRecord | None:
        claim = self._claim_next(agent)
        if claim is None:
            return None
        running, turn_input = claim
        try:
            result = await self.execute(turn_input)
            result = OwnerTurnResult.model_validate(result)
        except OwnerTurnNotSubmittedError:
            terminal = replace(
                running,
                status=OwnerTurnStatus.FAILED,
                failure_reason=OwnerTurnFailure.NOT_SUBMITTED,
            )
        except Exception:
            logger.opt(exception=True).warning(
                "Owner-local turn {} requires reconciliation", running.inbox_operation_id
            )
            terminal = replace(
                running,
                status=OwnerTurnStatus.RECONCILIATION_REQUIRED,
                failure_reason=OwnerTurnFailure.EXECUTION_UNCERTAIN,
            )
        else:
            terminal = replace(running, status=OwnerTurnStatus.COMPLETED, result=result)
        return self._settle(agent, running, terminal)

    def recover(self, agent: UUID) -> OwnerTurnRecord | None:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            current = latest_turn(conn) if has_turn_schema(conn) else None
            if current is None or current.status is not OwnerTurnStatus.RUNNING:
                return None
            _validate_claim(conn, agent, current, current_generation=state.placement.generation)
            return settle_turn(
                conn,
                current,
                replace(
                    current,
                    status=OwnerTurnStatus.RECONCILIATION_REQUIRED,
                    failure_reason=OwnerTurnFailure.DAEMON_RESTART,
                ),
            )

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
            if proven_outcome is OwnerTurnFailure.NOT_SUBMITTED:
                terminal = replace(
                    current, status=OwnerTurnStatus.FAILED, failure_reason=proven_outcome
                )
            else:
                terminal = replace(
                    current,
                    status=OwnerTurnStatus.COMPLETED,
                    result=OwnerTurnResult.model_validate(proven_outcome),
                    failure_reason=None,
                )
            return settle_turn(conn, current, self._publish(conn, terminal))

    def read(self, agent: UUID, inbox_id: int) -> OwnerTurnRecord | None:
        if type(inbox_id) is not int or not 0 < inbox_id <= MAX_SEQ:
            raise ValueError("invalid numeric inbox cursor")
        with self.writes.local_turn_transaction(agent, write=False) as (conn, state):
            record = read_turn(conn, inbox_id) if has_turn_schema(conn) else None
            if record is not None:
                _validate_claim(conn, agent, record, current_generation=state.placement.generation)
            return record

    async def read_reply(self, agent: UUID, inbox_id: int) -> str | None:
        return await self._reply(agent, self.read(agent, inbox_id))

    def read_page(
        self, agent: UUID, *, after_id: int = 0, limit: int
    ) -> tuple[tuple[OwnerTurnRecord | None, OwnerInboundFact], ...]:
        if (
            type(after_id) is not int
            or not 0 <= after_id <= MAX_SEQ
            or type(limit) is not int
            or not 0 < limit <= _INBOX_PAGE_SIZE
        ):
            raise ValueError("invalid owner turn page")
        with self.writes.local_turn_transaction(agent, write=False) as (conn, state):
            facts = read_inbound_facts(conn, agent, after_id=after_id, limit=limit)
            exists = has_turn_schema(conn)
            return tuple(
                (
                    _turn_for_fact(
                        conn, fact, exists=exists, generation=state.placement.generation
                    ),
                    fact,
                )
                for fact in facts
            )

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
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            if not state.writable:
                return None
            ensure_turn_schema(conn)
            generation = state.placement.generation
            current = latest_turn(conn)
            if current is not None:
                _validate_claim(conn, agent, current, current_generation=generation)
                if current.status in _BLOCKS_ADMISSION:
                    return None
            fact = _next_inbound(conn, agent, after_id=0 if current is None else current.inbox_id)
            if fact is None:
                return None
            if fact.receipt.generation > generation:
                raise ValueError("inbox receipt belongs to a future owner generation")
            previous = current if current is not None and current.result else latest_completed(conn)
            if previous is not None and previous is not current:
                _validate_claim(conn, agent, previous, current_generation=generation)
            running = set_running(conn, fact, generation=generation)
            return running, OwnerTurnInput(
                fact, generation, None if previous is None else previous.result
            )

    def _settle(
        self, agent: UUID, running: OwnerTurnRecord, terminal: OwnerTurnRecord
    ) -> OwnerTurnRecord:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            if state.placement.generation != running.generation:
                raise NotCurrentOwnerError("turn claim belongs to a superseded owner generation")
            _require_claim_receipt(conn, agent, running)
            return settle_turn(conn, running, self._publish(conn, terminal))

    def _publish(self, conn: Connection, record: OwnerTurnRecord) -> OwnerTurnRecord:
        if record.result is None or record.result.reply_ref is None:
            return record
        publication = append_publication_reference(
            conn,
            f"meiva.owner-turn.reply.v1:{record.inbox_operation_id}",
            publication_key(record),
            mode="naive",
            created_at=self.now(),
        )
        return replace(record, publication_id=publication.id)


def _require_claim_receipt(
    conn: Connection, agent: UUID, claim: OwnerTurnRecord
) -> OwnerInboundFact:
    fact = read_inbound_fact(conn, agent, claim.inbox_id)
    if fact is None or not _same_receipt(claim, fact):
        raise ValueError("owner turn no longer matches its accepted inbox receipt")
    return fact


def _validate_claim(
    conn: Connection, agent: UUID, claim: OwnerTurnRecord, *, current_generation: int
) -> OwnerInboundFact:
    if claim.generation > current_generation:
        raise ValueError("owner turn was claimed by an uncommitted generation")
    return _require_claim_receipt(conn, agent, claim)


def _same_receipt(record: OwnerTurnRecord, fact: OwnerInboundFact) -> bool:
    return (record.inbox_operation_id, record.receipt_digest) == (
        fact.receipt.inbox_operation_id,
        fact.receipt.digest,
    )


def _turn_for_fact(
    conn: Connection, fact: OwnerInboundFact, *, exists: bool, generation: int
) -> OwnerTurnRecord | None:
    record = read_turn(conn, fact.receipt.inbox_id) if exists else None
    if fact.receipt.generation > generation or (
        record is not None and record.generation > generation
    ):
        raise ValueError("inbox or turn receipt belongs to an uncommitted generation")
    if record is not None and not _same_receipt(record, fact):
        raise ValueError("owner turn no longer matches its accepted inbox receipt")
    return record


def _next_inbound(conn: Connection, agent: UUID, *, after_id: int) -> OwnerInboundFact | None:
    while rows := read_inbound_facts(conn, agent, after_id=after_id, limit=_INBOX_PAGE_SIZE):
        for row in rows:
            if row.kind in _TURN_INBOUND_KINDS:
                return row
        after_id = rows[-1].receipt.inbox_id
    return None
