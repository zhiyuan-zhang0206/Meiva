# meiva:link services/docs/agent_runner_side/checkpoint-writes.md

import asyncio
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from sqlite3 import Connection
from uuid import UUID

from langchain_core.messages import BaseMessage
from langgraph.checkpoint.base import CheckpointTuple
from pydantic import BaseModel, ConfigDict, Field

from agent.ownership.inbound import RuntimeOwnershipLostError
from agent.runtime.native.sqlite_checkpoint import (
    ensure_native_checkpoint_schema,
    read_native_checkpoint,
)
from agent.runtime.native.sqlite_saver import SQLiteCheckpointAccess, SQLiteNativeSaver
from base.agents.history.checkpoint_serializer import CheckpointSerializer
from base.agents.history.delta_read_compat import as_messages
from base.agents.history.timeline import build_timeline_items
from base.agents.inbox.owner_write import NotCurrentOwnerError
from base.agents.inbox.sqlite_store import read_inbound_fact
from base.agents.messages.inbound import ClaimedInbound
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.host.boundary.untyped import object_mapping
from base.native_process.runtime_incarnation import (
    NATIVE_CHECKPOINT_METADATA,
    CheckpointSeal,
    ClaimAttempt,
    RowDisposition,
    RowVerdict,
    RuntimeIncarnation,
)
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn import (
    OwnerTurnExecutor,
    require_running_claim,
)
from services.agent_runner.agent_host.invocation.owner_turn_store import has_turn_schema, read_turn
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnInput,
    OwnerTurnResult,
    OwnerTurnStatus,
)


class _CheckpointReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    checkpoint_id: str = Field(min_length=1, max_length=256)
    inbox_id: int = Field(gt=0)


@dataclass(slots=True)
class OwnerNativeTurn:
    executor: OwnerTurnExecutor
    request: OwnerTurnInput
    incarnation: RuntimeIncarnation
    attempt: ClaimAttempt
    turn: int
    serde: CheckpointSerializer | None = None
    _claimed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        receipt = self.request.inbound.receipt
        lease = self.incarnation.write_lease
        if (
            lease is None
            or lease.harness != "meiva"
            or lease.machine != self.executor.writes.node.local_node
            or self.attempt.row_id != receipt.inbox_id
            or self.turn < 1
        ):
            raise ValueError("Native checkpoint binding requires the original owner admission")
        if self.request.inbound.kind != "chat" or self.request.inbound.payload_json is not None:
            raise ValueError("Native owner checkpoint binding supports text chat")

    @property
    def _agent(self) -> UUID:
        return self.request.inbound.receipt.agent

    @property
    def _thread(self) -> str:
        return str(self.incarnation.agent_id)

    def open_saver(self) -> SQLiteNativeSaver:
        with self._transaction(write=True) as conn:
            self._require_claim(conn)
            ensure_native_checkpoint_schema(conn)
        return SQLiteNativeSaver(
            SQLiteCheckpointAccess(
                self._thread,
                self._read,
                self._write,
                self._require_claim,
                self._settle,
                self.incarnation,
            ),
            serde=self.serde,
        )

    async def claim_inbox(self) -> list[ClaimedInbound]:
        if self._claimed:
            return []
        self._claimed = True
        try:
            return [await asyncio.to_thread(self._inbound)]
        except NotCurrentOwnerError as exc:
            raise RuntimeOwnershipLostError(str(exc)) from exc

    def _inbound(self) -> ClaimedInbound:
        with self._read() as conn:
            self._require_claim(conn)
        fact = self.request.inbound
        principal = fact.receipt.principal.value
        source = (
            "user"
            if principal == f"operator:{self.executor.writes.node.membership.cluster_id}"
            else principal
        )
        if source != "user" and not source.startswith("agent:"):
            raise ValueError("Native owner chat has an unsupported principal")
        return ClaimedInbound(
            fact.receipt.inbox_id,
            self.incarnation.agent_id,
            fact.content,
            fact.kind,
            source,
            claimed_at=self.attempt.claimed_at,
        )

    def _require_claim(self, conn: Connection) -> None:
        _ = require_running_claim(conn, self.request)

    def _read(self) -> AbstractContextManager[Connection]:
        return self._transaction(write=False)

    def _write(self) -> AbstractContextManager[Connection]:
        return self._transaction(write=True)

    @contextmanager
    def _transaction(self, *, write: bool) -> Generator[Connection]:
        with self.executor.writes.local_turn_transaction(self._agent, write=write) as (conn, state):
            if state.placement.generation != self.request.generation:
                raise NotCurrentOwnerError("Native checkpoint belongs to a superseded generation")
            yield conn

    def _settle(self, conn: Connection, checkpoint_id: str, seal: CheckpointSeal) -> None:
        lease = self.incarnation.write_lease
        if (
            lease is None
            or (seal.agent_id, seal.lease_id, seal.turn)
            != (self.incarnation.agent_id, lease.id, self.turn)
            or not seal.final
            or seal.first_stop is not None
            or seal.stop_receipts
            or seal.verdicts
            != (RowVerdict(attempt=self.attempt, disposition=RowDisposition.CONSUME),)
        ):
            raise ValueError(
                "Native completion requires the original consumed chat and no stop verdict"
            )
        checkpoint = read_native_checkpoint(
            conn, thread_id=self._thread, checkpoint_id=checkpoint_id, serde=self.serde
        )
        reply = _reply(checkpoint, self.attempt.row_id, self.turn)
        ref = _CheckpointReference(
            checkpoint_id=checkpoint_id, inbox_id=self.attempt.row_id
        ).model_dump_json()
        result = OwnerTurnResult(
            harness="meiva",
            session_id=self._thread,
            provider_turn_id=str(self.turn),
            evidence_ref=ref,
            reply_ref=ref if reply else None,
        )
        self.executor.commit_native_checkpoint(conn, self.request, result)


def read_native_owner_reply(
    writes: OwnerLocalWrites,
    agent: UUID,
    result: OwnerTurnResult,
    *,
    serde: CheckpointSerializer | None = None,
) -> str:
    if result.harness != "meiva" or result.reply_ref != result.evidence_ref:
        raise ValueError("Native reply requires its committed checkpoint reference")
    ref = _CheckpointReference.model_validate_json(result.evidence_ref)
    with writes.local_turn_transaction(agent, write=False) as (conn, authority):
        record = read_turn(conn, ref.inbox_id) if has_turn_schema(conn) else None
        fact = read_inbound_fact(conn, agent, ref.inbox_id) if record is not None else None
        if (
            record is None
            or fact is None
            or not record.matches(fact.receipt)
            or record.status is not OwnerTurnStatus.COMPLETED
            or record.generation > authority.placement.generation
            or record.result != result
        ):
            raise ValueError("Native reply does not belong to this committed owner turn")
        checkpoint = read_native_checkpoint(
            conn, thread_id=result.session_id, checkpoint_id=ref.checkpoint_id, serde=serde
        )
        reply = _reply(checkpoint, ref.inbox_id, int(result.provider_turn_id))
    if reply is None:
        raise ValueError("Native checkpoint has no published reply")
    return reply


def _reply(checkpoint: CheckpointTuple | None, inbox_id: int, turn: int) -> str | None:
    if checkpoint is None:
        raise ValueError("Native reply checkpoint is missing")
    seal = CheckpointSeal.model_validate(
        object_mapping(checkpoint.metadata).get(NATIVE_CHECKPOINT_METADATA)
    )
    if (
        not seal.final
        or seal.turn != turn
        or not any(
            row.attempt.row_id == inbox_id and row.disposition is RowDisposition.CONSUME
            for row in seal.verdicts
        )
    ):
        raise ValueError("Native reply checkpoint does not settle the accepted chat")
    messages = as_messages(object_mapping(checkpoint.checkpoint["channel_values"])["messages"])
    return _chat_reply(messages, inbox_id)


def _chat_reply(messages: list[BaseMessage], inbox_id: int) -> str | None:
    items, _ = build_timeline_items(messages, inputs=TimestampPolicy.off())
    starts = [
        position
        for position, item in enumerate(items)
        if (item.kind == "inbound_chat" and item.inbound_id == inbox_id)
    ]
    if len(starts) != 1 or any(item.kind == "inbound_chat" for item in items[starts[0] + 1 :]):
        raise ValueError("Native reply checkpoint does not contain an unambiguous chat boundary")
    replies = [
        item.payload
        for item in items[starts[0] + 1 :]
        if (
            item.kind == "agent_chat"
            and item.user_facing
            and not item.activity_pending
            and item.payload.strip()
        )
    ]
    return replies[-1] if replies else None
