import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from uuid import UUID

from base.api_contracts.agent_liveness import derive_state
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.harness.values import (
    AgentRunStatus,
    AttachedRunStatus,
    agent_run_status_from_attached,
)
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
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
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_roster import (
    ClusterLiveness,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)

type AgentOperation = Snapshot | ReadStatus | LastMessage | Interrupt
type AgentOperationResult = TurnSnapshot | StatusResult | LastMessageResult | InterruptResult
type ReadAttachedStatus = Callable[[UUID], Awaitable[AttachedRunStatus | None]]


type ReadLiveness = Callable[[UUID], Awaitable[ClusterLiveness]]


async def read_local_status(
    target: UUID,
    *,
    read_attached: Callable[[UUID], Awaitable[AttachedRunStatus | None]] | None,
    read_running: Callable[[], Awaitable[bool]],
    read_liveness: ReadLiveness | None,
    last_contact: Callable[[UUID], datetime | None] | None,
) -> StatusResult:
    """The status of an Agent this Host runs, as every caller sees it.

    Without `read_liveness` only the turn itself can make the Agent busy.
    """
    attached = None if read_attached is None else await read_attached(target)
    if attached == "unavailable":
        return StatusResult(
            status=agent_run_status_from_attached(attached),
            working=False,
            active=False,
            liveness="unavailable",
            last_seen_at=(
                None if last_contact is None else await asyncio.to_thread(last_contact, target)
            ),
        )
    if attached is None:
        working = await read_running()
        status: AgentRunStatus = "running" if working else "idling"
    else:
        working = attached == "running"
        status = agent_run_status_from_attached(attached)
    if read_liveness is None:
        return StatusResult(
            status=status,
            working=working,
            active=working,
            liveness=derive_state(reachable=True, working=working, active=working),
        )
    known = await read_liveness(target)
    return StatusResult(
        status=status,
        working=known.derived.working,
        active=known.derived.active,
        liveness=known.derived.state,
        unavailable_hosts=known.unavailable_hosts,
    )


@dataclass(frozen=True, slots=True)
class LocalAgentCalls:
    """Apply a call at the Host that owns the target Agent."""

    writes: HostLocalWrites
    turns: TurnCancelPort
    read_attached_status: ReadAttachedStatus
    projection: ProjectionReader | None
    read_liveness: ReadLiveness | None = None
    last_contact: Callable[[UUID], datetime | None] | None = None

    async def execute(
        self, target: UUID, operation: AgentOperation, principal: OriginPrincipal
    ) -> AgentOperationResult:
        _ = await asyncio.to_thread(self.writes.require_active, target)
        if not self.writes.admit_inbound(principal, target):
            raise PrincipalNotAuthorizedError(principal.value)
        if isinstance(operation, Snapshot):
            return await asyncio.to_thread(self._snapshot, target)
        if isinstance(operation, ReadStatus):
            return await self._read_target_status(target)
        if isinstance(operation, LastMessage):
            if self.projection is None:
                raise RuntimeError("Agent peer last message requires the Host projection reader")
            text = await self.projection.read_latest_output(target)
            return LastMessageResult(text=text)
        return await self._interrupt_selected(target, operation, principal)

    async def _interrupt_selected(
        self,
        target: UUID,
        operation: Interrupt,
        principal: OriginPrincipal,
    ) -> InterruptResult:
        turn_id = operation.turn_id
        if operation.message is None:
            if turn_id is None:
                _ = await asyncio.to_thread(self._snapshot, target)
                return InterruptResult(interrupted=False, inbox_id=None)
            inbox_id = self.turns.running_inbox(target)
            stopped = await self.turns.request_cancel(target, turn_id=turn_id)
            return InterruptResult(interrupted=stopped, inbox_id=inbox_id if stopped else None)
        key = sha256(operation.operation_key.encode()).hexdigest()
        request = InboundRequest(
            target,
            principal,
            OperationKey(f"peer-interrupt:{key}"),
            InboxKind.PEER,
            operation.message,
        )
        interrupted, inbox_id = await self.turns.interrupt_with_reason(request, selected=turn_id)
        return InterruptResult(interrupted=interrupted, inbox_id=inbox_id)

    async def _read_target_status(self, target: UUID) -> StatusResult:
        async def running() -> bool:
            return await asyncio.to_thread(self._turn_status, target) == "running"

        return await read_local_status(
            target,
            read_attached=self.read_attached_status,
            read_running=running,
            read_liveness=self.read_liveness,
            last_contact=self.last_contact,
        )

    def _turn_status(self, target: UUID) -> AgentRunStatus:
        snapshot = self._snapshot(target)
        return "running" if snapshot.turn_id is not None else "idling"

    def _snapshot(self, target: UUID) -> TurnSnapshot:
        _ = self.writes.require_active(target)
        return TurnSnapshot(turn_id=self.turns.running_turn_id(target))
