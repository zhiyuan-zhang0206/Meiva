# meiva:note
# `HostCapabilityService`: the one owner of the host capabilities an agent reaches whichever
# transport it speaks. An agent the host runs calls it through the Unix-socket SDK
# (`HostSDKServer`, adapted by `sdk_routes.py`); an external agent calls it through its `/mcp`
# tools (`HostExternalMcpBridge`). It writes and manages the host's schedules, sends
# schedule-process messages, reads peer status and last messages and lists hosts on demand, sends
# messages, spawns workers and interrupts peers for both principals, searches the shared memory
# pool through the memory-search sidecar, reads vault notes and answers the ancestor layers this Host holds. The decisions are `decisions.py` and `reads.py`; this shell reads the stores and runs the
# effects with the handles a root passed in and `peer.py` holds the peer helpers and port.
# meiva:link meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import overload
from uuid import UUID

import httpx

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.ask import AskBatch
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.user_delivery import AgentStepsSnapshot, StepItemIn
from base.api_contracts.harness.arp.jsonl import CallUsage
from base.api_contracts.host.agent_roster import (
    AgentDirectoryPage,
    AgentDirectoryQuery,
    AgentDirectoryRow,
    RosterAgent,
)
from base.api_contracts.host.ancestor_wire import AncestorLayer, AncestorQuery, AncestorReply
from base.api_contracts.host.peer_capability import (
    AgentMessageRow,
    AgentStatusRow,
    InterruptAgentResult,
    SpawnAgentQuery,
    SpawnAgentResult,
)
from base.api_contracts.host.self_capability import (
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
from base.api_contracts.identity import try_parse_agent_alias
from base.api_contracts.memory_search import MemoryContextBlock, MemorySearchPurpose
from meiva.support.host_sdk import AgentInterruptResult, InterruptAgent, SpawnAgent
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import AgentHome
from meiva_meta_harness.agent_host.invocation.composer.inherited_blocks import extract_inherit_body
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    DirectoryUnavailableError,
    SilentHostsError,
)
from meiva_meta_harness.agent_host.invocation.host_schedules import HostScheduleEngine, ScheduleRow
from meiva_meta_harness.agent_host.invocation.hosted.rows import RegisteredAgent, read_registered
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    PrincipalNotAuthorizedError,
)

from ..config import AgentConfig
from ..user_views.agent_label import ReadRosterFacts, RosterFacts
from ..user_views.lineage import effective_parents
from .callers import AgentCaller, CapabilityRouting, ExternalCaller, ScheduleProcessCaller
from .decisions import ScheduleSpec, schedule_target
from .directory import collect_agents_page
from .lifecycle_capability import LifecycleAccess, LifecycleCapability, LifecycleOperations
from .memory import DEFAULT_SEARCH_TIMEOUT_S, SemanticMemory, read_memory_note, search_memory
from .peer import (
    HostSnapshot,
    PeerAccess,
    interrupt_external_agent,
    peer_row,
    spawn_external_agent,
    spawn_op_key,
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
from .schedule_rows import new_schedule, schedule_wire
from .self_capability import SelfAccess, SelfCapability
from .user.capability import (
    UserAccess,
    UserCapability,
    UserOperations,
)

_log = logging.getLogger(__name__)


# meiva:note
# The body of one ancestor's `memory/INHERIT.md`: frontmatter stripped, at most one character
# over `max_body_chars` so the reader can see it was clipped; None when there is no file.
def _inherit_body(path: Path, *, max_body_chars: int) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        _log.warning("[standing-context] unreadable memory file %s: %s", path, exc)
        return None
    body = extract_inherit_body(text)
    return body[: max_body_chars + 1] if body else None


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
    cluster_token: str | None = field(default=None, repr=False)
    timeout_s: float = DEFAULT_SEARCH_TIMEOUT_S


def _agent_reference(value: int | str) -> int | UUID | None:
    """The alias or UUID `value` spells, or None."""
    alias = try_parse_agent_alias(value)
    if alias is not None:
        return alias
    try:
        return UUID(str(value))
    except ValueError:
        return None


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

    # meiva:note
    # An agent's schedule is stored in its own `agent.db`. It delivers a message from the agent, or
    # runs a script as the agent, which only an SDK caller on this host can ask for.
    # A caller with no `agent.db` (an `/mcp` or `/mcp/local` identity) creates a host schedule,
    # which delivers as `machine-schedule:<node>` to a local or remote agent; only `/mcp/local`
    # passes `allow_script=True` so remote OAuth clients on `/mcp` can never submit code.
    async def create_schedule(
        self,
        spec: ScheduleSpec,
        *,
        creator: UUID | None,
        external: str | None = None,
        allow_script: bool = False,
    ) -> dict[str, object]:
        if spec.script is not None and creator is None and not allow_script:
            raise ValueError("only an agent of this host or /mcp/local creates a script schedule")
        target = (
            await self.resolve_agent(schedule_target(spec, creator))
            if spec.script is None or spec.target is not None
            else None
        )

        def run() -> dict[str, object]:
            created_by = (
                f"agent:{creator}"
                if creator is not None
                else None
                if external is None
                else f"external:{external}"
            )
            new = new_schedule(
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

    async def _read_directory(self) -> tuple[tuple[RosterAgent, ...], tuple[str, ...]]:
        directory = self._peer.directory
        if directory is None:
            return (), ()
        snapshot = await directory.snapshot()
        return (
            tuple(row for reply in snapshot.replies.values() for row in reply.agents),
            snapshot.unavailable_hosts,
        )

    async def _find(
        self, target: int | str | UUID
    ) -> tuple[UUID, RosterAgent | None, tuple[str, ...]]:
        """The Agent `target` names, the row of the peer that hosts it, and the silent peers.

        Peers are asked only about an Agent this Host does not run. A number this Host knows
        still names its Agent while that Agent's peer is unavailable.
        """
        value = str(target) if isinstance(target, UUID) else target
        known = await asyncio.to_thread(self._routing.resolve_target, value)
        if known is not None and (not isinstance(value, int) and not value.isdecimal()):
            return known, None, ()
        if known is not None and await asyncio.to_thread(self._runs_here, known):
            return known, None, ()
        reference = _agent_reference(value)
        if reference is None:
            raise UnknownAgentError(f"Unknown agent: {target}")
        directory = self._peer.directory
        peer = None
        if directory is not None:
            try:
                peer = await directory.find(known or reference)
            except SilentHostsError as error:
                if known is None:
                    raise
                return known, None, error.hosts
        if peer is None:
            if known is None:
                raise UnknownAgentError(f"Unknown agent: {target}")
            await self._require_still_named(target, known)
            return known, None, ()
        return peer.agent, peer, ()

    def _runs_here(self, agent: UUID) -> bool:
        hosted = self._peer.writes.read_hosted((agent,)).get(agent)
        return hosted is not None and hosted.active

    async def _require_still_named(self, target: int | str | UUID, known: UUID) -> None:
        """For a number this Host knows, whose Agent no Host has: it names nothing once this
        Host forgot it too."""
        if await asyncio.to_thread(self._routing.resolve_target, str(known)) is None:
            raise UnknownAgentError(f"Unknown agent: {target}")

    async def _peer_details(self, target: int | str | UUID) -> tuple[UUID, AgentDirectoryRow, str]:
        agent, peer, unavailable = await self._find(target)
        if peer is None:
            if unavailable and agent not in self._provider_roster:
                raise DirectoryUnavailableError(f"Unavailable hosts: {', '.join(unavailable)}")
            return agent, await asyncio.to_thread(self._local_row, agent), self._local_node
        return (
            peer.agent,
            AgentDirectoryRow(uuid=str(peer.agent), alias=peer.alias, label=peer.label),
            peer.node,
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
        return (await self._find(target))[0]

    async def _agent_peer_target(self, target: int | str | UUID) -> UUID:
        if isinstance(target, UUID):
            return target
        if isinstance(target, str):
            with suppress(ValueError):
                return UUID(target)
        return await self.resolve_agent(target)

    async def _message_target(self, target: int | str | UUID) -> tuple[UUID, AgentHome | None]:
        """The Agent `target` names, and its Host when finding the Agent already found that."""
        if isinstance(target, UUID):
            return target, None
        if isinstance(target, str):
            with suppress(ValueError):
                return UUID(target), None
        agent, peer, _ = await self._find(target)
        return agent, None if peer is None else AgentHome(peer.node)

    def _peer_source(self, caller: AgentCaller | ExternalCaller) -> UUID | None:
        return caller.agent if isinstance(caller, AgentCaller) else None

    async def read_peer_status(
        self, target: int | str | UUID, caller: AgentCaller | ExternalCaller
    ) -> AgentStatusRow:
        resolved, row, peer_host = await self._peer_details(target)
        source = self._peer_source(caller)
        snapshot = await read_cluster_liveness(
            cluster_uuid=resolved,
            host_node=peer_host,
            local_node=self._local_node,
            read_running=self._peer.read_running,
            read_attached=self._peer.read_attached,
            read_liveness=self._peer.read_liveness,
            last_contact=self._peer.last_contact,
            agent_calls=self._peer.calls,
            source=source,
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
        source = self._peer_source(caller)
        message = await read_cluster_last_message(
            cluster_uuid=resolved,
            host_node=lambda: peer_host,
            local_node=self._local_node,
            latest_reply=self._peer.latest_reply,
            agent_calls=self._peer.calls,
            source=source,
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
        resolved, home = await self._message_target(target)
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

    # meiva:note
    # An SDK agent spawns a child on this host, or asks the target node through `spawn_remote`
    # after the local authorization. An external MCP caller must
    # carry a verified identity; the child records the external spawner. The alias is None until
    # the child has claimed one.
    @overload
    async def spawn_agent(
        self, request: SpawnAgent, caller: AgentCaller
    ) -> tuple[UUID, int | None]: ...

    @overload
    async def spawn_agent(
        self, request: SpawnAgentQuery, caller: ExternalCaller
    ) -> SpawnAgentResult: ...

    @staticmethod
    def _resolve_fork_spawner(caller: AgentCaller | ExternalCaller) -> UUID:
        if isinstance(caller, AgentCaller):
            return caller.agent
        if caller.caller is None:
            raise PermissionError("An external fork requires a verified caller")
        return UUID(caller.caller)

    async def _fork_agent_request(
        self,
        *,
        fork_from: int | str | UUID,
        label: str | None,
        prompt: str | None,
        machine: str | None,
        harness: Harness | None,
        model: str | None,
        reasoning_effort: str | None,
        display_to_user: bool,
        caller: AgentCaller | ExternalCaller,
    ) -> tuple[UUID, int | None, Harness, str, str]:
        births = self._peer.births
        if births is None:
            raise PrincipalNotAuthorizedError("Managed birth is not configured on this host")
        source_agent, peer, _unavailable = await self._find(fork_from)
        source_host = self._local_node if peer is None else peer.node
        if machine is not None:
            requested_host = await asyncio.to_thread(births.resolve_host, machine)
            if requested_host != source_host:
                raise ValueError(
                    f"Fork must run on the source agent's host {source_host!r}, not {requested_host!r}"
                )
        spawner = self._resolve_fork_spawner(caller)
        if peer is None:
            fork_agent = self._peer.fork_agent
            if fork_agent is None:
                raise RuntimeError("Agent fork is not configured on this host")
            child, alias, used_harness, used_model = await fork_agent(
                source_agent=source_agent,
                label=label,
                prompt=prompt,
                machine=source_host,
                harness=harness,
                model=model,
                reasoning_effort=reasoning_effort,
                display_to_user=display_to_user,
                parent=spawner,
                prompt_kind=InboxKind.PEER,
                prompt_principal=f"agent:{spawner}",
            )
            return child, alias, used_harness, used_model, self._local_node
        if prompt is not None:
            InboundRequest.require_content(prompt)
        forwarded = SpawnAgent(
            prompt=prompt,
            label=label,
            harness=harness,
            model=model,
            reasoning_effort=reasoning_effort,
            machine=source_host,
            display_to_user=display_to_user,
            fork_from=source_agent,
        )
        return await self._forward_remote_fork(
            spawner, source_host, peer, harness, model, forwarded, caller
        )

    async def _forward_remote_fork(
        self,
        spawner: UUID,
        source_host: str,
        peer: RosterAgent,
        harness: Harness | None,
        model: str | None,
        forwarded: SpawnAgent,
        caller: AgentCaller | ExternalCaller,
    ) -> tuple[UUID, int | None, Harness, str, str]:
        calls = self._peer.calls
        if calls is None:
            raise NotCurrentHostError("Remote fork requires peer agent calls on this host")
        if isinstance(caller, AgentCaller):
            child, alias = await calls.spawn_remote(spawner, source_host, forwarded)
        else:
            child, alias = await calls.spawn_remote_external(spawner, source_host, forwarded)
        return child, alias, harness or Harness(peer.harness), model or "inherited", source_host

    async def spawn_agent(
        self, request: SpawnAgent | SpawnAgentQuery, caller: AgentCaller | ExternalCaller
    ) -> tuple[UUID, int | None] | SpawnAgentResult:
        if isinstance(caller, AgentCaller):
            if not isinstance(request, SpawnAgent):
                raise TypeError(f"Agent spawn request is not SpawnAgent: {type(request).__name__}")
            if request.fork_from is not None:
                child, alias, _, _, _ = await self._fork_agent_request(
                    fork_from=request.fork_from,
                    label=request.label,
                    prompt=request.prompt,
                    machine=request.machine,
                    harness=request.harness,
                    model=request.model,
                    reasoning_effort=request.reasoning_effort,
                    display_to_user=request.display_to_user,
                    caller=caller,
                )
                return child, alias
            births = self._peer.births
            if births is None:
                raise PrincipalNotAuthorizedError("Managed birth is not configured on this host")
            target_host = await asyncio.to_thread(births.resolve_host, request.machine)
            if target_host == self._local_node:
                return await births.create_child(caller.agent, request)
            calls = self._peer.calls
            if calls is None:
                raise NotCurrentHostError("Remote spawn requires peer agent calls on this host")

            def authorize_local() -> SpawnAgent:
                return births.authorize_remote_spawn(caller.agent, request)

            admitted = await asyncio.to_thread(authorize_local)
            return await calls.spawn_remote(caller.agent, target_host, admitted)
        if not isinstance(request, SpawnAgentQuery):
            raise TypeError(
                f"External spawn request is not SpawnAgentQuery: {type(request).__name__}"
            )
        if caller.caller is None:
            raise PermissionError("An external spawn requires a verified caller")
        if request.fork_from is not None:
            child, alias, used_harness, used_model, host = await self._fork_agent_request(
                fork_from=request.fork_from,
                label=request.label,
                prompt=request.prompt,
                machine=request.machine,
                harness=request.harness,
                model=request.model,
                reasoning_effort=request.reasoning_effort,
                display_to_user=request.display_to_user,
                caller=caller,
            )
            return SpawnAgentResult.model_validate(
                {
                    "alias": alias,
                    "uuid": str(child),
                    "harness": used_harness,
                    "model": used_model,
                    "machine": host,
                }
            )
        births = self._peer.births
        if births is None:
            raise RuntimeError("Agent spawning is not configured on this host")
        return await spawn_external_agent(
            births=births,
            params=request.model_dump(mode="python", exclude={"caller"}),
            spawner_uuid=UUID(caller.caller),
            local_node=self._local_node,
            provider_roster=self._provider_roster,
            agent_calls=self._peer.calls,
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
            resolved = await self._agent_peer_target(target)
            calls = self._peer.calls
            if calls is None:
                raise NotCurrentHostError("Agent interruption requires peer agent calls")
            if message is None:
                raise ValueError("An agent interrupt requires a non-empty message")
            result = await calls.call(
                caller.agent,
                resolved,
                InterruptAgent(target=resolved, message=message, operation_key=operation_key),
            )
            if not isinstance(result, AgentInterruptResult):
                raise TypeError("Agent interruption returned another result")
            return result.interrupted
        resolved, row, peer_host = await self._peer_details(target)
        result = await interrupt_external_agent(
            turns=self._peer.turns,
            cluster_uuid=resolved,
            host_node=peer_host,
            local_node=self._local_node,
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
                "interrupted": result.interrupted,
                "inbox_id": result.inbox_id,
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
    # A schedule process sends as `machine-schedule:<node>` through the host's schedule sink,
    # keyed by the operation key its client chose, so a repeated send delivers once. The script of
    # an agent's schedule sends as its owner, under a key that names the schedule.
    async def send_from_schedule(
        self,
        target: int | UUID,
        content: str,
        operation_key: str,
        caller: ScheduleProcessCaller,
    ) -> None:
        resolved = await self.resolve_agent(target)

        def run() -> None:
            if caller.owner is not None:
                key = f"{caller.run_key}:{operation_key}"
                self._engine.sink.from_agent(caller.owner, resolved, key, content)
                return
            send = self._send_schedule_message
            if send is None:
                raise NotCurrentHostError("This host cannot deliver schedule messages")
            send(resolved, f"schedule-sdk:{operation_key}", content)

        await asyncio.to_thread(run)

    # meiva:note
    # Two-stage search against the shared memory-search service: Stage 1 embeds the query and
    # retrieves fresh unique candidates (`POST /v1/search_text`);
    # Stage 2 reranks with `gemini-decision-2` (`POST /v1/rerank`).
    # `deadline_s` bounds the whole two-stage pass. Timeouts, unreachability, and errors skip
    # cleanly and return `[]` with no cosine or keyword fallback.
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
        memory = self._memory
        search = search_memory(
            memory.root,
            memory.search_uri,
            query,
            k=k,
            purpose=purpose,
            exclude=exclude,
            context_blocks=context_blocks,
            http_client=memory.http_client,
            semantic=memory.semantic,
            cluster_token=memory.cluster_token,
            timeout_s=memory.timeout_s,
        )
        try:
            async with asyncio.timeout(deadline_s):
                rows = await search
        except TimeoutError:
            _log.warning(
                "memory_search skipped (reason=deadline_timeout)",
                extra={"event": "memory_search_skipped", "reason": "deadline_timeout"},
            )
            return []
        return [row for row in rows if row.get("path") not in exclude][:k]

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
            else _inherit_body(path, max_body_chars=max_body_chars),
        )
