# meiva:link services/docs/agent_runner_side/checkpoint-writes.md

import asyncio
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256
from itertools import chain
from sqlite3 import Connection
from typing import Literal, Self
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
from agent.runtime.native_contract import NativeStopAuthority
from base.agents.history.checkpoint_serde import STATIC_CHECKPOINT_MSGPACK_TYPES
from base.agents.history.checkpoint_serializer import CheckpointSerializer
from base.agents.history.delta_read_compat import as_messages
from base.agents.history.timeline import build_timeline_items
from base.agents.inbox.host_write import AgentFrozenError, NotCurrentHostError
from base.agents.inbox.sqlite_store import read_inbound_fact
from base.agents.messages.inbound import ClaimedInbound
from base.agents.messages.quote import host_chat_quote, quoted_context
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.upload_delivery.host_attachments import inbound_attachments, with_attachment_note
from base.host.boundary.untyped import object_mapping
from base.native_process.runtime_incarnation import (
    NATIVE_CHECKPOINT_METADATA,
    CheckpointSeal,
    ClaimAttempt,
    RowDisposition,
    RowVerdict,
    RuntimeIncarnation,
    StopReceipt,
    StopRequest,
)
from base.native_process.stop_timing import CANCEL_UNWIND_TIMEOUT_S
from base.native_process.turn_identity import NativeTurn
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_native_stop import NativeStopJournal
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_claims import require_running_claim
from services.agent_runner.agent_host.invocation.host_turn_store import has_turn_schema, read_turn
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
)


class _CheckpointReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    checkpoint_id: str = Field(min_length=1, max_length=256)
    inbox_id: int = Field(gt=0)


@dataclass(slots=True)
class HostNativeTurn:
    executor: HostTurnExecutor
    request: HostTurnInput
    incarnation: RuntimeIncarnation
    attempt: ClaimAttempt
    turn: int
    serde: CheckpointSerializer | None = None
    _claimed: bool = field(default=False, init=False)
    _opened: bool = field(default=False, init=False)

    @classmethod
    def admit(
        cls,
        executor: HostTurnExecutor,
        request: HostTurnInput,
        *,
        incarnation: RuntimeIncarnation,
        serde: CheckpointSerializer | None = None,
    ) -> Self:
        # meiva:link services/docs/agent_runner_side/checkpoint-writes.md
        attempt = ClaimAttempt(row_id=request.inbound.receipt.inbox_id, claimed_at=executor.now())
        binding = cls(executor, request, incarnation, attempt, turn=1, serde=serde)
        with executor.writes.local_turn_transaction(binding._agent, write=True) as (conn, state):
            if state.placement.generation != request.generation:
                raise NotCurrentHostError("Native admission belongs to a superseded generation")
            if not state.writable:
                raise AgentFrozenError("Native admission is frozen for transfer")
            _ = require_running_claim(conn, request)
            binding._journal.admit(conn)
        return binding

    def __post_init__(self) -> None:
        self._require_admission()
        payload = self.request.inbound.payload_json
        if self.request.inbound.kind != "chat" or (
            payload is not None and not inbound_attachments(payload)
        ):
            raise ValueError("Native owner checkpoint binding requires a Chat input")
        previous = self.request.previous
        if (
            previous is not None
            and previous.harness == "meiva"
            and previous.session_id != self._thread
        ):
            raise ValueError("Native owner admission differs from the previous checkpoint thread")

    def _require_admission(self) -> None:
        receipt = self.request.inbound.receipt
        lease = self.incarnation.write_lease
        if (
            lease is None
            or lease.harness != "meiva"
            or lease.machine != self.executor.writes.node.local_node
            or self.incarnation.agent_id < 1
            or not all((lease.id.int, self.incarnation.generation.int, self.incarnation.owner.int))
            or self.attempt.row_id != receipt.inbox_id
            or self.turn < 1
            or self.attempt.claimed_at.utcoffset() is None
        ):
            raise ValueError("Native checkpoint binding requires the original owner admission")

    @property
    def _agent(self) -> UUID:
        return self.request.inbound.receipt.agent

    @property
    def _thread(self) -> str:
        return str(self.incarnation.agent_id)

    @property
    def _journal(self) -> NativeStopJournal:
        return NativeStopJournal(self.incarnation, self.attempt, self.turn)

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
        except NotCurrentHostError as exc:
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
            quoted_context(
                with_attachment_note(fact.content, fact.payload_json),
                host_chat_quote(fact.payload_json),
            ),
            fact.kind,
            source,
            claimed_at=self.attempt.claimed_at,
        )

    def _require_claim(self, conn: Connection) -> None:
        self._journal.require(conn)
        _ = require_running_claim(conn, self.request)

    def stop_authority(self) -> NativeStopAuthority:
        return NativeStopAuthority(self._open_turn, self._claim_stall, self._seal_unwound)

    async def _open_turn(self, turn: int) -> NativeTurn:
        lease = self.incarnation.write_lease
        if lease is None or self._opened or turn != self.turn:
            raise ValueError("Native stop authority requires its original turn")
        self._opened = True
        await asyncio.to_thread(self._verify_running)
        return NativeTurn(
            self.incarnation.agent_id,
            lease.id,
            turn,
            self._poll_stop,
            started_at=self.attempt.claimed_at,
            generation=self.incarnation.generation,
        )

    def _verify_running(self) -> None:
        with self._read() as conn:
            self._require_claim(conn)

    async def _poll_stop(self, kind: Literal["restart"] | None) -> StopRequest | None:
        return await asyncio.to_thread(self._poll_interrupt) if kind is None else None

    def _recorded_turn(self, conn: Connection) -> HostTurnRecord:
        self._journal.require(conn)
        record = read_turn(conn, self.attempt.row_id)
        if (
            record is None
            or record.generation != self.request.generation
            or not record.matches(self.request.inbound.receipt)
        ):
            raise NotCurrentHostError("Native stop does not match the original owner claim")
        return record

    def _poll_interrupt(self) -> StopRequest | None:
        with self._read() as conn:
            record = self._recorded_turn(conn)
            if record.status is not HostTurnStatus.RUNNING or not record.cancel_requested:
                return None
            saved = self._journal.read(conn, "interrupt")
            if saved is not None:
                return saved
        with self._write() as conn:
            record = self._recorded_turn(conn)
            if record.status is not HostTurnStatus.RUNNING or not record.cancel_requested:
                return None
            return self._claim_interrupt(conn)

    def _claim_interrupt(self, conn: Connection) -> StopRequest:
        deadline = self.executor.now() + timedelta(seconds=CANCEL_UNWIND_TIMEOUT_S)
        return self._journal.claim(conn, "interrupt", deadline=deadline)

    async def _claim_stall(self, turn: int, timeout: float) -> StopRequest:
        return await asyncio.to_thread(self._stall, turn, timeout)

    def _stall(self, turn: int, timeout: float) -> StopRequest:
        if turn != self.turn or timeout <= 0:
            raise ValueError("Native stall must target the original turn with a positive timeout")
        with self._write() as conn:
            record = self._recorded_turn(conn)
            deadline = self.executor.now() + timedelta(seconds=timeout)
            request = self._journal.claim(conn, "stall", deadline=deadline)
            if record.status is not HostTurnStatus.RUNNING:
                self._journal.record(
                    conn, StopReceipt(request=request, state="target_gone"), checkpoint_id=None
                )
            return request

    async def _seal_unwound(self, receipt: StopReceipt, first: StopRequest | None) -> None:
        await asyncio.to_thread(self._record_unwound, receipt, first)

    def _record_unwound(self, receipt: StopReceipt, first: StopRequest | None) -> None:
        with self._write() as conn:
            record = self._recorded_turn(conn)
            if record.status is not HostTurnStatus.RUNNING:
                return
            self._journal.record(conn, receipt, checkpoint_id=None)
            if first is not None and self._journal.outcome(conn, first) != "stopped":
                raise ValueError("Native unwind lacks evidence for its first stop")

    def _read(self) -> AbstractContextManager[Connection]:
        return self._transaction(write=False)

    def _write(self) -> AbstractContextManager[Connection]:
        return self._transaction(write=True)

    @contextmanager
    def _transaction(self, *, write: bool) -> Generator[Connection]:
        with self.executor.writes.local_turn_transaction(self._agent, write=write) as (conn, state):
            if state.placement.generation != self.request.generation:
                raise NotCurrentHostError("Native checkpoint belongs to a superseded generation")
            yield conn

    def _settle(self, conn: Connection, checkpoint_id: str, seal: CheckpointSeal) -> None:
        lease = self.incarnation.write_lease
        if (
            lease is None
            or (seal.agent_id, seal.lease_id, seal.turn)
            != (self.incarnation.agent_id, lease.id, self.turn)
            or seal.verdicts
            != (RowVerdict(attempt=self.attempt, disposition=RowDisposition.CONSUME),)
        ):
            raise ValueError("Native settlement requires the original consumed chat")
        record = self._recorded_turn(conn)
        self._record_checkpoint_stops(conn, checkpoint_id, seal, record)
        if not seal.final:
            return
        checkpoint = read_native_checkpoint(
            conn, thread_id=self._thread, checkpoint_id=checkpoint_id, serde=self.serde
        )
        reply = _reply(checkpoint, self.attempt.row_id, self.turn)
        ref = _CheckpointReference(
            checkpoint_id=checkpoint_id, inbox_id=self.attempt.row_id
        ).model_dump_json()
        result = HostTurnResult(
            harness="meiva",
            session_id=self._thread,
            provider_turn_id=str(self.turn),
            evidence_ref=ref,
            reply_ref=ref if reply else None,
        )
        self.executor.commit_native_checkpoint(conn, self.request, result)

    def _record_checkpoint_stops(
        self, conn: Connection, checkpoint_id: str, seal: CheckpointSeal, record: HostTurnRecord
    ) -> None:
        stopped = tuple(
            receipt.request for receipt in seal.stop_receipts if receipt.state == "stopped"
        )
        if (not stopped and seal.first_stop is not None) or (
            stopped and seal.first_stop not in stopped
        ):
            raise ValueError("Native checkpoint lacks evidence for its first stop")
        for receipt in seal.stop_receipts:
            if receipt.request.kind == "interrupt" and not record.cancel_requested:
                raise ValueError("Native interrupt has no matching owner cancel request")
            self._journal.record(conn, receipt, checkpoint_id=checkpoint_id)
        if seal.final and record.cancel_requested:
            request = self._claim_interrupt(conn)
            if self._journal.outcome(conn, request) is None:
                receipt = StopReceipt(request=request, state="target_gone")
                self._journal.record(conn, receipt, checkpoint_id=checkpoint_id)


def read_native_host_reply(
    writes: HostLocalWrites,
    agent: UUID,
    result: HostTurnResult,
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
            or record.status is not HostTurnStatus.COMPLETED
            or record.generation > authority.placement.generation
            or record.result != result
        ):
            raise ValueError("Native reply does not belong to this committed owner turn")
        reply = _read_native_result(conn, result, ref, serde=serde)
    if reply is None:
        raise ValueError("Native checkpoint has no published reply")
    return reply


def read_native_turn_messages(conn: Connection, result: HostTurnResult) -> list[BaseMessage]:
    if result.harness != "meiva":
        return []
    ref = _CheckpointReference.model_validate_json(result.evidence_ref)
    checkpoint = read_native_checkpoint(
        conn, thread_id=result.session_id, checkpoint_id=ref.checkpoint_id
    )
    if checkpoint is None:
        return []
    values = object_mapping(checkpoint.checkpoint.get("channel_values"))
    raw_messages = values.get("messages")
    if raw_messages is None:
        return []
    return as_messages(raw_messages)


def verify_native_host_checkpoint(conn: Connection, result: HostTurnResult) -> None:
    if result.harness != "meiva":
        raise ValueError("Native resume requires a committed Native result")
    ref = _CheckpointReference.model_validate_json(result.evidence_ref)
    reply = _read_native_result(conn, result, ref)
    if result.reply_ref != (result.evidence_ref if reply else None):
        raise ValueError("Native result does not match its checkpoint reply")


def native_import_head_digest(conn: Connection, thread_id: int, checkpoint_id: str) -> str:
    checkpoint = read_native_checkpoint(conn, thread_id=str(thread_id))
    if checkpoint is None or checkpoint.checkpoint["id"] != checkpoint_id:
        raise ValueError("Native import head differs from its verified cut")
    values = object_mapping(checkpoint.checkpoint["channel_values"])
    if (
        checkpoint.pending_writes
        or values.get("halted") is not True
        or any(
            values.get(key, False) is not False
            for key in ("turn_active", "exit_requested", "restart_requested")
        )
    ):
        raise ValueError("Native import head is not a settled idle checkpoint")
    header = (
        checkpoint.config,
        checkpoint.parent_config,
        checkpoint.metadata,
        {name: value for name, value in checkpoint.checkpoint.items() if name != "channel_values"},
        {name: value for name, value in values.items() if name != "messages"},
        "messages" in values,
    )
    messages = as_messages(values["messages"]) if "messages" in values else ()
    codec = CheckpointSerializer(allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES)
    digest = sha256(b"meiva.native-import-head.v1\0")
    for part in chain((header,), messages):
        tag, data = codec.dumps_typed(part)
        digest.update(tag.encode("ascii") + b"\0")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def _read_native_result(
    conn: Connection,
    result: HostTurnResult,
    ref: _CheckpointReference,
    *,
    serde: CheckpointSerializer | None = None,
) -> str | None:
    checkpoint = read_native_checkpoint(
        conn, thread_id=result.session_id, checkpoint_id=ref.checkpoint_id, serde=serde
    )
    return _reply(checkpoint, ref.inbox_id, int(result.provider_turn_id))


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
