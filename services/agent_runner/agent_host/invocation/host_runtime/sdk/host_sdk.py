import asyncio
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from sqlite3 import Connection, Error
from typing import Protocol
from uuid import UUID

import psutil

from base.agents.inbox.host_write import (
    AgentFrozenError,
    NotCurrentHostError,
    OperationKey,
    OperationKeyConflictError,
    PrincipalNotAuthorizedError,
)
from base.agents.incarnation.host_capability_wire import HostCapabilityCall
from base.agents.incarnation.host_sdk import (
    HOST_SDK_FRAME_LIMIT,
    HOST_SDK_READ_LIMIT,
    HOST_SDK_REQUEST,
    AgentDirectoryRead,
    AgentLastMessageRead,
    AgentStatusRead,
    AllocateShellSession,
    AskUser,
    BackgroundShellCompleted,
    CallerIdentity,
    CloseUserQuestion,
    CompleteBackgroundShell,
    HostAgentCall,
    HostSDKRefusal,
    HostSDKResult,
    HostShellCall,
    IdentifyCaller,
    InterruptAgent,
    ListShellSessions,
    QuestionClosed,
    QuestionsAsked,
    ReadAgentDirectory,
    ReadAgentLastMessage,
    ReadAgentStatus,
    ReadScheduleDetails,
    ReadScheduleDirectory,
    ReadWorkspace,
    ReleaseShellSession,
    RenewShellSession,
    ReservedScheduleCall,
    ReserveScheduleCall,
    SendAccepted,
    SendFromSchedule,
    SendToAgent,
    SetSteps,
    ShellSessionReleased,
    SpawnAccepted,
    SpawnAgent,
    StepsUpdatedResult,
    WorkspaceRead,
)
from base.cluster.authority.peer_contract.agent_numbers import AgentNumberConflictError
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.trust import body_digest, canonical_json
from base.host.boundary.untyped import object_of
from base.native_process.ownership import OwnedProcess
from base.native_process.root_control.client import RootClientError, UnixPeerSocket, peer_pid
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_schedules.store import format_instant
from services.agent_runner.agent_host.invocation.host_turn_types import HostTurnInput
from services.agent_runner.agent_host.invocation.provider.agy_mcp_workspace import (
    read_pinned_workspace_file,
    workspace_read_scopes,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    HostHarnessConfig,
)
from services.agent_runner.agent_host.invocation.provider.sdk_tools import HostToolLaunch

from ..birth import ManagedBirthService
from ..capabilities import sdk_routes
from ..interactions.external_mcp_bridge import HostExternalMcpBridge
from ..interactions.host_shells import HostShells, ShellExpiredError, ShellNotFoundError
from ..interactions.questions import HostQuestions
from ..interactions.sdk_contracts import (
    LaunchSession,
    ScheduleClusterDirectory,
    ScheduleProcess,
    UnverifiedCallerError,
    WorkspaceReadPermit,
    sdk_allowed,
)
from ..interactions.steps import HostSteps
from ..peer.agent_calls import AgentPeerCalls

_REQUEST_TIMEOUT = 3.0
_SHELL_REQUESTS = (
    AllocateShellSession,
    RenewShellSession,
    ReleaseShellSession,
    ListShellSessions,
    CompleteBackgroundShell,
)


class ScheduleSlots(Protocol):
    def running_slot(self, pid: int) -> tuple[int, datetime] | None: ...


# Delivers a message to a local agent as `machine-schedule:<node>`: target, operation key, content.
type NodeSend = Callable[[UUID, str, str], None]


def _can_identify(disabled: tuple[str, ...]) -> bool:
    return all(sdk_allowed(disabled, name) for name in ("self.AGENT_ID", "self.AGENT_UUID"))


_DispatchRequest = (
    IdentifyCaller
    | ReserveScheduleCall
    | SendFromSchedule
    | SendToAgent
    | ReadWorkspace
    | AskUser
    | CloseUserQuestion
    | SetSteps
)


class HostSDKServer:
    def __init__(
        self,
        path: Path,
        interpreter: Path,
        owner_pid: int,
        writes: HostLocalWrites,
        delivery: AgentMessageDelivery | None,
        aliases: LegacyAgentAliases | None = None,
        directory: ScheduleClusterDirectory | None = None,
        questions: HostQuestions | None = None,
        question_changed: Callable[[UUID, int], None] | None = None,
        shells: HostShells | None = None,
        steps: HostSteps | None = None,
        node_send: NodeSend | None = None,
    ) -> None:
        self.path = path
        self.interpreter = interpreter
        self._owner = OwnedProcess.capture(psutil.Process(owner_pid))
        self._writes = writes
        self._delivery = delivery
        self._aliases = aliases
        self._node_send = node_send
        self._slots: ScheduleSlots | None = None
        self._directory = directory
        self._questions = questions
        self._question_changed = question_changed
        self._shells = shells
        self._steps = steps
        self._births: ManagedBirthService | None = None
        self._peer_calls: AgentPeerCalls | None = None
        self._external_bridge: HostExternalMcpBridge | None = None
        self._launched: dict[int, LaunchSession | ScheduleProcess] = {}

    def register_external_bridge(self, bridge: HostExternalMcpBridge) -> None:
        self._external_bridge = bridge

    def register_peer_calls(self, service: AgentPeerCalls) -> None:
        if self._peer_calls is not None:
            raise RuntimeError("Agent peer calls are already registered")
        self._peer_calls = service

    def register_managed_births(self, service: ManagedBirthService) -> None:
        if self._births is not None:
            raise RuntimeError("Managed birth service is already registered")
        self._births = service

    @contextmanager
    def _birth_scope(self, launch: LaunchSession, peer: OwnedProcess) -> Generator[None]:
        with self._writes.local_turn_transaction(launch.agent, write=False) as (conn, state):
            if self._authenticate(peer) is not launch or not state.writable:
                raise UnverifiedCallerError("Managed birth requires its live caller")
            self._require_registered(launch, conn, state.placement.generation)
            yield

    # meiva:note
    # The launch's `register` is bound to the agent and the generation of `turn`, not to the turn:
    # a provider enters it once, when its process opens, and leaves it when the process closes.
    def tools(self, turn: HostTurnInput, config: HostHarnessConfig) -> HostToolLaunch:
        disabled = config.sdk_disable
        reads = {
            name: WorkspaceReadPermit(scope)
            for name, scope in config.antigravity_workspace_reads.items()
            if sdk_allowed(disabled, "files.read")
        }
        may_identify = _can_identify(disabled)
        may_send = sdk_allowed(disabled, "agents.send_message")
        may_ask = self._questions is not None and sdk_allowed(disabled, "ui.ask")
        may_close = self._questions is not None and sdk_allowed(disabled, "ui.close_question")
        may_set_steps = self._steps is not None and sdk_allowed(disabled, "ui.set_steps")
        births, parent = self._births, turn.inbound.receipt.agent
        register = partial(
            self._register, parent, turn.generation, config.workspace, reads, disabled=disabled
        )
        may_spawn = (
            births is not None
            and sdk_allowed(disabled, "agents.spawn")
            and births.allows_parent(parent)
        )
        return HostToolLaunch(
            self.path,
            self.interpreter,
            register,
            partial(self._renew_grants, reads),
            workspace_read_scopes(self.interpreter, self.path, reads, self._approve_workspace_read),
            may_spawn=may_spawn,
            may_identify=may_identify,
            may_send=may_send and self._delivery is not None,
            peer_tools=self._provider_peer_tools(disabled),
            may_ask=may_ask,
            may_close_question=may_close,
            may_set_steps=may_set_steps,
        )

    def _provider_peer_tools(self, disabled: tuple[str, ...]) -> tuple[str, ...]:
        point_calls = self._peer_calls is not None and (
            self._aliases is not None or self._births is not None
        )
        return tuple(
            name
            for name in ("list_agents", "get_status", "get_last_message", "interrupt")
            if (self._directory is not None if name == "list_agents" else point_calls)
            and sdk_allowed(disabled, "agents." + name)
        )

    @contextmanager
    def register_native_child(
        self, turn: HostTurnInput, workspace: Path, pid: int, *, disabled: tuple[str, ...] = ()
    ) -> Generator[None]:
        agent = turn.inbound.receipt.agent
        with self._register(agent, turn.generation, workspace, {}, pid, disabled=disabled):
            yield

    @contextmanager
    def _register(
        self,
        agent: UUID,
        generation: int,
        workspace: Path,
        reads: dict[str, WorkspaceReadPermit],
        cli_pid: int | None,
        *,
        disabled: tuple[str, ...],
    ) -> Generator[None]:
        provider = self._child_identity(cli_pid)
        self._launched[provider.pid] = LaunchSession(
            provider, agent, generation, workspace, reads, disabled
        )
        try:
            yield
        finally:
            del self._launched[provider.pid]
            for permit in reads.values():
                if permit.session is not None:
                    permit.used = True

    def _renew_grants(self, reads: dict[str, WorkspaceReadPermit], pid: int | None) -> None:
        """Give a still-registered process the read grants of its next input, one read per claim."""
        launch = None if pid is None else self._launched.get(pid)
        if not isinstance(launch, LaunchSession) or launch.workspace_reads is reads:
            return
        for permit in launch.workspace_reads.values():
            if permit.session is not None:
                permit.used = True
        launch.workspace_reads.clear()
        launch.workspace_reads.update(reads)

    def _approve_workspace_read(self, name: str, pid: int, session: str) -> bool:
        launch = self._launched.get(pid)
        if not isinstance(launch, LaunchSession):
            return False
        permit = launch.workspace_reads.get(name)
        if permit is None or permit.session is not None:
            return False
        if not self._approve_current_provider(pid, session):
            return False
        permit.session = UUID(session)
        return True

    def _approve_current_provider(self, pid: int, session: str) -> bool:
        launch = self._launched.get(pid)
        if not isinstance(launch, LaunchSession):
            return False
        try:
            if str(UUID(session)) != session or not launch.process.birth_matches(
                psutil.Process(pid)
            ):
                return False
            self._require_active(launch)
        except (AgentFrozenError, NotCurrentHostError, Error, OSError, psutil.Error, ValueError):
            return False
        return True

    def _read_workspace(self, launch: LaunchSession, request: ReadWorkspace) -> WorkspaceRead:
        permit = launch.workspace_reads.get(request.tool)
        if permit is None or permit.session != request.session or permit.used:
            raise UnverifiedCallerError("Workspace read permission is absent or spent")
        self._require_active(launch)
        permit.used = True
        content = read_pinned_workspace_file(launch.workspace, permit.scope)
        self._require_active(launch)
        return WorkspaceRead(content=content)

    def _child_identity(self, pid: int | None) -> OwnedProcess:
        if pid is None or pid in self._launched:
            raise UnverifiedCallerError("SDK caller has no distinct local process")
        process = psutil.Process(pid)
        owned = OwnedProcess.capture(process)
        if not any(
            parent.pid == self._owner.pid and self._owner.birth_matches(parent)
            for parent in process.parents()
        ):
            raise UnverifiedCallerError("SDK process is outside this host")
        return owned

    # meiva:note
    # A schedule script run is a caller only while the engine still has it running. The engine
    # registers the pid of each run it starts; every call asks the engine whether that pid is
    # still the running slot it was registered for, so a finished run keeps no authority.
    def bind_schedules(self, slots: ScheduleSlots) -> None:
        if self._slots is not None:
            raise RuntimeError("Schedule slots are already bound")
        self._slots = slots

    def register_schedule_process(self, pid: int, schedule_id: int, nominal: datetime) -> None:
        try:
            process = self._child_identity(pid)
        except psutil.NoSuchProcess:
            return
        slots = self._slots
        for known, launched in list(self._launched.items()):
            if isinstance(launched, ScheduleProcess) and (
                slots is None or slots.running_slot(known) is None
            ):
                _ = self._launched.pop(known, None)
        self._launched[pid] = ScheduleProcess(process, schedule_id, nominal)

    def _require_schedule_slot(self, launch: ScheduleProcess) -> None:
        slots = self._slots
        pid = launch.process.pid
        if (
            slots is None
            or self._launched.get(pid) is not launch
            or slots.running_slot(pid) != (launch.schedule_id, launch.nominal)
        ):
            _ = self._launched.pop(pid, None)
            raise UnverifiedCallerError("Schedule process is no longer a running schedule")

    def _authenticate(self, peer: OwnedProcess) -> LaunchSession | ScheduleProcess:
        process = psutil.Process(peer.pid)
        if not peer.birth_matches(process):
            raise UnverifiedCallerError("Peer identity changed during the request")
        for candidate in (process, *process.parents()):
            launch = self._launched.get(candidate.pid)
            if launch is not None and launch.process.birth_matches(candidate):
                return launch
        raise UnverifiedCallerError("Peer has no live SDK registration")

    def _resolve_agent_number(self, number: int) -> UUID | None:
        imported = None if self._aliases is None else self._aliases.by_alias.get(number)
        if imported is not None or self._births is None:
            return imported
        return self._births.lookup(number)

    def _agent_number(self, agent: UUID) -> int | None:
        imported = None if self._aliases is None else self._aliases.by_agent.get(agent)
        if imported is not None or self._births is None:
            return imported
        return self._births.number(agent)

    def _dispatch_send(
        self, launch: LaunchSession, agent: UUID, request: SendToAgent
    ) -> HostSDKResult | HostSDKRefusal:
        if not sdk_allowed(launch.disabled, "agents.send_message"):
            return HostSDKRefusal(reason="unauthorized")
        if self._delivery is None:
            raise NotCurrentHostError("This host has no agent delivery configured")
        target = request.target
        if isinstance(target, int):
            resolved = self._resolve_agent_number(target)
            if resolved is None:
                if self._external_bridge is not None and self._external_bridge.send_from_internal(
                    from_agent=agent,
                    from_alias=self._agent_number(agent),
                    target_alias=target,
                    content=request.content,
                    operation_key=request.operation_key,
                ):
                    self._require_active(launch)
                    return SendAccepted()
                self._require_active(launch)
                return HostSDKRefusal(reason="unknown_alias")
            target = resolved
        _ = self._delivery.enqueue(
            agent,
            target,
            OperationKey(request.operation_key),
            request.content,
            kind="chat",
            authorize_source=partial(self._require_registered, launch),
        )
        return SendAccepted()

    def _dispatch(
        self, launch: LaunchSession | ScheduleProcess, peer: OwnedProcess, request: _DispatchRequest
    ) -> HostSDKResult | HostSDKRefusal:
        if isinstance(launch, ScheduleProcess):
            if isinstance(request, ReserveScheduleCall):
                return self._reserve_schedule(launch, peer, request.target)
            if isinstance(request, SendFromSchedule):
                return self._send_schedule(launch, peer, request)
            return HostSDKRefusal(reason="unauthorized")
        if isinstance(request, (ReserveScheduleCall, SendFromSchedule)):
            return HostSDKRefusal(reason="unauthorized")
        agent = launch.agent
        if isinstance(request, (AskUser, CloseUserQuestion)):
            return self._question_action(launch, peer, request)
        if isinstance(request, SetSteps):
            if self._steps is None or not sdk_allowed(launch.disabled, "ui.set_steps"):
                return HostSDKRefusal(reason="unauthorized")
            auth = self._claim_authorizer(launch, peer, "Steps require their live SDK caller")
            return StepsUpdatedResult(snapshot=self._steps.set(agent, request.steps, auth))
        if isinstance(request, ReadWorkspace):
            return self._read_workspace(launch, request)
        if isinstance(request, IdentifyCaller):
            if not _can_identify(launch.disabled):
                return HostSDKRefusal(reason="unauthorized")
            self._require_active(launch)
            return CallerIdentity(
                agent=agent, workspace=launch.workspace, alias=self._agent_number(agent)
            )
        return self._dispatch_send(launch, agent, request)

    def _claim_authorizer(
        self, launch: LaunchSession, peer: OwnedProcess, message: str
    ) -> Callable[[Connection, int], None]:
        def authorize(conn: Connection, generation: int) -> None:
            if self._authenticate(peer) is not launch:
                raise UnverifiedCallerError(message)
            self._require_registered(launch, conn, generation)

        return authorize

    def _question_action(
        self, launch: LaunchSession, peer: OwnedProcess, request: AskUser | CloseUserQuestion
    ) -> HostSDKResult | HostSDKRefusal:
        questions = self._questions
        sdk_name = "ui.ask" if isinstance(request, AskUser) else "ui.close_question"
        if questions is None or not sdk_allowed(launch.disabled, sdk_name):
            return HostSDKRefusal(reason="unauthorized")
        authorize = self._claim_authorizer(launch, peer, "Questions require their live SDK caller")
        agent = launch.agent
        if isinstance(request, AskUser):
            asked = questions.ask(
                agent, request.body, OperationKey(request.operation_key), authorize
            )
            return QuestionsAsked(ids=asked.ids)
        try:
            questions.close(agent, request.id, authorize)
        except KeyError:
            return HostSDKRefusal(reason="question_not_found")
        return QuestionClosed()

    def _shell_action(
        self, launch: LaunchSession, peer: OwnedProcess, request: HostShellCall
    ) -> HostSDKResult | HostSDKRefusal:
        shells = self._shells
        if shells is None:
            return HostSDKRefusal(reason="unavailable")

        def authorize() -> None:
            if self._authenticate(peer) is not launch:
                raise UnverifiedCallerError("Shell operations require their live SDK caller")
            self._require_active(launch)

        agent = launch.agent
        if isinstance(request, AllocateShellSession):
            return shells.allocate(
                agent,
                request,
                alias=self._agent_number(agent),
                workspace=launch.workspace,
                authorize=authorize,
            )
        if isinstance(request, RenewShellSession):
            return shells.renew(agent, request, authorize=authorize)
        if isinstance(request, ReleaseShellSession):
            shells.release(agent, request.session_id, authorize=authorize)
            return ShellSessionReleased()
        if isinstance(request, ListShellSessions):
            return shells.list_active(agent, authorize=authorize)
        authorize()
        delivered = shells.complete_background(agent, request.session_id, request.exit_code)
        return BackgroundShellCompleted(delivered=delivered)

    def _complete_background_detached(
        self, request: CompleteBackgroundShell
    ) -> HostSDKResult | HostSDKRefusal:
        shells = self._shells
        if shells is None:
            return HostSDKRefusal(reason="unavailable")
        if request.agent is None or request.completion_token is None:
            return HostSDKRefusal(reason="unauthorized")
        delivered = shells.complete_background(
            request.agent,
            request.session_id,
            request.exit_code,
            completion_token=request.completion_token,
            verify_token=True,
        )
        return BackgroundShellCompleted(delivered=delivered)

    async def _read_directory(
        self, launch: LaunchSession | ScheduleProcess, request: ReadAgentDirectory
    ) -> HostSDKResult | HostSDKRefusal:
        directory = self._directory
        if isinstance(launch, ScheduleProcess) or not sdk_allowed(
            launch.disabled, "agents.list_agents"
        ):
            return HostSDKRefusal(reason="unauthorized")
        if directory is None:
            return HostSDKRefusal(reason="cluster_unavailable")
        require = partial(self._require_active, launch)
        await asyncio.to_thread(require)
        result = await directory.read_collaborators(request)
        if isinstance(result, AgentDirectoryRead) and self._external_bridge is not None:
            ext_rows = await asyncio.to_thread(self._external_bridge.list_external_directory_rows)
            if ext_rows and request.before_id is None:
                result = result.model_copy(update={"agents": (*result.agents, *ext_rows)})
        await asyncio.to_thread(require)
        return result

    async def _read_schedules(
        self,
        launch: LaunchSession | ScheduleProcess,
        request: ReadScheduleDirectory | ReadScheduleDetails,
    ) -> HostSDKResult | HostSDKRefusal:
        bridge = self._external_bridge
        if not isinstance(launch, LaunchSession) or bridge is None:
            return HostSDKRefusal(reason="unauthorized" if bridge else "unavailable")
        return await sdk_routes.read_schedules(
            bridge.capabilities,
            launch.agent,
            request,
            partial(sdk_allowed, launch.disabled),
            partial(self._require_active, launch),
        )

    async def _spawn_child(
        self, launch: LaunchSession | ScheduleProcess, peer: OwnedProcess, request: SpawnAgent
    ) -> HostSDKResult | HostSDKRefusal:
        births = self._births
        if not isinstance(launch, LaunchSession) or births is None:
            return HostSDKRefusal(reason="unauthorized")
        if not sdk_allowed(launch.disabled, "agents.spawn"):
            return HostSDKRefusal(reason="unauthorized")
        parent = launch.agent
        target = births.resolve_machine(request.machine)
        scope = partial(self._birth_scope, launch, peer)
        if target == self._writes.node.local_node:
            return SpawnAccepted(alias=await births.create_child(parent, request, scope))
        if self._peer_calls is None:
            return HostSDKRefusal(reason="unavailable")

        def authorize_local() -> int | None:
            with scope():
                _ = births.authorize_remote_spawn(parent, request)
            return self._agent_number(parent)

        parent_alias = await asyncio.to_thread(authorize_local)
        alias = await self._peer_calls.spawn_remote(
            parent, parent_alias, target, request, partial(self._require_registered, launch)
        )
        return SpawnAccepted(alias=alias)

    async def _agent_call(
        self, launch: LaunchSession | ScheduleProcess, request: HostAgentCall
    ) -> HostSDKResult | HostSDKRefusal:
        method = {
            "agent_status": "agents.get_status",
            "agent_last_message": "agents.get_last_message",
            "agent_interrupt": "agents.interrupt",
        }[request.action]
        if not isinstance(launch, LaunchSession) or not sdk_allowed(launch.disabled, method):
            return HostSDKRefusal(reason="unauthorized")
        await asyncio.to_thread(self._require_active, launch)
        if self._external_bridge is not None:
            if isinstance(request, ReadAgentStatus):
                ext_status = await asyncio.to_thread(
                    self._external_bridge.read_external_status, request.target
                )
                if ext_status is not None:
                    return AgentStatusRead(status=ext_status)
            if isinstance(request, ReadAgentLastMessage):
                found, text = await asyncio.to_thread(
                    self._external_bridge.read_external_last_message, request.target
                )
                if found:
                    return AgentLastMessageRead(text=text)
        target = self._resolve_agent_number(request.target)
        if target is None:
            return HostSDKRefusal(reason="unknown_alias")
        if self._peer_calls is None:
            return HostSDKRefusal(reason="unavailable")
        result = await self._peer_calls.call(
            launch.agent, target, request, partial(self._require_registered, launch)
        )
        if not isinstance(request, InterruptAgent):
            await asyncio.to_thread(self._require_active, launch)
        return result

    async def _capability(
        self, launch: LaunchSession | ScheduleProcess, request: HostCapabilityCall
    ) -> HostSDKResult | HostSDKRefusal:
        bridge = self._external_bridge
        if not isinstance(launch, LaunchSession) or bridge is None:
            return HostSDKRefusal(reason="unauthorized" if bridge else "unavailable")
        require = partial(self._require_active, launch)
        grants = partial(sdk_allowed, launch.disabled)
        return await sdk_routes.answer(bridge.capabilities, launch.agent, request, grants, require)

    def _schedule_target(self, launch: ScheduleProcess, alias: int) -> UUID | None:
        self._require_schedule_slot(launch)
        target = self._resolve_agent_number(alias)
        if target is None or not self._hosted_here(target):
            return None
        return target

    def _hosted_here(self, target: UUID) -> bool:
        try:
            _, route, _ = self._writes.read_route_snapshot(target)
        except NotCurrentHostError:
            return False
        return route.host_node == self._writes.node.local_node

    def _reserve_schedule(
        self, launch: ScheduleProcess, peer: OwnedProcess, alias: int
    ) -> ReservedScheduleCall | HostSDKRefusal:
        target = self._schedule_target(launch, alias)
        if target is None:
            return HostSDKRefusal(reason="unknown_alias")
        with launch.lock:
            ordinal = next(launch.ordinals)
            launch.calls[(*peer.birth_key(), ordinal)] = (target, None)
        return ReservedScheduleCall(ordinal=ordinal)

    # meiva:note
    # A schedule process messages an agent this node hosts as `machine-schedule:<node>`. The
    # operation key names the schedule, its slot and the call's ordinal, so a send repeated after
    # a lost reply is delivered once. An agent another host serves is refused: the schedule
    # runtime has no principal-preserving path to a remote host.
    def _send_schedule(
        self, launch: ScheduleProcess, peer: OwnedProcess, request: SendFromSchedule
    ) -> SendAccepted | HostSDKRefusal:
        target = self._schedule_target(launch, request.target)
        if target is None:
            return HostSDKRefusal(reason="unknown_alias")
        if self._node_send is None:
            raise NotCurrentHostError("This host cannot deliver schedule messages")
        birth = peer.birth_key()
        call = (*birth, request.ordinal)
        content_digest = body_digest(request.content.encode())
        with launch.lock:
            reserved = launch.calls.get(call)
            if reserved is None:
                return HostSDKRefusal(reason="unauthorized")
            if reserved[0] != target or reserved[1] not in {None, content_digest}:
                raise OperationKeyConflictError("schedule call ordinal identifies another effect")
            launch.calls[call] = (target, content_digest)
        key_digest = body_digest(
            canonical_json(
                {
                    "domain": "meiva.schedule-sdk-send.v2",
                    "node": self._writes.node.local_node,
                    "schedule": launch.schedule_id,
                    "slot": format_instant(launch.nominal),
                    "peer": peer.pid,
                    "peer_birth": f"{birth[1]}:{birth[2]}",
                    "ordinal": request.ordinal,
                }
            )
        )
        self._node_send(target, f"schedule-sdk:{key_digest}", request.content)
        self._require_schedule_slot(launch)
        return SendAccepted()

    def _require_active(self, launch: LaunchSession) -> None:
        with self._writes.local_turn_transaction(launch.agent, write=False) as (conn, state):
            if not state.writable:
                raise NotCurrentHostError("Provider tools require the active local host")
            self._require_registered(launch, conn, state.placement.generation)

    def _require_registered(
        self, launch: LaunchSession, _conn: Connection, generation: int
    ) -> None:
        """Admit a caller whose process is still registered for the host's current generation."""
        if self._launched.get(launch.process.pid) is not launch:
            raise UnverifiedCallerError("Provider process no longer has a live SDK registration")
        if generation != launch.generation:
            raise NotCurrentHostError("Provider tool belongs to a superseded host")

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            response = await self._reply(reader, writer)
            raw = response.model_dump_json().encode() + b"\n"
            if len(raw) > HOST_SDK_READ_LIMIT:
                raw = (
                    HostSDKRefusal(reason="cluster_unavailable").model_dump_json().encode() + b"\n"
                )
            writer.write(raw)
            await writer.drain()
        except OSError:
            return
        finally:
            writer.close()

    async def _handle_shell_request(
        self, peer: OwnedProcess, request: HostShellCall
    ) -> HostSDKResult | HostSDKRefusal:
        if isinstance(request, CompleteBackgroundShell):
            try:
                launch = self._authenticate(peer)
            except UnverifiedCallerError:
                return await asyncio.to_thread(self._complete_background_detached, request)
        else:
            launch = self._authenticate(peer)
        if not isinstance(launch, LaunchSession):
            return HostSDKRefusal(reason="unauthorized")
        return await asyncio.to_thread(self._shell_action, launch, peer, request)

    async def _route_request(
        self, peer: OwnedProcess, line: bytes
    ) -> HostSDKResult | HostSDKRefusal:
        request = HOST_SDK_REQUEST.validate_json(line)
        if isinstance(request, _SHELL_REQUESTS):
            return await self._handle_shell_request(peer, request)
        launch = self._authenticate(peer)
        if isinstance(request, SpawnAgent):
            return await self._spawn_child(launch, peer, request)
        if isinstance(request, ReadAgentDirectory):
            return await self._read_directory(launch, request)
        if isinstance(request, (ReadScheduleDirectory, ReadScheduleDetails)):
            return await self._read_schedules(launch, request)
        if isinstance(request, (ReadAgentStatus, ReadAgentLastMessage, InterruptAgent)):
            return await self._agent_call(launch, request)
        if isinstance(request, sdk_routes.CAPABILITY_REQUESTS):
            return await self._capability(launch, request)
        return await self._dispatch_with_notification(launch, peer, request)

    async def _reply(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> HostSDKResult | HostSDKRefusal:
        try:
            transport = object_of(writer.get_extra_info, "socket")
            if not isinstance(transport, UnixPeerSocket):
                return HostSDKRefusal(reason="unauthorized")
            peer = OwnedProcess.capture(psutil.Process(peer_pid(transport)))
            line = await asyncio.wait_for(reader.readline(), timeout=_REQUEST_TIMEOUT)
            if not line.endswith(b"\n") or len(line) > HOST_SDK_FRAME_LIMIT:
                return HostSDKRefusal(reason="invalid_request")
            return await self._route_request(peer, line)
        except (
            psutil.Error,
            RootClientError,
            PrincipalNotAuthorizedError,
            PermissionError,
            UnverifiedCallerError,
        ):
            return HostSDKRefusal(reason="unauthorized")
        except ShellNotFoundError:
            return HostSDKRefusal(reason="shell_not_found")
        except ShellExpiredError:
            return HostSDKRefusal(reason="shell_expired")
        except (AgentNumberConflictError, OperationKeyConflictError):
            return HostSDKRefusal(reason="operation_conflict")
        except (AgentFrozenError, NotCurrentHostError, Error, LookupError, OSError, RuntimeError):
            return HostSDKRefusal(reason="unavailable")
        except ValueError:
            return HostSDKRefusal(reason="invalid_request")

    async def _dispatch_with_notification(
        self, launch: LaunchSession | ScheduleProcess, peer: OwnedProcess, request: _DispatchRequest
    ) -> HostSDKResult | HostSDKRefusal:
        result = await asyncio.to_thread(self._dispatch, launch, peer, request)
        if (
            isinstance(result, (QuestionsAsked, QuestionClosed, StepsUpdatedResult))
            and isinstance(launch, LaunchSession)
            and self._question_changed is not None
        ):
            self._question_changed(launch.agent, launch.generation)
        return result
