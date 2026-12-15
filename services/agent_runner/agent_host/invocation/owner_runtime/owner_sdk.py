import asyncio
import os
import stat
from collections.abc import AsyncGenerator, Callable, Generator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, suppress
from functools import partial
from pathlib import Path
from sqlite3 import Connection, Error
from tempfile import TemporaryDirectory
from uuid import UUID

import psutil

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    NotCurrentOwnerError,
    OperationKey,
    OperationKeyConflictError,
    PrincipalNotAuthorizedError,
)
from base.agents.incarnation.owner_sdk import (
    OWNER_SDK_FRAME_LIMIT,
    OWNER_SDK_READ_LIMIT,
    OWNER_SDK_REQUEST,
    AgentDirectoryRead,
    AgentLastMessageRead,
    AgentStatusRead,
    AllocateShellSession,
    AskUser,
    BackgroundShellCompleted,
    CallerIdentity,
    CloseUserQuestion,
    CompleteBackgroundShell,
    IdentifyCaller,
    InterruptAgent,
    ListShellSessions,
    OwnerAgentCall,
    OwnerSDKRead,
    OwnerSDKRefusal,
    OwnerSDKResult,
    OwnerShellCall,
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
from base.daemon.schedules.occurrence import OccurrenceKey, OccurrenceRecord, OccurrenceState
from base.daemon.schedules.sqlite_store import read_occurrence
from base.host.boundary.untyped import object_of
from base.native_process.ownership import OwnedProcess
from base.native_process.root_control.client import RootClientError, UnixPeerSocket, peer_pid
from base.paths import run_dir
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerTurnInput
from services.agent_runner.agent_host.invocation.provider.agy_mcp_workspace import (
    read_pinned_workspace_file,
    workspace_read_scopes,
)
from services.agent_runner.agent_host.invocation.provider.owner_turn import (
    OwnerHarnessConfig,
    OwnerToolLaunch,
)

from .birth import ManagedBirthService
from .interactions.external_mcp_bridge import HostExternalMcpBridge
from .interactions.owner_shells import OwnerShells, ShellExpiredError, ShellNotFoundError
from .interactions.questions import OwnerQuestions
from .interactions.sdk_contracts import (
    LaunchSession,
    ScheduleClusterDirectory,
    ScheduleProcess,
    UnverifiedCallerError,
    WorkspaceReadPermit,
    sdk_allowed,
)
from .interactions.steps import OwnerSteps
from .machine_schedules import MachineScheduleHost
from .peer.agent_calls import AgentPeerCalls

_REQUEST_TIMEOUT = 3.0
_SHELL_REQUESTS = (
    AllocateShellSession,
    RenewShellSession,
    ReleaseShellSession,
    ListShellSessions,
    CompleteBackgroundShell,
)
type MachineScheduleSender = Callable[[OccurrenceKey, UUID, str, int, str], bool]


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


class OwnerSDKServer:
    def __init__(
        self,
        path: Path,
        interpreter: Path,
        owner_pid: int,
        writes: OwnerLocalWrites,
        delivery: AgentMessageDelivery | None,
        aliases: LegacyAgentAliases | None = None,
        machine_sender: MachineScheduleSender | None = None,
        directory: ScheduleClusterDirectory | None = None,
        questions: OwnerQuestions | None = None,
        question_changed: Callable[[UUID, int], None] | None = None,
        shells: OwnerShells | None = None,
        steps: OwnerSteps | None = None,
    ) -> None:
        self.path = path
        self.interpreter = interpreter
        self._owner = OwnedProcess.capture(psutil.Process(owner_pid))
        self._writes = writes
        self._delivery = delivery
        self._aliases = aliases
        self._machine_sender = machine_sender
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
        agent = launch.turn.inbound.receipt.agent
        with self._writes.local_turn_transaction(agent, write=False) as (conn, state):
            if self._authenticate(peer) is not launch or not state.writable:
                raise UnverifiedCallerError("Managed birth requires its live caller")
            launch.require_claim(conn, state.placement.generation)
            yield

    def tools(self, turn: OwnerTurnInput, config: OwnerHarnessConfig) -> OwnerToolLaunch:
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
        may_spawn = (
            births is not None
            and sdk_allowed(disabled, "agents.spawn")
            and births.allows_parent(parent)
        )
        return OwnerToolLaunch(
            self.path,
            self.interpreter,
            partial(self._register, turn, config.workspace, reads, disabled=disabled),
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
        self, turn: OwnerTurnInput, workspace: Path, pid: int, *, disabled: tuple[str, ...] = ()
    ) -> Generator[None]:
        with self._register(turn, workspace, {}, pid, disabled=disabled):
            yield

    def has_schedule_read(self, owner: str | UUID, slot: OccurrenceKey) -> bool:
        return self._directory is not None and bool(self._directory.capabilities(owner, slot))

    @contextmanager
    def _register(
        self,
        turn: OwnerTurnInput,
        workspace: Path,
        reads: Mapping[str, WorkspaceReadPermit],
        cli_pid: int | None,
        *,
        disabled: tuple[str, ...],
    ) -> Generator[None]:
        provider = self._child_identity(cli_pid)
        self._launched[provider.pid] = LaunchSession(provider, turn, workspace, reads, disabled)
        try:
            yield
        finally:
            del self._launched[provider.pid]
            for permit in reads.values():
                if permit.session is not None:
                    permit.used = True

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
        except (AgentFrozenError, NotCurrentOwnerError, Error, OSError, psutil.Error, ValueError):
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
            raise UnverifiedCallerError("SDK process is outside this owner")
        return owned

    @contextmanager
    def schedule(
        self,
        owner: UUID | str,
        slot: OccurrenceKey,
        generation: int,
        pid: int,
        targets: Mapping[int, UUID],
    ) -> Generator[None]:
        process = self._child_identity(pid)
        self._launched[pid] = ScheduleProcess(process, owner, slot, generation, targets)
        try:
            yield
        finally:
            _ = self._launched.pop(pid, None)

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
    ) -> OwnerSDKResult | OwnerSDKRefusal:
        if not sdk_allowed(launch.disabled, "agents.send_message"):
            return OwnerSDKRefusal(reason="unauthorized")
        if self._delivery is None:
            raise NotCurrentOwnerError("This owner has no agent delivery configured")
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
                return OwnerSDKRefusal(reason="unknown_alias")
            target = resolved
        _ = self._delivery.enqueue(
            agent,
            target,
            OperationKey(request.operation_key),
            request.content,
            kind="chat",
            authorize_source=launch.require_claim,
        )
        return SendAccepted()

    def _dispatch(
        self, launch: LaunchSession | ScheduleProcess, peer: OwnedProcess, request: _DispatchRequest
    ) -> OwnerSDKResult | OwnerSDKRefusal:
        if isinstance(launch, ScheduleProcess):
            if isinstance(request, ReserveScheduleCall):
                return self._reserve_schedule(launch, peer, request.target)
            if isinstance(request, SendFromSchedule):
                return self._send_schedule(launch, peer, request)
            return OwnerSDKRefusal(reason="unauthorized")
        if isinstance(request, (ReserveScheduleCall, SendFromSchedule)):
            return OwnerSDKRefusal(reason="unauthorized")
        agent = launch.turn.inbound.receipt.agent
        if isinstance(request, (AskUser, CloseUserQuestion)):
            return self._question_action(launch, peer, request)
        if isinstance(request, SetSteps):
            if self._steps is None or not sdk_allowed(launch.disabled, "ui.set_steps"):
                return OwnerSDKRefusal(reason="unauthorized")
            auth = self._claim_authorizer(launch, peer, "Steps require their live SDK caller")
            return StepsUpdatedResult(snapshot=self._steps.set(agent, request.steps, auth))
        if isinstance(request, ReadWorkspace):
            return self._read_workspace(launch, request)
        if isinstance(request, IdentifyCaller):
            if not _can_identify(launch.disabled):
                return OwnerSDKRefusal(reason="unauthorized")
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
            launch.require_claim(conn, generation)

        return authorize

    def _question_action(
        self, launch: LaunchSession, peer: OwnedProcess, request: AskUser | CloseUserQuestion
    ) -> OwnerSDKResult | OwnerSDKRefusal:
        questions = self._questions
        sdk_name = "ui.ask" if isinstance(request, AskUser) else "ui.close_question"
        if questions is None or not sdk_allowed(launch.disabled, sdk_name):
            return OwnerSDKRefusal(reason="unauthorized")
        authorize = self._claim_authorizer(launch, peer, "Questions require their live SDK caller")
        agent = launch.turn.inbound.receipt.agent
        if isinstance(request, AskUser):
            asked = questions.ask(
                agent, request.body, OperationKey(request.operation_key), authorize
            )
            return QuestionsAsked(ids=asked.ids)
        try:
            questions.close(agent, request.id, authorize)
        except KeyError:
            return OwnerSDKRefusal(reason="question_not_found")
        return QuestionClosed()

    def _shell_action(
        self, launch: LaunchSession, peer: OwnedProcess, request: OwnerShellCall
    ) -> OwnerSDKResult | OwnerSDKRefusal:
        shells = self._shells
        if shells is None:
            return OwnerSDKRefusal(reason="unavailable")

        def authorize() -> None:
            if self._authenticate(peer) is not launch:
                raise UnverifiedCallerError("Shell operations require their live SDK caller")
            self._require_active(launch)

        agent = launch.turn.inbound.receipt.agent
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
    ) -> OwnerSDKResult | OwnerSDKRefusal:
        shells = self._shells
        if shells is None:
            return OwnerSDKRefusal(reason="unavailable")
        if request.agent is None or request.completion_token is None:
            return OwnerSDKRefusal(reason="unauthorized")
        delivered = shells.complete_background(
            request.agent,
            request.session_id,
            request.exit_code,
            completion_token=request.completion_token,
            verify_token=True,
        )
        return BackgroundShellCompleted(delivered=delivered)

    def _require_schedule_read(self, launch: ScheduleProcess) -> None:
        owner = launch.owner
        if self._launched.get(launch.process.pid) is not launch:
            raise UnverifiedCallerError("Schedule process no longer has a live SDK registration")
        transaction = (
            self._writes.schedule_transaction(owner, write=False)
            if isinstance(owner, UUID)
            else MachineScheduleHost(self._writes.node).schedule_transaction(owner, write=False)
        )
        with transaction as (conn, authority):
            observed = read_occurrence(conn, launch.slot)
            if (
                not authority.is_owner
                or authority.frozen
                or observed
                != OccurrenceRecord(launch.slot, OccurrenceState.CLAIMED, launch.generation)
                or authority.owner_generation != launch.generation
            ):
                raise UnverifiedCallerError("Schedule has lost its current claimed occurrence")

    async def _read_directory(
        self, launch: LaunchSession | ScheduleProcess, request: OwnerSDKRead
    ) -> OwnerSDKResult | OwnerSDKRefusal:
        directory = self._directory
        if isinstance(launch, ScheduleProcess):
            capability = "agents" if isinstance(request, ReadAgentDirectory) else "schedules"
            if directory is None or capability not in directory.capabilities(
                launch.owner, launch.slot
            ):
                return OwnerSDKRefusal(reason="unauthorized")
            require = partial(self._require_schedule_read, launch)
            read = partial(directory.read, request)
        else:
            if not isinstance(request, ReadAgentDirectory) or not sdk_allowed(
                launch.disabled, "agents.list_agents"
            ):
                return OwnerSDKRefusal(reason="unauthorized")
            if directory is None:
                return OwnerSDKRefusal(reason="cluster_unavailable")
            require = partial(self._require_active, launch)
            read = partial(directory.read_collaborators, request)
        await asyncio.to_thread(require)
        result = await read()
        if (
            isinstance(result, AgentDirectoryRead)
            and isinstance(request, ReadAgentDirectory)
            and self._external_bridge is not None
        ):
            ext_rows = await asyncio.to_thread(self._external_bridge.list_external_directory_rows)
            if ext_rows and request.before_id is None:
                result = result.model_copy(update={"agents": (*result.agents, *ext_rows)})
        await asyncio.to_thread(require)
        return result

    async def _spawn_child(
        self, launch: LaunchSession | ScheduleProcess, peer: OwnedProcess, request: SpawnAgent
    ) -> OwnerSDKResult | OwnerSDKRefusal:
        births = self._births
        if not isinstance(launch, LaunchSession) or births is None:
            return OwnerSDKRefusal(reason="unauthorized")
        if not sdk_allowed(launch.disabled, "agents.spawn"):
            return OwnerSDKRefusal(reason="unauthorized")
        parent = launch.turn.inbound.receipt.agent
        target = births.resolve_machine(request.machine)
        scope = partial(self._birth_scope, launch, peer)
        if target == self._writes.node.local_node:
            return SpawnAccepted(alias=await births.create_child(parent, request, scope))
        if self._peer_calls is None:
            return OwnerSDKRefusal(reason="unavailable")

        def authorize_local() -> int | None:
            with scope():
                _ = births.authorize_remote_spawn(parent, request)
            return self._agent_number(parent)

        parent_alias = await asyncio.to_thread(authorize_local)
        alias = await self._peer_calls.spawn_remote(
            parent, parent_alias, target, request, launch.require_claim
        )
        return SpawnAccepted(alias=alias)

    async def _agent_call(
        self, launch: LaunchSession | ScheduleProcess, request: OwnerAgentCall
    ) -> OwnerSDKResult | OwnerSDKRefusal:
        method = {
            "agent_status": "agents.get_status",
            "agent_last_message": "agents.get_last_message",
            "agent_interrupt": "agents.interrupt",
        }[request.action]
        if not isinstance(launch, LaunchSession) or not sdk_allowed(launch.disabled, method):
            return OwnerSDKRefusal(reason="unauthorized")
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
            return OwnerSDKRefusal(reason="unknown_alias")
        if self._peer_calls is None:
            return OwnerSDKRefusal(reason="unavailable")
        result = await self._peer_calls.call(
            launch.turn.inbound.receipt.agent, target, request, launch.require_claim
        )
        if not isinstance(request, InterruptAgent):
            await asyncio.to_thread(self._require_active, launch)
        return result

    def _schedule_target(self, launch: ScheduleProcess, alias: int) -> UUID | None:
        if self._launched.get(launch.process.pid) is not launch:
            return None
        target = launch.targets.get(alias)
        aliases = self._aliases
        if aliases is None or aliases.by_alias.get(alias) != target:
            return None
        return target

    def _reserve_schedule(
        self, launch: ScheduleProcess, peer: OwnedProcess, alias: int
    ) -> ReservedScheduleCall | OwnerSDKRefusal:
        target = self._schedule_target(launch, alias)
        if target is None:
            return OwnerSDKRefusal(reason="unauthorized")
        with launch.lock:
            ordinal = next(launch.ordinals)
            launch.calls[(*peer.birth_key(), ordinal)] = (target, None)
        return ReservedScheduleCall(ordinal=ordinal)

    def _send_schedule(
        self, launch: ScheduleProcess, peer: OwnedProcess, request: SendFromSchedule
    ) -> SendAccepted | OwnerSDKRefusal:
        target = self._schedule_target(launch, request.target)
        if target is None:
            return OwnerSDKRefusal(reason="unauthorized")
        birth = peer.birth_key()
        call = (*birth, request.ordinal)
        content_digest = body_digest(request.content.encode())
        with launch.lock:
            reserved = launch.calls.get(call)
            if reserved is None:
                return OwnerSDKRefusal(reason="unauthorized")
            if reserved[0] != target or reserved[1] not in {None, content_digest}:
                raise OperationKeyConflictError("schedule call ordinal identifies another effect")
            launch.calls[call] = (target, content_digest)
        birth_digest = body_digest(
            canonical_json({"pid": peer.pid, "type": birth[1], "birth": str(birth[2])})
        )
        if isinstance(launch.owner, str) and self._machine_sender is not None:
            delivered = self._machine_sender(
                launch.slot, target, birth_digest, request.ordinal, request.content
            )
            if delivered:
                return SendAccepted()
        key_digest = body_digest(
            canonical_json(
                {
                    "domain": "meiva.schedule-sdk-send.v1",
                    "owner": str(launch.owner),
                    "slot": launch.slot.as_tuple(),
                    "generation": launch.generation,
                    "peer": peer.pid,
                    "peer_birth": f"{birth[1]}:{birth[2]}",
                    "ordinal": request.ordinal,
                }
            )
        )
        _ = self._writes.accept_local_schedule_message(
            launch.owner,
            launch.slot,
            launch.generation,
            target,
            OperationKey(f"schedule-sdk:{key_digest}"),
            request.content,
        )
        return SendAccepted()

    def _require_active(self, launch: LaunchSession) -> None:
        agent = launch.turn.inbound.receipt.agent
        with self._writes.local_turn_transaction(agent, write=False) as (conn, state):
            if not state.writable:
                raise NotCurrentOwnerError("Provider tools require the active local owner")
            launch.require_claim(conn, state.placement.generation)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            response = await self._reply(reader, writer)
            raw = response.model_dump_json().encode() + b"\n"
            if len(raw) > OWNER_SDK_READ_LIMIT:
                raw = (
                    OwnerSDKRefusal(reason="cluster_unavailable").model_dump_json().encode() + b"\n"
                )
            writer.write(raw)
            await writer.drain()
        except OSError:
            return
        finally:
            writer.close()

    async def _handle_shell_request(
        self, peer: OwnedProcess, request: OwnerShellCall
    ) -> OwnerSDKResult | OwnerSDKRefusal:
        if isinstance(request, CompleteBackgroundShell):
            try:
                launch = self._authenticate(peer)
            except UnverifiedCallerError:
                return await asyncio.to_thread(self._complete_background_detached, request)
        else:
            launch = self._authenticate(peer)
        if not isinstance(launch, LaunchSession):
            return OwnerSDKRefusal(reason="unauthorized")
        return await asyncio.to_thread(self._shell_action, launch, peer, request)

    async def _route_request(
        self, peer: OwnedProcess, line: bytes
    ) -> OwnerSDKResult | OwnerSDKRefusal:
        request = OWNER_SDK_REQUEST.validate_json(line)
        if isinstance(request, _SHELL_REQUESTS):
            return await self._handle_shell_request(peer, request)
        launch = self._authenticate(peer)
        if isinstance(request, SpawnAgent):
            return await self._spawn_child(launch, peer, request)
        if isinstance(request, (ReadAgentDirectory, ReadScheduleDirectory, ReadScheduleDetails)):
            return await self._read_directory(launch, request)
        if isinstance(request, (ReadAgentStatus, ReadAgentLastMessage, InterruptAgent)):
            return await self._agent_call(launch, request)
        return await self._dispatch_with_notification(launch, peer, request)

    async def _reply(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> OwnerSDKResult | OwnerSDKRefusal:
        try:
            transport = object_of(writer.get_extra_info, "socket")
            if not isinstance(transport, UnixPeerSocket):
                return OwnerSDKRefusal(reason="unauthorized")
            peer = OwnedProcess.capture(psutil.Process(peer_pid(transport)))
            line = await asyncio.wait_for(reader.readline(), timeout=_REQUEST_TIMEOUT)
            if not line.endswith(b"\n") or len(line) > OWNER_SDK_FRAME_LIMIT:
                return OwnerSDKRefusal(reason="invalid_request")
            return await self._route_request(peer, line)
        except (
            psutil.Error,
            RootClientError,
            PrincipalNotAuthorizedError,
            PermissionError,
            UnverifiedCallerError,
        ):
            return OwnerSDKRefusal(reason="unauthorized")
        except ShellNotFoundError:
            return OwnerSDKRefusal(reason="shell_not_found")
        except ShellExpiredError:
            return OwnerSDKRefusal(reason="shell_expired")
        except (AgentNumberConflictError, OperationKeyConflictError):
            return OwnerSDKRefusal(reason="operation_conflict")
        except (AgentFrozenError, NotCurrentOwnerError, Error, LookupError, OSError, RuntimeError):
            return OwnerSDKRefusal(reason="unavailable")
        except ValueError:
            return OwnerSDKRefusal(reason="invalid_request")

    async def _dispatch_with_notification(
        self, launch: LaunchSession | ScheduleProcess, peer: OwnedProcess, request: _DispatchRequest
    ) -> OwnerSDKResult | OwnerSDKRefusal:
        result = await asyncio.to_thread(self._dispatch, launch, peer, request)
        if (
            isinstance(result, (QuestionsAsked, QuestionClosed, StepsUpdatedResult))
            and isinstance(launch, LaunchSession)
            and self._question_changed is not None
        ):
            self._question_changed(launch.turn.inbound.receipt.agent, launch.turn.generation)
        return result


def owner_sdk_socket_path(home: Path, lifetime: AsyncExitStack) -> Path:
    path = run_dir(home) / "owner-sdk.sock"
    if len(os.fsencode(path)) < 104:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        return path
    directory = lifetime.enter_context(TemporaryDirectory(prefix="meiva-owner-sdk.", dir="/tmp"))
    return Path(directory).resolve() / path.name


@asynccontextmanager
async def serve_owner_sdk(sdk: OwnerSDKServer, *, euid: int) -> AsyncGenerator[OwnerSDKServer]:
    path = sdk.path
    if path.parent.resolve() != path.parent or len(os.fsencode(path)) >= 104:
        raise ValueError("Owner SDK socket requires a short canonical Node run directory")
    try:
        existing = path.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None:
        if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != euid:
            raise ValueError("Owner SDK socket path already names an unrelated file")
        path.unlink()
    server = await asyncio.start_unix_server(
        sdk.handle, path, start_serving=False, limit=OWNER_SDK_FRAME_LIMIT
    )
    identity = path.lstat()
    try:
        async with server:
            path.chmod(0o600)
            await server.start_serving()
            yield sdk
    finally:
        with suppress(FileNotFoundError):
            if os.path.samestat(identity, path.lstat()):
                path.unlink()
