# meiva:note
# Peer operations on `HostCapabilityService`: the `PeerAccess` port the bridge hands the service
# and the helpers that resolve a peer row, read its status or last message on demand, snapshot the
# cluster's hosts, and run the external-MCP message/spawn/interrupt effects. The helpers keep the
# bridge's aliases, local-agent database and peer calls in one place; the service never imports
# the `/mcp` bridge.
# meiva:link mmhr/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Protocol, TypedDict
from uuid import UUID

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.harness.values import (
    AgentRunStatus,
    AttachedRunStatus,
    agent_liveness_from_attached,
)
from base.api_contracts.host.agents.agent_roster import AgentDirectoryRow, RosterAgent
from base.api_contracts.host.capabilities.agent.peer_capability import (
    InterruptAgentResult,
    SpawnAgentQuery,
    SpawnAgentResult,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.peers import (
    AgentInterruptResult,
    AgentLastMessageRead,
    AgentStatusRead,
    HostAgentCall,
    HostAgentResult,
    InterruptAgent,
    ReadAgentLastMessage,
    ReadAgentStatus,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import SpawnAgent
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.agent.agent_liveness import AgentLivenessState
from base.api_contracts.runtime.agent.identity import try_parse_agent_alias
from mmhr.agent_host.invocation.agent_message_delivery import AgentHome
from mmhr.agent_host.invocation.external.host_projection_reads import (
    LatestReplyReader,
)
from mmhr.agent_host.invocation.host_local import HostLocalWrites
from mmhr.agent_host.invocation.host_runtime.user_views.agent_call_contracts import (
    InterruptResult,
    StatusResult,
)
from mmhr.agent_host.invocation.host_runtime.user_views.agent_calls import (
    ReadLiveness,
    read_local_status,
)
from mmhr.agent_host.invocation.host_runtime.user_views.agent_directory import (
    DirectoryUnavailableError,
    ReadPeerDirectory,
    SilentHostsError,
)
from mmhr.agent_host.invocation.host_runtime.user_views.status_contracts import (
    HostStatusAck,
)
from mmhr.agent_host.invocation.host_runtime.user_views.turn_calls import (
    NODE_CALLER,
    TurnCancelPort,
)
from mmhr.domain.inbox.host_write import (
    EXTERNAL_MCP_PRINCIPAL,
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    PrincipalNotAuthorizedError,
)
from mmhr.host.net.read_snapshot import PeerRead

from .callers import AgentCaller, ExternalCaller

_log = logging.getLogger(__name__)


class UnknownAgentError(LookupError):
    """A target alias does not resolve to one agent of the cluster."""


def agent_reference(value: int | str) -> int | UUID | None:
    """The alias or UUID `value` spells, or None."""
    alias = try_parse_agent_alias(value)
    if alias is not None:
        return alias
    try:
        return UUID(str(value))
    except ValueError:
        return None


def _runs_here(peer: PeerAccess, agent: UUID) -> bool:
    hosted = peer.writes.read_hosted((agent,)).get(agent)
    return hosted is not None and hosted.active


async def _require_still_named(
    target: int | str | UUID,
    known: UUID,
    resolve_target: Callable[[int | str], UUID | None],
) -> None:
    """For a number this Host knows, whose Agent no Host has: it names nothing once this
    Host forgot it too."""
    if await asyncio.to_thread(resolve_target, str(known)) is None:
        raise UnknownAgentError(f"Unknown agent: {target}")


async def _find_in_directory(
    target: int | str | UUID,
    known: UUID | None,
    reference: int | UUID,
    peer: PeerAccess,
    resolve_target: Callable[[int | str], UUID | None],
) -> tuple[UUID, RosterAgent | None, tuple[str, ...]]:
    directory = peer.directory
    found = None
    if directory is not None:
        try:
            found = await directory.find(known or reference)
        except SilentHostsError as error:
            if known is None:
                raise
            return known, None, error.hosts
    if found is None:
        if known is None:
            raise UnknownAgentError(f"Unknown agent: {target}")
        await _require_still_named(target, known, resolve_target)
        return known, None, ()
    return found.agent, found, ()


async def find_agent(
    target: int | str | UUID,
    *,
    peer: PeerAccess,
    resolve_target: Callable[[int | str], UUID | None],
) -> tuple[UUID, RosterAgent | None, tuple[str, ...]]:
    """The Agent `target` names, the row of the peer that hosts it, and the silent peers.

    Peers are asked only about an Agent this Host does not run. A number this Host knows
    still names its Agent while that Agent's peer is unavailable.
    """
    value = str(target) if isinstance(target, UUID) else target
    known = await asyncio.to_thread(resolve_target, value)
    if known is not None and (not isinstance(value, int) and not value.isdecimal()):
        return known, None, ()
    if known is not None and await asyncio.to_thread(_runs_here, peer, known):
        return known, None, ()
    reference = agent_reference(value)
    if reference is None:
        raise UnknownAgentError(f"Unknown agent: {target}")
    return await _find_in_directory(target, known, reference, peer, resolve_target)


async def peer_details(
    target: int | str | UUID,
    *,
    peer: PeerAccess,
    resolve_target: Callable[[int | str], UUID | None],
    local_node: str,
    provider_roster: Mapping[UUID, Harness],
    local_row: Callable[[UUID], AgentDirectoryRow],
) -> tuple[UUID, AgentDirectoryRow, str]:
    agent, found, unavailable = await find_agent(target, peer=peer, resolve_target=resolve_target)
    if found is None:
        if unavailable and agent not in provider_roster:
            raise DirectoryUnavailableError(f"Unavailable hosts: {', '.join(unavailable)}")
        return agent, await asyncio.to_thread(local_row, agent), local_node
    return (
        found.agent,
        AgentDirectoryRow(uuid=str(found.agent), alias=found.alias, label=found.label),
        found.node,
    )


async def message_target(
    target: int | str | UUID,
    *,
    peer: PeerAccess,
    resolve_target: Callable[[int | str], UUID | None],
) -> tuple[UUID, AgentHome | None]:
    """The Agent `target` names, and its Host when finding the Agent already found that."""
    if isinstance(target, UUID):
        return target, None
    if isinstance(target, str):
        with suppress(ValueError):
            return UUID(target), None
    agent, found, _ = await find_agent(target, peer=peer, resolve_target=resolve_target)
    return agent, None if found is None else AgentHome(found.node)


def _resolve_fork_spawner(caller: AgentCaller | ExternalCaller) -> UUID:
    if isinstance(caller, AgentCaller):
        return caller.agent
    if caller.caller is None:
        raise PermissionError("An external fork requires a verified caller")
    return UUID(caller.caller)


async def _forward_remote_fork(
    peer: PeerAccess,
    spawner: UUID,
    source_host: str,
    found: RosterAgent,
    harness: Harness | None,
    model: str | None,
    forwarded: SpawnAgent,
    caller: AgentCaller | ExternalCaller,
) -> tuple[UUID, int | None, Harness, str, str]:
    calls = peer.calls
    if calls is None:
        raise NotCurrentHostError("Remote fork requires peer agent calls on this host")
    if isinstance(caller, AgentCaller):
        child, alias = await calls.spawn_remote(spawner, source_host, forwarded)
    else:
        child, alias = await calls.spawn_remote_external(spawner, source_host, forwarded)
    return child, alias, harness or Harness(found.harness), model or "inherited", source_host


async def _fork_agent_request(
    *,
    peer: PeerAccess,
    local_node: str,
    resolve_target: Callable[[int | str], UUID | None],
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
    births = peer.births
    if births is None:
        raise PrincipalNotAuthorizedError("Managed birth is not configured on this host")
    source_agent, found, _unavailable = await find_agent(
        fork_from, peer=peer, resolve_target=resolve_target
    )
    source_host = local_node if found is None else found.node
    if machine is not None:
        requested_host = await asyncio.to_thread(births.resolve_host, machine)
        if requested_host != source_host:
            raise ValueError(
                f"Fork must run on the source agent's host {source_host!r}, not {requested_host!r}"
            )
    spawner = _resolve_fork_spawner(caller)
    if found is None:
        fork_agent = peer.fork_agent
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
        return child, alias, used_harness, used_model, local_node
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
    return await _forward_remote_fork(
        peer, spawner, source_host, found, harness, model, forwarded, caller
    )


async def spawn_peer_agent(
    request: SpawnAgent | SpawnAgentQuery,
    caller: AgentCaller | ExternalCaller,
    *,
    peer: PeerAccess,
    local_node: str,
    provider_roster: Mapping[UUID, Harness],
    resolve_target: Callable[[int | str], UUID | None],
) -> tuple[UUID, int | None] | SpawnAgentResult:
    if isinstance(caller, AgentCaller):
        if not isinstance(request, SpawnAgent):
            raise TypeError(f"Agent spawn request is not SpawnAgent: {type(request).__name__}")
        if request.fork_from is not None:
            child, alias, _, _, _ = await _fork_agent_request(
                peer=peer,
                local_node=local_node,
                resolve_target=resolve_target,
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
        births = peer.births
        if births is None:
            raise PrincipalNotAuthorizedError("Managed birth is not configured on this host")
        target_host = await asyncio.to_thread(births.resolve_host, request.machine)
        if target_host == local_node:
            return await births.create_child(caller.agent, request)
        calls = peer.calls
        if calls is None:
            raise NotCurrentHostError("Remote spawn requires peer agent calls on this host")

        def authorize_local() -> SpawnAgent:
            return births.authorize_remote_spawn(caller.agent, request)

        admitted = await asyncio.to_thread(authorize_local)
        return await calls.spawn_remote(caller.agent, target_host, admitted)
    if not isinstance(request, SpawnAgentQuery):
        raise TypeError(f"External spawn request is not SpawnAgentQuery: {type(request).__name__}")
    if caller.caller is None:
        raise PermissionError("An external spawn requires a verified caller")
    if request.fork_from is not None:
        child, alias, used_harness, used_model, host = await _fork_agent_request(
            peer=peer,
            local_node=local_node,
            resolve_target=resolve_target,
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
    births = peer.births
    if births is None:
        raise RuntimeError("Agent spawning is not configured on this host")
    return await spawn_external_agent(
        births=births,
        params=request.model_dump(mode="python", exclude={"caller"}),
        spawner_uuid=UUID(caller.caller),
        local_node=local_node,
        provider_roster=provider_roster,
        agent_calls=peer.calls,
    )


async def interrupt_peer_agent(
    target: int | str | UUID,
    caller: AgentCaller | ExternalCaller,
    *,
    message: str | None,
    operation_key: str | None,
    peer: PeerAccess,
    local_node: str,
    resolve_target: Callable[[int | str], UUID | None],
    details: Callable[[int | str | UUID], Awaitable[tuple[UUID, AgentDirectoryRow, str]]],
) -> bool | InterruptAgentResult:
    if isinstance(caller, AgentCaller):
        if isinstance(target, UUID):
            resolved = target
        elif isinstance(target, str):
            try:
                resolved = UUID(target)
            except ValueError:
                resolved = (await find_agent(target, peer=peer, resolve_target=resolve_target))[0]
        else:
            resolved = (await find_agent(target, peer=peer, resolve_target=resolve_target))[0]
        calls = peer.calls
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
    resolved, row, host = await details(target)
    result = await interrupt_external_agent(
        turns=peer.turns,
        cluster_uuid=resolved,
        host_node=host,
        local_node=local_node,
        allocate_op_key=lambda: spawn_op_key(peer.allocate_uuid, "ext-int"),
        agent_calls=peer.calls,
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


class PeerCalls(Protocol):
    async def call(
        self,
        source: UUID | None,
        target: UUID,
        request: HostAgentCall,
    ) -> HostAgentResult: ...

    async def interrupt_target(
        self,
        source: UUID | None,
        target: UUID,
        message: str | None,
        operation_key: str | None,
    ) -> InterruptResult: ...

    async def spawn_remote(
        self,
        source: UUID,
        target_host: str,
        request: SpawnAgent,
    ) -> tuple[UUID, int | None]: ...

    async def spawn_remote_external(
        self, spawner: UUID, target_host: str, request: SpawnAgent
    ) -> tuple[UUID, int | None]: ...


class PeerBirths(Protocol):
    def resolve_host(self, target: str | None) -> str: ...

    async def create_child(self, parent: UUID, request: SpawnAgent) -> tuple[UUID, int | None]: ...

    def with_harness(self, parent: UUID, request: SpawnAgent) -> SpawnAgent: ...

    def authorize_remote_spawn(self, parent: UUID, request: SpawnAgent) -> SpawnAgent: ...

    async def create_external_child(
        self, request: SpawnAgent, *, spawner: UUID
    ) -> tuple[UUID, int | None]: ...


class PeerDelivery(Protocol):
    async def send(
        self,
        source: UUID,
        target: UUID,
        operation_key: OperationKey,
        content: str,
        *,
        kind: InboxKind,
        payload_json: str | None = None,
        delivery: InboxDelivery | None = None,
        home: AgentHome | None = None,
    ) -> object: ...


class PeerStatusReader(Protocol):
    async def observations(self, nodes: frozenset[str]) -> PeerRead[HostStatusAck]: ...


class HostSnapshot(TypedDict):
    name: str
    status: str
    local: bool
    harnesses: list[str]


class PeerForkAgent(Protocol):
    async def __call__(
        self,
        *,
        source_agent: UUID,
        label: str | None,
        prompt: str | None,
        machine: str | None,
        harness: Harness | None,
        model: str | None,
        reasoning_effort: str | None,
        display_to_user: bool,
        parent: UUID | None,
        prompt_kind: InboxKind,
        prompt_principal: str,
    ) -> tuple[UUID, int | None, Harness, str]: ...


@dataclass(frozen=True, slots=True)
class PeerAccess:
    writes: HostLocalWrites
    turns: TurnCancelPort
    latest_reply: LatestReplyReader
    births: PeerBirths | None
    delivery: PeerDelivery | None
    calls: PeerCalls | None
    read_running: Callable[[UUID], str | None]
    read_attached: Callable[[UUID], Awaitable[AttachedRunStatus | None]]
    peer_status: PeerStatusReader | None
    available_harnesses: tuple[str, ...]
    allocate_uuid: Callable[[], UUID]
    directory: ReadPeerDirectory | None = None
    read_liveness: ReadLiveness | None = None
    last_contact: Callable[[UUID], datetime | None] | None = None
    fork_agent: PeerForkAgent | None = None


@dataclass(frozen=True, slots=True)
class PeerStatusSnapshot:
    status: AgentRunStatus
    working: bool
    active: bool
    liveness: AgentLivenessState
    last_seen_at: datetime | None = None
    unavailable_hosts: tuple[str, ...] = ()


def spawn_op_key(allocate_uuid: Callable[[], UUID], prefix: str) -> str:
    return f"{prefix}:{allocate_uuid()}"


def peer_row(
    target: UUID,
    *,
    local_agents: Collection[UUID],
    labels: Callable[[Sequence[UUID]], Mapping[UUID, str | None]],
    alias_for: Callable[[UUID], int | None],
) -> AgentDirectoryRow:
    uuid = str(target)
    alias = alias_for(target)
    if target in local_agents:
        return AgentDirectoryRow(uuid=uuid, alias=alias, label=labels((target,))[target])
    return AgentDirectoryRow(uuid=uuid, alias=alias, label=None)


def _snapshot_from_agent_status(res: AgentStatusRead | StatusResult) -> PeerStatusSnapshot:
    if res.working is not None and res.active is not None and res.liveness is not None:
        return PeerStatusSnapshot(
            res.status,
            working=res.working,
            active=res.active,
            liveness=res.liveness,
            last_seen_at=res.last_seen_at,
            unavailable_hosts=res.unavailable_hosts,
        )
    working = res.status == "running"
    attached_state: AttachedRunStatus = (
        "unavailable" if res.status == "unavailable" else ("running" if working else "idle")
    )
    liveness = agent_liveness_from_attached(attached_state, working=working)
    return PeerStatusSnapshot(res.status, working=working, active=working, liveness=liveness)


async def read_peer_liveness(
    *,
    cluster_uuid: UUID,
    host_node: str | None,
    local_node: str,
    read_running: Callable[[UUID], str | None],
    read_attached: Callable[[UUID], Awaitable[AttachedRunStatus | None]] | None = None,
    read_liveness: ReadLiveness | None = None,
    last_contact: Callable[[UUID], datetime | None] | None = None,
    agent_calls: PeerCalls | None,
    source: UUID | None = None,
) -> PeerStatusSnapshot:
    if host_node == local_node or host_node is None:

        async def running() -> bool:
            return (await asyncio.to_thread(read_running, cluster_uuid)) is not None

        local = await read_local_status(
            cluster_uuid,
            read_attached=read_attached,
            read_running=running,
            read_liveness=read_liveness,
            last_contact=last_contact,
        )
        return _snapshot_from_agent_status(local)
    if agent_calls is None:
        return PeerStatusSnapshot(
            "unavailable", working=False, active=False, liveness="unavailable"
        )
    try:
        res = await agent_calls.call(source, cluster_uuid, ReadAgentStatus(target=cluster_uuid))
    except PermissionError:
        raise
    except (OSError, ValueError, NotCurrentHostError) as error:
        _log.debug("Remote Agent status unavailable (%s)", type(error).__name__)
        return PeerStatusSnapshot(
            "unavailable", working=False, active=False, liveness="unavailable"
        )
    if isinstance(res, AgentStatusRead):
        return _snapshot_from_agent_status(res)
    return PeerStatusSnapshot("unavailable", working=False, active=False, liveness="unavailable")


async def read_peer_message(
    *,
    cluster_uuid: UUID,
    host_node: Callable[[], str | None],
    local_node: str,
    latest_reply: LatestReplyReader,
    agent_calls: PeerCalls | None,
    source: UUID | None = None,
) -> str | None:
    try:
        local_reply = await latest_reply(cluster_uuid)
    except NotCurrentHostError:
        local_reply = None
    else:
        return local_reply
    peer_host = await asyncio.to_thread(host_node)
    if peer_host == local_node or peer_host is None:
        return None
    if agent_calls is not None:
        res = await agent_calls.call(
            source,
            cluster_uuid,
            ReadAgentLastMessage(target=cluster_uuid),
        )
        if isinstance(res, AgentLastMessageRead):
            return res.text
    raise RuntimeError(
        f"Cannot read remote last message on {peer_host}: peer agent calls unavailable"
    )


async def list_machines_snapshot(
    *,
    writes: HostLocalWrites,
    local_node: str,
    available_harnesses: tuple[str, ...],
    peer_status: PeerStatusReader | None,
) -> list[HostSnapshot]:
    nodes = writes.node.known_hosts - {local_node}
    peers = {} if peer_status is None else (await peer_status.observations(nodes)).replies
    return [
        HostSnapshot(
            name=node,
            status="online" if node == local_node or node in peers else "offline",
            local=node == local_node,
            harnesses=list(
                available_harnesses
                if node == local_node
                else peers[node].harnesses
                if node in peers
                else ()
            ),
        )
        for node in sorted(writes.node.known_hosts | {local_node})
    ]


async def spawn_external_agent(
    *,
    births: PeerBirths,
    params: Mapping[str, object],
    spawner_uuid: UUID,
    local_node: str,
    provider_roster: Mapping[UUID, Harness],
    agent_calls: PeerCalls | None,
) -> SpawnAgentResult:
    raw = dict(params)
    if isinstance(raw.get("harness"), str):
        raw["harness"] = Harness(str(raw["harness"]))
    request = await asyncio.to_thread(
        births.with_harness, spawner_uuid, SpawnAgent.model_validate(raw)
    )
    target_host = births.resolve_host(request.machine)
    if request.model is None:
        raise ValueError("spawn_agent requires model when fork_from is omitted")
    if target_host == local_node:
        agent_uuid, alias = await births.create_external_child(request, spawner=spawner_uuid)
        harness = provider_roster.get(agent_uuid) or request.harness
        return SpawnAgentResult.model_validate(
            {
                "alias": alias,
                "uuid": str(agent_uuid),
                "harness": harness,
                "model": request.model,
                "machine": local_node,
            }
        )
    if agent_calls is not None:
        if request.prompt is not None:
            InboundRequest.require_content(request.prompt)
        child, alias = await agent_calls.spawn_remote_external(spawner_uuid, target_host, request)
        return SpawnAgentResult.model_validate(
            {
                "alias": alias,
                "uuid": str(child),
                "harness": request.harness,
                "model": request.model,
                "machine": target_host,
            }
        )
    raise RuntimeError(f"Remote spawn on {target_host} requires peer agent calls on this host")


async def interrupt_external_agent(
    *,
    turns: TurnCancelPort,
    cluster_uuid: UUID,
    host_node: str | None,
    local_node: str,
    allocate_op_key: Callable[[], str],
    agent_calls: PeerCalls | None,
    message: str | None,
    operation_key: str | None,
) -> InterruptResult:
    reason = message if message is not None and message.strip() else None
    if host_node == local_node or host_node is None:
        turn_id = turns.running_turn_id(cluster_uuid)
        if reason is None:
            inbox_id = turns.running_inbox(cluster_uuid)
            interrupted = turn_id is not None and await turns.request_cancel(
                cluster_uuid, turn_id=turn_id
            )
            return InterruptResult(
                interrupted=interrupted, inbox_id=inbox_id if interrupted else None
            )
        digest = sha256((operation_key or allocate_op_key()).encode()).hexdigest()
        request = InboundRequest(
            cluster_uuid,
            EXTERNAL_MCP_PRINCIPAL,
            OperationKey(f"ext-interrupt:{digest}"),
            InboxKind.PEER,
            reason,
        )
        interrupted, inbox_id = await turns.interrupt_with_reason(request, selected=turn_id)
        return InterruptResult(interrupted=interrupted, inbox_id=inbox_id)
    if agent_calls is not None:
        return await agent_calls.interrupt_target(
            NODE_CALLER, cluster_uuid, None if reason is None else reason.strip(), operation_key
        )
    raise RuntimeError(
        f"Cannot interrupt remote agent on {host_node}: peer agent calls unavailable"
    )
