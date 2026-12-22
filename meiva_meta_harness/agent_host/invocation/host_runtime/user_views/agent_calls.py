import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from uuid import UUID

from base.api_contracts.agent_liveness import derive_state
from base.api_contracts.harness.values import (
    AgentRunStatus,
    AttachedRunStatus,
    agent_run_status_from_attached,
)
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites, HostScopeCheck
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_call_contracts import (
    Interrupt,
    InterruptResult,
    LastMessage,
    LastMessageResult,
    ReadStatus,
    Snapshot,
    StatusResult,
    TurnSnapshot,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.turn_calls import (
    TurnCancelPort,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)
from meiva_meta_harness.domain.peer_contract.authority import AuthorityState

type AgentOperation = Snapshot | ReadStatus | LastMessage | Interrupt
type AgentOperationResult = TurnSnapshot | StatusResult | LastMessageResult | InterruptResult
type ReadAttachedStatus = Callable[[UUID, HostScopeCheck], Awaitable[AttachedRunStatus | None]]


@dataclass(frozen=True, slots=True)
class LocalAgentCalls:
    """Apply a call at the Host that owns the target Agent."""

    writes: HostLocalWrites
    turns: TurnCancelPort
    read_attached_status: ReadAttachedStatus
    projection: ProjectionReader | None
    read_active: Callable[[UUID], Awaitable[bool]] | None = None
    last_contact: Callable[[UUID], datetime | None] | None = None

    def _target_scope(self, target: UUID, principal: OriginPrincipal) -> HostScopeCheck:
        def authorize(state: AuthorityState) -> None:
            if not state.writable:
                raise NotCurrentHostError("Agent operation target is not writable on this host")
            if not self.writes.admit_inbound(principal, target):
                raise PrincipalNotAuthorizedError(principal.value)

        return authorize

    async def execute(
        self, target: UUID, operation: AgentOperation, principal: OriginPrincipal
    ) -> AgentOperationResult:
        authorize = self._target_scope(target, principal)
        if isinstance(operation, Snapshot):
            return await asyncio.to_thread(self._snapshot, target, authorize)
        if isinstance(operation, ReadStatus):
            return await self._read_target_status(target, authorize)
        if isinstance(operation, LastMessage):
            if self.projection is None:
                raise RuntimeError("Agent peer last message requires the Host projection reader")
            text = await self.projection.read_latest_reply(target, authorize=authorize)
            return LastMessageResult(text=text)
        return self._interrupt_selected(target, operation, principal, authorize)

    def _interrupt_selected(
        self,
        target: UUID,
        operation: Interrupt,
        principal: OriginPrincipal,
        authorize: HostScopeCheck,
    ) -> InterruptResult:
        turn_id = operation.turn_id
        if operation.message is None:
            if turn_id is None:
                _ = self._snapshot(target, authorize)
                return InterruptResult(interrupted=False, inbox_id=None)
            inbox_id = self.turns.running_inbox(target)
            stopped = self.turns.request_cancel(target, turn_id=turn_id, authorize=authorize)
            return InterruptResult(interrupted=stopped, inbox_id=inbox_id if stopped else None)
        key = sha256(operation.operation_key.encode()).hexdigest()
        request = InboundRequest(
            target, principal, OperationKey(f"peer-interrupt:{key}"), "chat", operation.message
        )
        interrupted, inbox_id = self.turns.interrupt_with_reason(
            request, selected=turn_id, authorize=authorize
        )
        return InterruptResult(interrupted=interrupted, inbox_id=inbox_id)

    async def _read_target_status(self, target: UUID, authorize: HostScopeCheck) -> StatusResult:
        attached = await self.read_attached_status(target, authorize)
        if attached is not None:
            status = agent_run_status_from_attached(attached)
            if attached == "unavailable":
                return StatusResult(
                    status=status,
                    working=False,
                    active=False,
                    liveness="unavailable",
                    last_seen_at=(
                        None
                        if self.last_contact is None
                        else await asyncio.to_thread(self.last_contact, target)
                    ),
                )
            working = attached == "running"
            active = working or (
                False if self.read_active is None else await self.read_active(target)
            )
            return StatusResult(
                status=status,
                working=working,
                active=active,
                liveness=derive_state(reachable=True, working=working, active=active),
            )
        status = await asyncio.to_thread(self._turn_status, target, authorize)
        working = status == "running"
        active = working or (False if self.read_active is None else await self.read_active(target))
        return StatusResult(
            status=status,
            working=working,
            active=active,
            liveness=derive_state(reachable=True, working=working, active=active),
        )

    def _turn_status(self, target: UUID, authorize: HostScopeCheck) -> AgentRunStatus:
        snapshot = self._snapshot(target, authorize)
        return "running" if snapshot.turn_id is not None else "idling"

    def _snapshot(self, target: UUID, authorize: HostScopeCheck) -> TurnSnapshot:
        with self.writes.local_turn_transaction(target, write=False, authorize=authorize) as (
            _conn,
            _,
        ):
            pass
        return TurnSnapshot(turn_id=self.turns.running_turn_id(target))
