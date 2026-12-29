# meiva:note
# The Unix-socket host SDK server: identifies the launched agent or schedule process behind each
# request once, and routes capability rows through `sdk_routes` to the registered capability
# service.
# meiva:link mmhr/agent_host/invocation/host_runtime/capabilities/README.md

import asyncio
import logging
from collections.abc import Generator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from sqlite3 import Error
from typing import Protocol
from uuid import UUID

import psutil

from base.api_contracts.host.capabilities.host_capability_wire import (
    HOST_SDK_FRAME_LIMIT,
    HOST_SDK_READ_LIMIT,
    SendFromSchedule,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.writes import SpawnAgent
from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    HOST_SDK_REQUEST,
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
)
from base.api_contracts.host.capabilities.host_capability_wire.sessions.requests import (
    CompleteBackgroundShell,
)
from base.host.boundary.untyped import object_of
from base.native_process.ownership import OwnedProcess
from base.native_process.unix_peer import UnixPeerError, UnixPeerSocket, peer_pid
from mmhr.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from mmhr.agent_host.invocation.host_local import HostLocalWrites
from mmhr.agent_host.invocation.host_schedules import ScheduleRun, operation_key
from mmhr.agent_host.invocation.provider.sdk_tools import HostToolLaunch
from mmhr.agent_host.invocation.provider.session_config import HostHarnessConfig
from mmhr.domain.inbox.host_write import (
    EmptyMessageError,
    NotCurrentHostError,
    OperationKeyConflictError,
    PrincipalNotAuthorizedError,
)

from ..birth import ManagedBirthService
from ..capabilities import sdk_routes
from ..capabilities.bindings import (
    DetachedShellCaller,
    ScheduleProcessCaller,
    SdkCaller,
    provider_tools,
)
from ..capabilities.service import AgentCaller
from ..interactions.external_mcp_bridge import HostExternalMcpBridge
from ..interactions.fork import ForkSourceRunningError
from ..interactions.host_shells import (
    ShellExpiredError,
    ShellNotFoundError,
    ShellStoreUnavailableError,
)
from ..interactions.sdk_contracts import (
    LaunchSession,
    ScheduleProcess,
    UnverifiedCallerError,
)
from ..provider_settings import CatalogueUnreadError

_REQUEST_TIMEOUT = 3.0
_log = logging.getLogger(__name__)
_UNAUTHORIZED_ERRORS = (
    psutil.Error,
    UnixPeerError,
    PrincipalNotAuthorizedError,
    PermissionError,
    UnverifiedCallerError,
)
_UNAVAILABLE_ERRORS = (NotCurrentHostError, Error, LookupError, OSError, RuntimeError)


def sdk_refusal(exc: Exception) -> HostSDKRefusal | None:
    """The refusal a failed request answers with; None for a defect of the host itself."""
    match exc:
        case ShellNotFoundError():
            return HostSDKRefusal(reason="shell_not_found")
        case ShellExpiredError():
            return HostSDKRefusal(reason="shell_expired")
        case ShellStoreUnavailableError():
            return HostSDKRefusal(reason="unavailable", detail=str(exc))
        case ForkSourceRunningError():
            return HostSDKRefusal(reason="operation_conflict", detail=str(exc))
        case OperationKeyConflictError():
            return HostSDKRefusal(reason="operation_conflict")
        case _ if isinstance(exc, _UNAUTHORIZED_ERRORS):
            return HostSDKRefusal(reason="unauthorized")
        case _ if isinstance(exc, _UNAVAILABLE_ERRORS):
            return HostSDKRefusal(reason="unavailable")
        case EmptyMessageError():
            return HostSDKRefusal(reason="invalid_request", detail=str(exc))
        case CatalogueUnreadError():
            return HostSDKRefusal(reason="unavailable")
        case ValueError():
            return HostSDKRefusal(reason="invalid_request")
        case _:
            return None


class ScheduleSlots(Protocol):
    def running_slot(self, pid: int) -> ScheduleRun | None: ...

    def workspace(self, owner: UUID) -> Path: ...


class HostSDKServer:
    def __init__(
        self,
        path: Path,
        interpreter: Path,
        owner_pid: int,
        writes: HostLocalWrites,
        delivery: AgentMessageDelivery | None,
    ) -> None:
        self.path = path
        self.interpreter = interpreter
        self._owner = OwnedProcess.capture(psutil.Process(owner_pid))
        self._writes = writes
        self._delivery = delivery
        self._slots: ScheduleSlots | None = None
        self._births: ManagedBirthService | None = None
        self._external_bridge: HostExternalMcpBridge | None = None
        self._launched: dict[int, LaunchSession | ScheduleProcess] = {}

    def register_external_bridge(self, bridge: HostExternalMcpBridge) -> None:
        self._external_bridge = bridge

    def _require_capability_service(self) -> None:
        if self._external_bridge is None:
            raise RuntimeError("Host capabilities require a registered capability service")

    def register_managed_births(self, service: ManagedBirthService) -> None:
        if self._births is not None:
            raise RuntimeError("Managed birth service is already registered")
        self._births = service

    # meiva:note
    # The launch's `register` is bound to the agent: a provider enters
    # it once, when its process opens, and leaves it when the process closes.
    def tools(self, agent: UUID, config: HostHarnessConfig) -> HostToolLaunch:
        births = self._births
        register = partial(self._register, agent, config.workspace)
        return HostToolLaunch(
            self.path,
            self.interpreter,
            agent,
            register,
            may_spawn=births is not None and births.allows_parent(agent),
            may_send=self._delivery is not None,
            peer_tools=self._provider_peer_tools(),
            may_ask=self._questions_available,
            may_close_question=self._questions_available,
            may_set_steps=self._steps_available,
        )

    @property
    def _questions_available(self) -> bool:
        bridge = self._external_bridge
        return bridge is not None and bridge.capabilities.supports_questions

    @property
    def _steps_available(self) -> bool:
        bridge = self._external_bridge
        return bridge is not None and bridge.capabilities.supports_steps

    def _provider_peer_tools(self) -> tuple[str, ...]:
        return provider_tools(service_available=self._external_bridge is not None)

    @contextmanager
    def register_harness_process(self, agent: UUID, workspace: Path, pid: int) -> Generator[None]:
        """Register one Meiva Harness process for its whole life; its exec children inherit it."""
        with self._register(agent, workspace, pid):
            yield

    @contextmanager
    def _register(
        self,
        agent: UUID,
        workspace: Path,
        cli_pid: int | None,
    ) -> Generator[None]:
        provider = self._child_identity(cli_pid)
        self._launched[provider.pid] = LaunchSession(provider, agent, workspace)
        try:
            yield
        finally:
            del self._launched[provider.pid]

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
        self._require_capability_service()
        self._slots = slots

    def register_schedule_process(self, pid: int, run: ScheduleRun) -> None:
        self._require_capability_service()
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
        self._launched[pid] = ScheduleProcess(process, run)

    def _require_schedule_slot(self, launch: ScheduleProcess) -> None:
        slots = self._slots
        pid = launch.process.pid
        if (
            slots is None
            or self._launched.get(pid) is not launch
            or slots.running_slot(pid) != launch.run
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

    async def _capability(
        self,
        launch: LaunchSession | ScheduleProcess,
        request: HostSDKRequest,
    ) -> HostSDKResult | HostSDKRefusal:
        bridge = self._external_bridge
        caller: SdkCaller
        alias_for = None if bridge is None else bridge.fleet.alias
        if isinstance(launch, LaunchSession):
            caller = AgentCaller(launch.agent, launch.workspace, alias_for)
        elif launch.run.owner is None or isinstance(request, SendFromSchedule):
            caller = ScheduleProcessCaller(launch.run.owner, operation_key(*launch.run))
        else:
            # Its messages name the schedule; for the rest an Agent's script is its owner.
            workspace = None if self._slots is None else self._slots.workspace(launch.run.owner)
            caller = AgentCaller(launch.run.owner, workspace, alias_for)
        await asyncio.to_thread(self._require_entry, launch)
        return await sdk_routes.dispatch(
            bridge.capabilities if bridge is not None else None, caller, request
        )

    def _require_entry(self, launch: LaunchSession | ScheduleProcess) -> None:
        """Admit an identified caller once: its Agent is writable here, or its run is current."""
        if isinstance(launch, ScheduleProcess):
            self._require_schedule_slot(launch)
            if launch.run.owner is not None:
                _ = self._writes.require_active(launch.run.owner)
            return
        _ = self._writes.require_active(launch.agent)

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

    async def _route_request(
        self, peer: OwnedProcess, line: bytes
    ) -> HostSDKResult | HostSDKRefusal:
        request = HOST_SDK_REQUEST.validate_json(line)
        if not isinstance(request, SpawnAgent):
            return await self._serve(peer, request)
        try:
            result = await self._serve(peer, request)
        except Exception as exc:
            refusal = sdk_refusal(exc)
            if refusal is None:
                raise
            result = refusal.model_copy(update={"detail": str(exc) or type(exc).__name__})
        if isinstance(result, HostSDKRefusal):
            _log.warning(
                "Host SDK spawn of %r refused (reason=%s): %s",
                request.label,
                result.reason,
                result.detail,
            )
        return result

    async def _serve(
        self, peer: OwnedProcess, request: HostSDKRequest
    ) -> HostSDKResult | HostSDKRefusal:
        if isinstance(request, CompleteBackgroundShell):
            try:
                launch = self._authenticate(peer)
            except UnverifiedCallerError:
                bridge = self._external_bridge
                service = None if bridge is None else bridge.capabilities
                return await sdk_routes.dispatch(
                    service,
                    DetachedShellCaller(request.agent, request.completion_token),
                    request,
                )
        else:
            launch = self._authenticate(peer)
        if sdk_routes.is_capability_request(request):
            return await self._capability(launch, request)
        raise ValueError(f"Unsupported SDK request: {type(request).__name__}")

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
        except Exception as exc:
            if (refusal := sdk_refusal(exc)) is None:
                raise
            return refusal
