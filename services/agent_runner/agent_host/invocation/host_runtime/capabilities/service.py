# meiva:note
# `HostCapabilityService`: the one owner of the host capabilities an agent reaches whichever
# transport it speaks. An agent the host runs calls it through the Unix-socket SDK
# (`HostSDKServer`, adapted by `sdk_routes.py`); an external agent calls it through its `/mcp`
# tools (`HostExternalMcpBridge`). It writes and manages the host's schedules, reserves and sends
# schedule-process messages, reads peer status and last messages and lists hosts on demand, sends
# messages, spawns workers and interrupts peers for both principals, searches the shared memory
# pool through the memory-search sidecar, reads vault notes and reads the birth chain above an
# agent. The decisions are `decisions.py` and `reads.py`; this shell reads the stores and runs the
# effects with the handles a root passed in, `schedule_process.py` holds the record of a running
# schedule process and `peer.py` holds the peer helpers and port.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import overload
from uuid import UUID

import httpx

from base.agents.inbox.host_write import (
    NotCurrentHostError,
    OperationKey,
    OperationKeyConflictError,
    PrincipalNotAuthorizedError,
)
from base.agents.incarnation.host_capability_wire import BornAncestor
from base.agents.incarnation.host_sdk import (
    AgentInterruptResult,
    InterruptAgent,
    SpawnAgent,
)
from base.api_contracts.agent_contract import Harness
from base.api_contracts.agent_roster import (
    AgentDirectoryPage,
    AgentDirectoryQuery,
    AgentDirectoryRow,
)
from base.api_contracts.ask import AskBatch
from base.api_contracts.inbox_delivery import InboxDelivery
from base.api_contracts.memory_search import MemorySearchPurpose
from base.api_contracts.peer_capability import (
    AgentMessageRow,
    AgentStatusRow,
    InterruptAgentResult,
    SendMessageResult,
    SpawnAgentQuery,
    SpawnAgentResult,
)
from base.api_contracts.self_capability import (
    AckInboxQuery,
    AskQuery,
    AskQuestionsResult,
    CloseQuestionQuery,
    CloseQuestionResult,
    DisplayToUserQuery,
    DisplayToUserResult,
    GetInboxQuery,
    InboxAckResult,
    InboxPageResult,
    ListOpenQuestionsQuery,
    OpenQuestionsResult,
    RegisterAgentResult,
    SetLabelQuery,
    SetLabelResult,
    SetStepsQuery,
    StepsResult,
)
from base.api_contracts.user_delivery import AgentStepsSnapshot, StepItemIn
from base.cluster.authority.peer_contract.trust import body_digest, canonical_json
from base.native_process.ownership import OwnedProcess
from services.agent_runner.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    ScheduleRow,
)
from services.agent_runner.agent_host.invocation.host_schedules.store import format_instant

from ..config import ManagedBirthFacts
from .callers import AgentCaller, CapabilityRouting, ExternalCaller
from .decisions import ScheduleSpec, schedule_target
from .directory import DirectoryLabels, collect_agents_page
from .lifecycle_capability import LifecycleAccess, LifecycleCapability, LifecycleOperations
from .memory import SemanticMemory, read_memory_note, search_memory, semantic_search
from .operator.capability import (
    OperatorAccess,
    OperatorCapability,
    OperatorOperations,
)
from .peer import (
    HostSnapshot,
    PeerAccess,
    cluster_host_node,
    interrupt_external_agent,
    no_claim,
    peer_row,
    send_external_message,
    spawn_external_agent,
    spawn_op_key,
)
from .peer import (
    list_machines_snapshot as host_inventory,
)
from .peer import (
    read_peer_message as read_cluster_last_message,
)
from .peer import (
    read_peer_status as read_cluster_status,
)
from .reads import ancestor_path, memory_fetch_count
from .schedule_process import ScheduleProcess
from .schedule_rows import new_message_schedule, schedule_wire
from .self_capability import SelfAccess, SelfCapability


class UnknownAgentError(LookupError):
    """A target alias does not resolve to one agent of the cluster."""


# meiva:note
# Where shared memory lives and how to reach the memory-search sidecar: the pool root, the
# sidecar's text-search address, and the embedding-space target of semantic search.
@dataclass(frozen=True, slots=True)
class MemoryAccess:
    root: Path | None
    search_uri: str | None = None
    semantic: SemanticMemory | None = None
    http_client: httpx.AsyncClient | None = None


class HostCapabilityService(LifecycleOperations, OperatorOperations):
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
        births: Mapping[UUID, ManagedBirthFacts],
        provider_roster: Mapping[UUID, Harness],
        directory_labels: DirectoryLabels,
        peer: PeerAccess,
        send_schedule_message: Callable[[UUID, str, str], None] | None = None,
        self_access: SelfAccess,
        lifecycle: LifecycleAccess,
        operator: OperatorAccess,
    ) -> None:
        self._open_db = open_db
        self._clock = clock
        self._now_iso = now_iso
        self._local_node = local_node
        self._engine = engine
        self._default_timezone = default_timezone
        self._routing = routing
        self._memory = memory
        self._births = births
        self._provider_roster = provider_roster
        self._directory_labels = directory_labels
        self._peer = peer
        self._send_schedule_message = send_schedule_message
        self._self = SelfCapability(
            self_access,
            alias_for=routing.alias_for,
            allocate_uuid=peer.allocate_uuid,
            clock=clock,
        )
        self._lifecycle = LifecycleCapability(lifecycle, alias_for=routing.alias_for)
        self._operator = OperatorCapability(operator)

    @property
    def supports_questions(self) -> bool:
        return self._self.questions_available

    @property
    def supports_steps(self) -> bool:
        return self._self.steps_available

    async def register_agent(self, label: str) -> RegisterAgentResult:
        return await self._self.register_agent(label)

    async def has_mcp_inbox(self, agent_uuid: str) -> bool:
        return await self._self.has_mcp_inbox(agent_uuid)

    async def set_label(self, query: SetLabelQuery, caller: ExternalCaller) -> SetLabelResult:
        return await self._self.set_label(query, caller)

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
        authorize: Callable[[Connection], None],
    ) -> list[int]:
        return await self._self.ask_user(agent, body, operation_key, authorize)

    async def close_user_question(
        self, agent: UUID, question_id: int, authorize: Callable[[Connection], None]
    ) -> None:
        await self._self.close_user_question(agent, question_id, authorize)

    async def apply_steps(
        self,
        agent: UUID,
        items: Sequence[StepItemIn],
        goal: str | None,
        authorize: Callable[[Connection], None],
    ) -> AgentStepsSnapshot:
        return await self._self.apply_steps(agent, items, goal, authorize)

    async def list_agents(self, query: AgentDirectoryQuery) -> AgentDirectoryPage[int]:
        return await asyncio.to_thread(
            collect_agents_page,
            open_db=lambda: self._open_db(read_only=True),
            provider_roster=self._provider_roster.keys(),
            managed_births=self._births,
            cluster_alias_for=self._routing.alias_for,
            labels=self._directory_labels.read,
            configured_display=self._directory_labels.configured_display(),
            query=query,
        )

    # meiva:note
    # An agent's schedule is stored in its own `agent.db` and delivers a message from the agent.
    # A caller with no `agent.db` (an `/mcp` identity) creates a host schedule, which delivers as
    # `machine-schedule:<node>` through the node outbox to a local or remote agent.
    async def create_schedule(
        self, spec: ScheduleSpec, *, creator: UUID | None, external: str | None = None
    ) -> dict[str, object]:
        def run() -> dict[str, object]:
            target = self._target_agent(schedule_target(spec, creator))
            created_by = (
                f"agent:{creator}"
                if creator is not None
                else None
                if external is None
                else f"external:{external}"
            )
            new = new_message_schedule(
                spec,
                target=target,
                created_by=created_by,
                now=self._clock(),
                default_timezone=self._default_timezone,
            )
            return self._wire(self._engine.create(creator, new), creator)

        return await asyncio.to_thread(run)

    def _wire(
        self, row: ScheduleRow, owner: UUID | None, *, removed: bool = False
    ) -> dict[str, object]:
        return schedule_wire(
            row,
            owner=owner,
            node=self._local_node,
            alias_for=self._routing.alias_for,
            removed=removed,
        )

    # meiva:note
    # Resolve a target an agent named to the cluster agent it identifies. A non-UUID result is
    # mapped by the schedule path that asked: creation refuses an external agent, while a
    # schedule process knows only cluster agents.
    def _cluster_agent(self, target: int | str, *, invalid: Callable[[object], Exception]) -> UUID:
        resolved = self._routing.resolve_target(target)
        if not isinstance(resolved, UUID):
            raise invalid(resolved)
        return resolved

    def _target_agent(self, target: int | str) -> UUID:
        def invalid(resolved: object) -> Exception:
            if resolved is None:
                return UnknownAgentError(f"Unknown target agent: {target}")
            return ValueError("an external agent cannot be the target of a schedule")

        return self._cluster_agent(target, invalid=invalid)

    def _peer_agent(self, target: int | str | UUID) -> UUID:
        value: int | str = str(target) if isinstance(target, UUID) else target
        return self._cluster_agent(
            value, invalid=lambda _resolved: UnknownAgentError(f"Unknown agent: {target}")
        )

    # meiva:note
    # An SDK peer effect names either an authoritative UUID (the delivery and peer-call locators
    # find a remote agent this host has not summarized yet) or a legacy alias to resolve.
    def _agent_peer_target(self, target: int | str | UUID) -> UUID:
        if isinstance(target, UUID):
            return target
        if isinstance(target, str):
            try:
                parsed = UUID(target)
            except ValueError:
                parsed = None
            if parsed is not None:
                return parsed
        return self._peer_agent(target)

    # The external `/mcp` effects keep resolving every target through `_peer_agent`: they route
    # by local summaries or route snapshots and `host_deliver`, not a peer locator, so an unknown
    # UUID cannot reach a remote agent and stays an `unknown_alias` refusal.
    def _peer_identity(self, target: int | str | UUID) -> tuple[UUID, AgentDirectoryRow]:
        resolved = self._peer_agent(target)
        row = peer_row(
            resolved,
            open_db=lambda: self._open_db(read_only=True),
            local_agents=self._provider_roster.keys(),
            labels=self._directory_labels.read,
            alias_for=self._routing.alias_for,
        )
        return resolved, row

    def _peer_host(self, resolved: UUID) -> str | None:
        return cluster_host_node(self._peer.writes, lambda: self._open_db(read_only=True), resolved)

    def _peer_details(self, target: int | str | UUID) -> tuple[UUID, AgentDirectoryRow, str | None]:
        resolved, row = self._peer_identity(target)
        return resolved, row, self._peer_host(resolved)

    def _peer_source(
        self, caller: AgentCaller | ExternalCaller
    ) -> tuple[UUID | None, Callable[[Connection], None]]:
        if isinstance(caller, AgentCaller):
            return caller.agent, caller.authorize_source
        return None, no_claim

    async def read_peer_status(
        self, target: int | str | UUID, caller: AgentCaller | ExternalCaller
    ) -> AgentStatusRow:
        resolved, row, peer_host = await asyncio.to_thread(self._peer_details, target)
        source, authorize_source = self._peer_source(caller)
        status = await read_cluster_status(
            cluster_uuid=resolved,
            host_node=peer_host,
            local_node=self._local_node,
            read_running=self._peer.read_running,
            read_attached=self._peer.read_attached,
            agent_calls=self._peer.calls,
            source=source,
            authorize_source=authorize_source,
        )
        return AgentStatusRow(uuid=row.uuid, alias=row.alias, label=row.label, status=status)

    async def read_peer_message(
        self, target: int | str | UUID, caller: AgentCaller | ExternalCaller
    ) -> AgentMessageRow:
        resolved, row = await asyncio.to_thread(self._peer_identity, target)
        source, authorize_source = self._peer_source(caller)
        message = await read_cluster_last_message(
            cluster_uuid=resolved,
            host_node=lambda: self._peer_host(resolved),
            local_node=self._local_node,
            writes=self._peer.writes,
            latest_reply=self._peer.latest_reply,
            agent_calls=self._peer.calls,
            source=source,
            authorize_source=authorize_source,
        )
        return AgentMessageRow(uuid=row.uuid, alias=row.alias, label=row.label, text=message)

    async def list_machines(self) -> list[HostSnapshot]:
        return await host_inventory(
            writes=self._peer.writes,
            open_db=lambda: self._open_db(read_only=True),
            local_node=self._local_node,
            available_harnesses=self._peer.available_harnesses,
            peer_status=self._peer.peer_status,
        )

    # meiva:note
    # An SDK agent sends as itself through its agent outbox (`agent:<caller>`), while an external
    # MCP caller must carry a verified identity and sends as `agent:<caller>` through the
    # node/external route (`_send_external_message`), returning the peer row and inbox receipt.
    @overload
    async def send_message(
        self,
        target: int | str | UUID,
        content: str,
        caller: AgentCaller,
        *,
        operation_key: str | None,
        delivery: InboxDelivery | None = None,
    ) -> None: ...

    @overload
    async def send_message(
        self,
        target: int | str | UUID,
        content: str,
        caller: ExternalCaller,
        *,
        operation_key: str | None,
        delivery: InboxDelivery | None = None,
    ) -> SendMessageResult: ...

    async def send_message(
        self,
        target: int | str | UUID,
        content: str,
        caller: AgentCaller | ExternalCaller,
        *,
        operation_key: str | None,
        delivery: InboxDelivery | None = None,
    ) -> SendMessageResult | None:
        if isinstance(caller, AgentCaller):
            resolved = await asyncio.to_thread(self._agent_peer_target, target)
            outbox = self._peer.delivery
            if outbox is None:
                raise NotCurrentHostError("This host has no agent delivery configured")
            if operation_key is None:
                raise ValueError("An agent message requires an operation key")
            key = OperationKey(operation_key)
            _ = await asyncio.to_thread(
                outbox.enqueue,
                caller.agent,
                resolved,
                key,
                content,
                kind="chat",
                delivery=delivery,
                authorize_source=caller.authorize_source,
            )
            return None
        if caller.caller is None:
            raise PermissionError("An external message requires a verified caller")
        resolved, row, peer_host = await asyncio.to_thread(self._peer_details, target)
        op_key = operation_key or spawn_op_key(self._peer.allocate_uuid, "ext-mcp")
        inbox_id = await send_external_message(
            writes=self._peer.writes,
            host_deliver=self._peer.host_deliver,
            local_node=self._local_node,
            cluster_uuid=resolved,
            host_node=peer_host,
            principal=f"agent:{caller.caller}",
            op_key=op_key,
            content=content,
            delivery=delivery,
        )
        return SendMessageResult(
            uuid=row.uuid,
            alias=row.alias,
            label=row.label,
            delivered=True,
            inbox_id=inbox_id,
        )

    # meiva:note
    # An SDK agent spawns a child under its live caller scope on this host, or asks the target
    # node through `spawn_remote` after the same birth-scope check. An external MCP caller must
    # carry a verified identity; its fork parent resolves to an agent UUID and the child records
    # the external spawner. Remote spawns return no local UUID, only the assigned alias.
    @overload
    async def spawn_agent(self, request: SpawnAgent, caller: AgentCaller) -> int: ...

    @overload
    async def spawn_agent(
        self, request: SpawnAgentQuery, caller: ExternalCaller
    ) -> SpawnAgentResult: ...

    async def spawn_agent(
        self, request: SpawnAgent | SpawnAgentQuery, caller: AgentCaller | ExternalCaller
    ) -> int | SpawnAgentResult:
        if isinstance(caller, AgentCaller):
            if not isinstance(request, SpawnAgent):
                raise TypeError(f"Agent spawn request is not SpawnAgent: {type(request).__name__}")
            births = self._peer.births
            if births is None:
                raise PrincipalNotAuthorizedError("Managed birth is not configured on this host")
            target_host = await asyncio.to_thread(births.resolve_host, request.machine)
            scope = caller.spawn_scope
            if target_host == self._local_node:
                return await births.create_child(caller.agent, request, scope)
            calls = self._peer.calls
            if calls is None:
                raise NotCurrentHostError("Remote spawn requires peer agent calls on this host")

            def authorize_local() -> int | None:
                with scope():
                    _ = births.authorize_remote_spawn(caller.agent, request)
                return self._routing.alias_for(caller.agent)

            parent_alias = await asyncio.to_thread(authorize_local)
            return await calls.spawn_remote(
                caller.agent, parent_alias, target_host, request, caller.authorize_source
            )
        if not isinstance(request, SpawnAgentQuery):
            raise TypeError(
                f"External spawn request is not SpawnAgentQuery: {type(request).__name__}"
            )
        if caller.caller is None:
            raise PermissionError("An external spawn requires a verified caller")
        births = self._peer.births
        if births is None:
            raise RuntimeError("Agent spawning is not configured on this host")
        row = await spawn_external_agent(
            births=births,
            params=request.model_dump(mode="python", exclude={"caller"}),
            spawner_uuid=UUID(caller.caller),
            local_node=self._local_node,
            provider_roster=self._provider_roster,
            agent_calls=self._peer.calls,
            resolve_fork_parent=self._resolve_fork_parent,
        )
        return SpawnAgentResult.model_validate(row)

    def _resolve_fork_parent(self, target: int | str) -> UUID:
        return self._cluster_agent(
            target,
            invalid=lambda _resolved: UnknownAgentError(f"Unknown fork_from agent: {target}"),
        )

    # meiva:note
    # An SDK agent interrupts through the peer-call intent/replay path as itself; an external MCP
    # caller uses the node path, whose local interruption queues a message or cancels the running
    # turn and whose remote call carries the default reason. Both return the boolean outcome.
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
        if isinstance(caller, AgentCaller):
            resolved = await asyncio.to_thread(self._agent_peer_target, target)
            calls = self._peer.calls
            if calls is None:
                raise NotCurrentHostError("Agent interruption requires peer agent calls")
            if message is None:
                raise ValueError("An agent interrupt requires a non-empty message")
            result = await calls.call(
                caller.agent,
                resolved,
                InterruptAgent(target=resolved, message=message, operation_key=operation_key),
                caller.authorize_source,
            )
            if not isinstance(result, AgentInterruptResult):
                raise TypeError("Agent interruption returned another result")
            return result.interrupted
        resolved, row, peer_host = await asyncio.to_thread(self._peer_details, target)
        alias = await asyncio.to_thread(self._routing.alias_for, resolved)
        result = await interrupt_external_agent(
            writes=self._peer.writes,
            turns=self._peer.turns,
            cluster_uuid=resolved,
            host_node=peer_host,
            local_node=self._local_node,
            alias=alias,
            read_running=self._peer.read_running,
            allocate_op_key=lambda: spawn_op_key(self._peer.allocate_uuid, "ext-int"),
            agent_calls=self._peer.calls,
            message=message,
            operation_key=operation_key,
        )
        return InterruptAgentResult.model_validate(
            {
                "uuid": row.uuid,
                "alias": row.alias,
                "label": row.label,
                "interrupted": result["interrupted"],
                "inbox_id": result.get("inbox_id"),
            }
        )

    async def list_schedules(self, caller: UUID | None) -> list[dict[str, object]]:
        def run() -> list[dict[str, object]]:
            rows, _ = self._engine.snapshot(caller)
            return [self._wire(row, caller) for row in rows]

        return await asyncio.to_thread(run)

    async def get_schedule(self, schedule_id: int, caller: UUID | None) -> dict[str, object]:
        return await asyncio.to_thread(
            lambda: self._wire(self._engine.read(caller, schedule_id), caller)
        )

    # meiva:note
    # `cancel` removes the row and answers with it as it was, marked cancelled; `run_now`
    # delivers the schedule once without moving its next fire.
    async def manage_schedule(
        self, schedule_id: int, action: str, *, caller: UUID | None
    ) -> dict[str, object]:
        def run() -> dict[str, object]:
            engine = self._engine
            match action:
                case "enable" | "disable":
                    row = engine.set_enabled(caller, schedule_id, enabled=action == "enable")
                    return {**self._wire(row, caller), "action": action}
                case "cancel":
                    row = engine.read(caller, schedule_id)
                    engine.delete(caller, schedule_id)
                    return {**self._wire(row, caller, removed=True), "action": action}
                case "run_now":
                    return {
                        **self._wire(engine.run_now(caller, schedule_id), caller),
                        "action": action,
                    }
                case _:
                    raise ValueError(
                        f"schedule action must be enable, disable, cancel or run_now: {action!r}"
                    )

        return await asyncio.to_thread(run)

    # meiva:note
    # A schedule process addresses any cluster agent by its legacy number. An unresolved alias,
    # or a target that is not an agent of the cluster, is unknown to this host.
    def _schedule_process_target(self, target: int) -> UUID:
        return self._cluster_agent(
            target,
            invalid=lambda _resolved: UnknownAgentError(f"Unknown target agent: {target}"),
        )

    # meiva:note
    # Reserve the next call ordinal of a schedule process for one target before it sends. The
    # ordinal belongs to this run: another process or slot cannot use it, and a send must name
    # the target the ordinal was reserved for.
    async def reserve_schedule_call(
        self, process: ScheduleProcess, peer: OwnedProcess, target: int
    ) -> int:
        def run() -> int:
            resolved = self._schedule_process_target(target)
            with process.lock:
                ordinal = next(process.ordinals)
                process.calls[(*peer.birth_key(), ordinal)] = (resolved, None)
            return ordinal

        return await asyncio.to_thread(run)

    # meiva:note
    # A schedule process sends as `machine-schedule:<node>` through the host's schedule sink,
    # keyed by schedule, slot, process birth and call ordinal (a repeated send delivers once).
    # Returns False when the ordinal was not reserved for this run; a reused ordinal with a
    # different target or content is an operation conflict.
    async def send_from_schedule(
        self,
        process: ScheduleProcess,
        peer: OwnedProcess,
        target: int,
        ordinal: int,
        content: str,
    ) -> bool:
        def run() -> bool:
            resolved = self._schedule_process_target(target)
            send = self._send_schedule_message
            if send is None:
                raise NotCurrentHostError("This host cannot deliver schedule messages")
            birth = peer.birth_key()
            call = (*birth, ordinal)
            content_digest = body_digest(content.encode())
            with process.lock:
                reserved = process.calls.get(call)
                if reserved is None:
                    return False
                if reserved[0] != resolved or reserved[1] not in {None, content_digest}:
                    raise OperationKeyConflictError(
                        "schedule call ordinal identifies another effect"
                    )
                process.calls[call] = (resolved, content_digest)
            key_digest = body_digest(
                canonical_json(
                    {
                        "domain": "meiva.schedule-sdk-send.v2",
                        "node": self._local_node,
                        "schedule": process.schedule_id,
                        "slot": format_instant(process.nominal),
                        "peer": peer.pid,
                        "peer_birth": f"{birth[1]}:{birth[2]}",
                        "ordinal": ordinal,
                    }
                )
            )
            send(resolved, f"schedule-sdk:{key_digest}", content)
            return True

        return await asyncio.to_thread(run)

    # meiva:note
    # A search of the shared memory pool. `search` (an agent's own query) answers from the
    # memory-search sidecar and falls back to the local Markdown scan; `recall` (the
    # conversation as the query) answers only from semantic search, whose scores are similarity,
    # so a recall threshold never meets the scan's unbounded term counts. Excluded pool paths
    # are left out of the answer; `deadline_s` bounds the whole search.
    async def memory_search(
        self,
        query: str,
        *,
        k: int,
        purpose: MemorySearchPurpose = "search",
        exclude: Collection[str] = (),
        deadline_s: float | None = None,
    ) -> list[dict[str, object]]:
        fetch = memory_fetch_count(k, exclude)
        memory = self._memory
        if purpose == "recall":
            if memory.semantic is None:
                return []
            search = semantic_search(memory.semantic, memory.root, query, k=fetch)
        else:
            search = search_memory(
                memory.root,
                memory.search_uri,
                query,
                k=fetch,
                http_client=memory.http_client,
                semantic=memory.semantic,
            )
        async with asyncio.timeout(deadline_s):
            rows = await search
        return [row for row in rows or () if row.get("path") not in exclude][:k]

    async def memory_read(self, path: str) -> dict[str, object]:
        return await asyncio.to_thread(read_memory_note, self._memory.root, path)

    def born_chain(self, agent: UUID) -> tuple[BornAncestor, ...]:
        births = self._births
        parents = {child: facts.lineage_parent() for child, facts in births.items()}
        ancestors: list[BornAncestor] = []
        for depth, ancestor in enumerate(ancestor_path(agent, parents), start=1):
            alias = self._routing.alias_for(ancestor)
            if alias is None:
                continue
            facts = births.get(ancestor)
            ancestors.append(
                BornAncestor(
                    agent_id=alias,
                    label=None if facts is None else facts.label,
                    machine=self._local_node if ancestor in self._provider_roster else None,
                    depth=depth,
                )
            )
        return tuple(ancestors)
