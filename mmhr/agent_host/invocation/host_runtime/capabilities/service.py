# meiva:note
# `HostCapabilityService`: the one owner of the host capabilities an agent reaches whichever
# transport it speaks. An agent the host runs calls it through the Unix-socket SDK
# (`HostSDKServer`, adapted by `sdk_routes.py`); an external agent calls it through its `/mcp`
# tools (`HostExternalMcpBridge`). It delegates schedule operations to `schedules/`, memory search
# and note reads to `memory.py`, peer resolution/effects to `peer.py`, and ancestor walks to
# `reads.py`.
# meiva:link mmhr/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import datetime
from sqlite3 import Connection
from typing import overload
from uuid import UUID

from base.api_contracts.conversation.chat.user_delivery import AgentStepsSnapshot, StepItemIn
from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.conversation.questions.ask import AskBatch
from base.api_contracts.harness.arp.jsonl import CallUsage
from base.api_contracts.host.agents.agent_roster import (
    AgentDirectoryPage,
    AgentDirectoryQuery,
    AgentDirectoryRow,
    RosterAgent,
)
from base.api_contracts.host.agents.ancestor_wire import AncestorLayer, AncestorQuery, AncestorReply
from base.api_contracts.host.capabilities.agent.peer_capability import (
    AgentMessageRow,
    AgentStatusRow,
    InterruptAgentResult,
    SpawnAgentQuery,
    SpawnAgentResult,
)
from base.api_contracts.host.capabilities.agent.self_capability import (
    AckInboxQuery,
    AskQuery,
    AskQuestionsResult,
    ClaimAliasQuery,
    ClaimAliasResult,
    CloseQuestionQuery,
    CloseQuestionResult,
    DisplayToUserQuery,
    DisplayToUserResult,
    GetInboxQuery,
    InboxAckResult,
    InboxPageResult,
    ListOpenQuestionsQuery,
    OpenQuestionsResult,
    SetLabelQuery,
    SetLabelResult,
    SetStepsQuery,
    StepsResult,
)
from base.api_contracts.host.capabilities.memory_search import (
    MemoryContextBlock,
    MemorySearchPurpose,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from meiva.support.host_sdk import SpawnAgent
from mmhr.agent_host.invocation.host_schedules import HostScheduleEngine
from mmhr.agent_host.invocation.hosted.rows import RegisteredAgent, read_registered
from mmhr.domain.inbox.host_write import NotCurrentHostError, OperationKey

from ..config import AgentConfig
from ..user_views.agent_label import ReadRosterFacts, RosterFacts
from ..user_views.lineage import effective_parents
from .callers import (
    AgentCaller,
    CapabilityRouting,
    ScheduleProcessCaller,
)
from .callers import (
    ExternalCaller as ExternalCaller,
)
from .directory import collect_agents_page
from .lifecycle_capability import LifecycleAccess, LifecycleCapability, LifecycleOperations
from .memory import (
    MemoryAccess as MemoryAccess,
)
from .memory import (
    inherit_body,
    read_memory_note,
    search_memory_with_deadline,
)
from .peer import (
    HostSnapshot,
    PeerAccess,
    find_agent,
    interrupt_peer_agent,
    message_target,
    peer_details,
    peer_row,
    spawn_op_key,
    spawn_peer_agent,
)
from .peer import (
    UnknownAgentError as UnknownAgentError,
)
from .peer import (
    list_machines_snapshot as host_inventory,
)
from .peer import (
    read_peer_liveness as read_cluster_liveness,
)
from .peer import (
    read_peer_message as read_cluster_last_message,
)
from .reads import local_ancestor_chain
from .schedules import operations as schedule_ops
from .schedules.decisions import ScheduleSpec
from .self_capability import SelfAccess, SelfCapability
from .user.capability import (
    UserAccess,
    UserCapability,
    UserOperations,
)


class HostCapabilityService(LifecycleOperations, UserOperations):
    def __init__(
        self,
        *,
        open_db: Callable[..., AbstractContextManager[Connection]],
        clock: Callable[[], datetime],
        now_iso: Callable[[], str],
        local_node: str,
        engine: HostScheduleEngine,
        default_timezone: str | None,
        routing: CapabilityRouting,
        memory: MemoryAccess,
        entries: Mapping[UUID, AgentConfig],
        provider_roster: Mapping[UUID, Harness],
        roster_facts: ReadRosterFacts,
        peer: PeerAccess,
        send_schedule_message: Callable[[UUID, str, str], None] | None = None,
        self_access: SelfAccess,
        lifecycle: LifecycleAccess,
        user: UserAccess,
    ) -> None:
        self._open_db = open_db
        self._clock = clock
        self._now_iso = now_iso
        self._local_node = local_node
        self._engine = engine
        self._default_timezone = default_timezone
        self._routing = routing
        self._memory = memory
        self._entries = entries
        self._provider_roster = provider_roster
        self._roster_facts = roster_facts
        self._peer = peer
        self._send_schedule_message = send_schedule_message
        self._self = SelfCapability(
            self_access,
            alias_for=routing.alias_for,
            allocate_uuid=peer.allocate_uuid,
            clock=clock,
        )
        self._lifecycle = LifecycleCapability(lifecycle, alias_for=routing.alias_for)
        self._user = UserCapability(user)

    @property
    def supports_questions(self) -> bool:
        return self._self.questions_available

    @property
    def supports_steps(self) -> bool:
        return self._self.steps_available

    async def has_mcp_inbox(self, agent_uuid: str) -> bool:
        return await self._self.has_mcp_inbox(agent_uuid)

    async def set_label(self, query: SetLabelQuery, caller: ExternalCaller) -> SetLabelResult:
        return await self._self.set_label(query, caller)

    async def claim_alias(self, agent: UUID) -> int:
        return await self._self.claim_alias(agent)

    async def claim_alias_mcp(
        self, query: ClaimAliasQuery, caller: ExternalCaller
    ) -> ClaimAliasResult:
        return await self._self.claim_alias_mcp(query, caller)

    async def get_inbox(self, query: GetInboxQuery, caller: ExternalCaller) -> InboxPageResult:
        return await self._self.get_inbox(query, caller)

    async def ack_inbox(self, query: AckInboxQuery, caller: ExternalCaller) -> InboxAckResult:
        return await self._self.ack_inbox(query, caller)

    async def display_to_user(
        self, query: DisplayToUserQuery, caller: ExternalCaller
    ) -> DisplayToUserResult:
        return await self._self.display_to_user(query, caller)

    async def ask(self, query: AskQuery, caller: ExternalCaller) -> AskQuestionsResult:
        return await self._self.ask(query, caller)

    async def close_question(
        self, query: CloseQuestionQuery, caller: ExternalCaller
    ) -> CloseQuestionResult:
        return await self._self.close_question(query, caller)

    async def list_open_questions(
        self, query: ListOpenQuestionsQuery, caller: ExternalCaller
    ) -> OpenQuestionsResult:
        return await self._self.list_open_questions(query, caller)

    async def set_steps(self, query: SetStepsQuery, caller: ExternalCaller) -> StepsResult:
        return await self._self.set_steps(query, caller)

    async def ask_user(
        self,
        agent: UUID,
        body: AskBatch,
        operation_key: str,
    ) -> list[int]:
        return await self._self.ask_user(agent, body, operation_key)

    async def close_user_question(self, agent: UUID, question_id: int) -> None:
        await self._self.close_user_question(agent, question_id)

    async def record_model_call(self, agent: UUID, call: CallUsage) -> None:
        await self._self.record_model_call(agent, call)

    async def apply_steps(
        self,
        agent: UUID,
        items: Sequence[StepItemIn],
        goal: str | None,
    ) -> AgentStepsSnapshot:
        return await self._self.apply_steps(agent, items, goal)

    async def list_agents(self, query: AgentDirectoryQuery) -> AgentDirectoryPage[int]:
        peers, unavailable = await self._read_directory()
        return await asyncio.to_thread(
            collect_agents_page,
            peers=peers,
            unavailable_hosts=unavailable,
            provider_roster=self._provider_roster.keys(),
            cluster_alias_for=self._routing.alias_for,
            facts=self._roster_facts,
            query=query,
        )

    async def create_schedule(
        self,
        spec: ScheduleSpec,
        *,
        creator: UUID | None,
        external: str | None = None,
        allow_script: bool = False,
    ) -> dict[str, object]:
        return await schedule_ops.create_schedule(
            self._engine,
            spec,
            creator=creator,
            external=external,
            allow_script=allow_script,
            node=self._local_node,
            default_timezone=self._default_timezone,
            clock=self._clock,
            alias_for=self._routing.alias_for,
            resolve_agent=self.resolve_agent,
        )

    async def _read_directory(self) -> tuple[tuple[RosterAgent, ...], tuple[str, ...]]:
        directory = self._peer.directory
        if directory is None:
            return (), ()
        snapshot = await directory.snapshot()
        return (
            tuple(row for reply in snapshot.replies.values() for row in reply.agents),
            snapshot.unavailable_hosts,
        )

    async def _peer_details(self, target: int | str | UUID) -> tuple[UUID, AgentDirectoryRow, str]:
        return await peer_details(
            target,
            peer=self._peer,
            resolve_target=self._routing.resolve_target,
            local_node=self._local_node,
            provider_roster=self._provider_roster,
            local_row=self._local_row,
        )

    def _shown_labels(self, agents: Sequence[UUID]) -> dict[UUID, str | None]:
        return {agent: facts.label for agent, facts in self._roster_facts(agents).items()}

    def _local_row(self, agent: UUID) -> AgentDirectoryRow:
        return peer_row(
            agent,
            local_agents=self._provider_roster.keys(),
            labels=self._shown_labels,
            alias_for=self._routing.alias_for,
        )

    async def resolve_agent(self, target: int | str | UUID) -> UUID:
        return (
            await find_agent(target, peer=self._peer, resolve_target=self._routing.resolve_target)
        )[0]

    def _peer_source(self, caller: AgentCaller | ExternalCaller) -> UUID | None:
        return caller.agent if isinstance(caller, AgentCaller) else None

    async def read_peer_status(
        self, target: int | str | UUID, caller: AgentCaller | ExternalCaller
    ) -> AgentStatusRow:
        resolved, row, peer_host = await self._peer_details(target)
        snapshot = await read_cluster_liveness(
            cluster_uuid=resolved,
            host_node=peer_host,
            local_node=self._local_node,
            read_running=self._peer.read_running,
            read_attached=self._peer.read_attached,
            read_liveness=self._peer.read_liveness,
            last_contact=self._peer.last_contact,
            agent_calls=self._peer.calls,
            source=self._peer_source(caller),
        )
        return AgentStatusRow(
            uuid=row.uuid,
            alias=row.alias,
            label=row.label,
            status=snapshot.status,
            working=snapshot.working,
            active=snapshot.active,
            liveness=snapshot.liveness,
            last_seen_at=snapshot.last_seen_at,
            unavailable_hosts=snapshot.unavailable_hosts,
        )

    async def read_peer_message(
        self, target: int | str | UUID, caller: AgentCaller | ExternalCaller
    ) -> AgentMessageRow:
        resolved, row, peer_host = await self._peer_details(target)
        message = await read_cluster_last_message(
            cluster_uuid=resolved,
            host_node=lambda: peer_host,
            local_node=self._local_node,
            latest_reply=self._peer.latest_reply,
            agent_calls=self._peer.calls,
            source=self._peer_source(caller),
        )
        return AgentMessageRow(uuid=row.uuid, alias=row.alias, label=row.label, text=message)

    async def list_machines(self) -> list[HostSnapshot]:
        return await host_inventory(
            writes=self._peer.writes,
            local_node=self._local_node,
            available_harnesses=self._peer.available_harnesses,
            peer_status=self._peer.peer_status,
        )

    # meiva:note
    # One send path: an SDK agent and an external MCP agent send as `agent:<caller>`, and both are
    # answered "delivered" once the target's inbox holds the message, or get the reason it did not.
    async def send_message(
        self,
        target: int | str | UUID,
        content: str,
        caller: AgentCaller | ExternalCaller,
        *,
        operation_key: str | None,
        delivery: InboxDelivery | None = None,
    ) -> None:
        source = self._message_source(caller)
        sender = self._peer.delivery
        if sender is None:
            raise NotCurrentHostError("This host has no agent delivery configured")
        if operation_key is None:
            if isinstance(caller, AgentCaller):
                raise ValueError("An agent message requires an operation key")
            operation_key = spawn_op_key(self._peer.allocate_uuid, "ext-mcp")
        resolved, home = await message_target(
            target, peer=self._peer, resolve_target=self._routing.resolve_target
        )
        _ = await sender.send(
            source,
            resolved,
            OperationKey(operation_key),
            content,
            kind=InboxKind.PEER,
            delivery=delivery,
            home=home,
        )

    def _message_source(self, caller: AgentCaller | ExternalCaller) -> UUID:
        if isinstance(caller, AgentCaller):
            return caller.agent
        if caller.caller is None:
            raise PermissionError("An external message requires a verified caller")
        return UUID(caller.caller)

    @overload
    async def spawn_agent(
        self, request: SpawnAgent, caller: AgentCaller
    ) -> tuple[UUID, int | None]: ...

    @overload
    async def spawn_agent(
        self, request: SpawnAgentQuery, caller: ExternalCaller
    ) -> SpawnAgentResult: ...

    async def spawn_agent(
        self, request: SpawnAgent | SpawnAgentQuery, caller: AgentCaller | ExternalCaller
    ) -> tuple[UUID, int | None] | SpawnAgentResult:
        return await spawn_peer_agent(
            request,
            caller,
            peer=self._peer,
            local_node=self._local_node,
            provider_roster=self._provider_roster,
            resolve_target=self._routing.resolve_target,
        )

    @overload
    async def interrupt_agent(
        self,
        target: int | str | UUID,
        caller: AgentCaller,
        *,
        message: str,
        operation_key: str | None,
    ) -> bool: ...

    @overload
    async def interrupt_agent(
        self,
        target: int | str | UUID,
        caller: ExternalCaller,
        *,
        message: str | None,
        operation_key: str | None,
    ) -> InterruptAgentResult: ...

    async def interrupt_agent(
        self,
        target: int | str | UUID,
        caller: AgentCaller | ExternalCaller,
        *,
        message: str | None,
        operation_key: str | None,
    ) -> bool | InterruptAgentResult:
        return await interrupt_peer_agent(
            target,
            caller,
            message=message,
            operation_key=operation_key,
            peer=self._peer,
            local_node=self._local_node,
            resolve_target=self._routing.resolve_target,
            details=self._peer_details,
        )

    async def list_schedules(self, caller: UUID | None) -> list[dict[str, object]]:
        return await schedule_ops.list_schedules(
            self._engine, caller, node=self._local_node, alias_for=self._routing.alias_for
        )

    async def get_schedule(self, schedule_id: int, caller: UUID | None) -> dict[str, object]:
        return await schedule_ops.get_schedule(
            self._engine,
            schedule_id,
            caller,
            node=self._local_node,
            alias_for=self._routing.alias_for,
        )

    async def manage_schedule(
        self, schedule_id: int, action: str, *, caller: UUID | None
    ) -> dict[str, object]:
        return await schedule_ops.manage_schedule(
            self._engine,
            schedule_id,
            action,
            caller=caller,
            node=self._local_node,
            alias_for=self._routing.alias_for,
        )

    async def send_from_schedule(
        self,
        target: int | UUID,
        content: str,
        operation_key: str,
        caller: ScheduleProcessCaller,
    ) -> None:
        await schedule_ops.send_from_schedule(
            self._engine,
            target,
            content,
            operation_key,
            caller,
            resolve_agent=self.resolve_agent,
            send_schedule_message=self._send_schedule_message,
        )

    async def memory_search(
        self,
        query: str,
        *,
        k: int,
        purpose: MemorySearchPurpose = "search",
        exclude: Collection[str] = (),
        context_blocks: Sequence[MemoryContextBlock] = (),
        deadline_s: float | None = None,
    ) -> list[dict[str, object]]:
        return await search_memory_with_deadline(
            self._memory,
            query,
            k=k,
            purpose=purpose,
            exclude=exclude,
            context_blocks=context_blocks,
            deadline_s=deadline_s,
        )

    async def memory_read(self, path: str) -> dict[str, object]:
        return await asyncio.to_thread(read_memory_note, self._memory.root, path)

    # meiva:note
    # The consecutive ancestors on this Host, starting at `query.agent`: each one's alias, label,
    # workspace `memory/INHERIT.md` path and body (at most one character over the asked cap), and
    # the parent above them when it is on another Host. The links come from the registry rows, so
    # a nesting written a moment ago counts without a restart.
    async def ancestor_layers(self, query: AncestorQuery) -> AncestorReply:
        return await asyncio.to_thread(self._ancestor_layers, query)

    def _ancestor_layers(self, query: AncestorQuery) -> AncestorReply:
        with self._open_db(read_only=True) as conn:
            registered = read_registered(conn)
        birth = {agent: row.parent for agent, row in registered.items() if row.parent is not None}
        nested = {
            agent: row.nested_under
            for agent, row in registered.items()
            if row.nested_under is not None
        }
        chain = local_ancestor_chain(
            query.agent,
            parents=effective_parents(birth, nested),
            on_host=registered,
            levels=query.levels,
        )
        facts = self._roster_facts(chain.agents)
        layers = tuple(
            self._ancestor_layer(
                agent, registered[agent], facts, max_body_chars=query.max_body_chars
            )
            for agent in chain.agents
        )
        return AncestorReply(node=self._local_node, layers=layers, next=chain.next)

    def _ancestor_layer(
        self,
        agent: UUID,
        row: RegisteredAgent,
        facts: Mapping[UUID, RosterFacts],
        *,
        max_body_chars: int,
    ) -> AncestorLayer:
        workspace = row.workspace
        if workspace is None and (entry := self._entries.get(agent)) is not None:
            workspace = entry.workspace
        path = None if workspace is None else workspace / "memory" / "INHERIT.md"
        label = None if (found := facts.get(agent)) is None else found.label
        return AncestorLayer(
            uuid=agent,
            alias=self._routing.alias_for(agent),
            label=label,
            host=self._local_node,
            inherit_path=None if path is None else str(path),
            inherit_body=None
            if path is None
            else inherit_body(path, max_body_chars=max_body_chars),
        )
