# meiva:note
# The Unix-socket host SDK server: authenticates a launched agent or schedule process, checks its
# SDK grants and active claim, and routes capability rows through `sdk_routes` to the registered
# capability service.
# meiva:link meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md

import asyncio
import logging
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from sqlite3 import Connection, Error
from typing import Protocol
from uuid import UUID

import psutil

from base.host.boundary.untyped import object_of
from base.native_process.ownership import OwnedProcess
from base.native_process.unix_peer import UnixPeerError, UnixPeerSocket, peer_pid
from meiva.support.host_sdk import (
    HOST_SDK_FRAME_LIMIT,
    HOST_SDK_READ_LIMIT,
    HOST_SDK_REQUEST,
    CompleteBackgroundShell,
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
    SpawnAgent,
)
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    AmbiguousAgentAliasError,
)
from meiva_meta_harness.agent_host.invocation.provider.sdk_tools import HostToolLaunch
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.domain.inbox.host_write import (
    NotCurrentHostError,
    OperationKeyConflictError,
    PrincipalNotAuthorizedError,
)
from meiva_meta_harness.domain.peer_contract.legacy_aliases import LegacyAgentAliases
from meiva_meta_harness.domain.peer_contract.trust import (
    AgentNumberConflictError,
)

from ..birth import ManagedBirthService
from ..capabilities import sdk_routes
from ..capabilities.bindings import (
    DetachedShellCaller,
    ScheduleProcessCaller,
    SdkCaller,
    provider_tools,
)
from ..capabilities.schedule_process import ScheduleProcess
from ..capabilities.service import AgentCaller
from ..interactions.external_mcp_bridge import HostExternalMcpBridge
from ..interactions.host_shells import ShellExpiredError, ShellNotFoundError
from ..interactions.sdk_contracts import (
    LaunchSession,
    UnverifiedCallerError,
    sdk_allowed,
)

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


class ScheduleSlots(Protocol):
    def running_slot(self, pid: int) -> tuple[int, datetime] | None: ...


class HostSDKServer:
    def __init__(
        self,
        path: Path,
        interpreter: Path,
        owner_pid: int,
        writes: HostLocalWrites,
        delivery: AgentMessageDelivery | None,
        aliases: LegacyAgentAliases | None = None,
    ) -> None:
        self.path = path
        self.interpreter = interpreter
        self._owner = OwnedProcess.capture(psutil.Process(owner_pid))
        self._writes = writes
        self._delivery = delivery
        self._aliases = aliases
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

    @contextmanager
    def _birth_scope(self, launch: LaunchSession, peer: OwnedProcess) -> Generator[None]:
        with self._writes.local_turn_transaction(launch.agent, write=False) as (conn, state):
            if self._authenticate(peer) is not launch or not state.writable:
                raise UnverifiedCallerError("Managed birth requires its live caller")
            self._require_registered(launch, conn)
            yield

    # meiva:note
    # The launch's `register` is bound to the agent: a provider enters
    # it once, when its process opens, and leaves it when the process closes.
    def tools(self, agent: UUID, config: HostHarnessConfig) -> HostToolLaunch:
        births = self._births
        register = partial(self._register, agent, config.workspace, disabled=())
        return HostToolLaunch(
            self.path,
            self.interpreter,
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
    def register_harness_process(
        self, agent: UUID, workspace: Path, pid: int, *, disabled: tuple[str, ...]
    ) -> Generator[None]:
        """Register one Meiva Harness process for its whole life; its exec children inherit it."""
        with self._register(agent, workspace, pid, disabled=disabled):
            yield

    @contextmanager
    def _register(
        self,
        agent: UUID,
        workspace: Path,
        cli_pid: int | None,
        *,
        disabled: tuple[str, ...],
    ) -> Generator[None]:
        provider = self._child_identity(cli_pid)
        self._launched[provider.pid] = LaunchSession(provider, agent, workspace, disabled)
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

    def register_schedule_process(self, pid: int, schedule_id: int, nominal: datetime) -> None:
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

    def _agent_number(self, agent: UUID) -> int | None:
        imported = None if self._aliases is None else self._aliases.by_agent.get(agent)
        if imported is not None or self._births is None:
            return imported
        return self._births.number(agent)

    async def _capability(
        self,
        launch: LaunchSession | ScheduleProcess,
        peer: OwnedProcess,
        request: HostSDKRequest,
    ) -> HostSDKResult | HostSDKRefusal:
        bridge = self._external_bridge
        caller: SdkCaller
        if isinstance(launch, LaunchSession):

            def require_active() -> None:
                if self._authenticate(peer) is not launch:
                    raise UnverifiedCallerError("SDK caller is no longer live")
                self._require_active(launch)

            caller = AgentCaller(
                agent=launch.agent,
                allowed=partial(sdk_allowed, launch.disabled),
                require_active=require_active,
                authorize_source=self._claim_authorizer(launch, peer),
                spawn_scope=partial(self._birth_scope, launch, peer),
                workspace=launch.workspace,
                alias_for=self._agent_number,
            )
        else:
            caller = ScheduleProcessCaller(
                process=launch,
                peer=peer,
                require_active=partial(self._require_schedule_slot, launch),
            )
        try:
            result = await sdk_routes.dispatch(
                bridge.capabilities if bridge is not None else None, caller, request
            )
        except _UNAUTHORIZED_ERRORS as exc:
            if isinstance(request, SpawnAgent):
                _log.warning("Host SDK spawn refused (reason=unauthorized): %s", exc)
            raise
        except _UNAVAILABLE_ERRORS as exc:
            if isinstance(request, SpawnAgent):
                _log.warning("Host SDK spawn refused (reason=unavailable): %s", exc)
            raise
        if (
            isinstance(request, SpawnAgent)
            and isinstance(result, HostSDKRefusal)
            and result.reason in {"unauthorized", "unavailable"}
        ):
            _log.warning("Host SDK spawn refused (reason=%s)", result.reason)
        return result

    def _require_active(self, launch: LaunchSession) -> None:
        with self._writes.local_turn_transaction(launch.agent, write=False) as (conn, state):
            if not state.writable:
                raise NotCurrentHostError("Provider tools require the active local host")
            self._require_registered(launch, conn)

    def _require_registered(self, launch: LaunchSession, _conn: Connection) -> None:
        """Admit a caller whose process is still registered; its agent's host is checked apart."""
        if self._launched.get(launch.process.pid) is not launch:
            raise UnverifiedCallerError("Provider process no longer has a live SDK registration")

    def _claim_authorizer(
        self, launch: LaunchSession, peer: OwnedProcess
    ) -> Callable[[Connection], None]:
        def authorize(conn: Connection) -> None:
            if self._authenticate(peer) is not launch:
                raise UnverifiedCallerError("SDK caller is no longer live")
            self._require_registered(launch, conn)

        return authorize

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
            return await self._capability(launch, peer, request)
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
        except _UNAUTHORIZED_ERRORS:
            return HostSDKRefusal(reason="unauthorized")
        except ShellNotFoundError:
            return HostSDKRefusal(reason="shell_not_found")
        except ShellExpiredError:
            return HostSDKRefusal(reason="shell_expired")
        except AmbiguousAgentAliasError as exc:
            return HostSDKRefusal(reason="ambiguous_alias", candidates=exc.candidates)
        except (AgentNumberConflictError, OperationKeyConflictError):
            return HostSDKRefusal(reason="operation_conflict")
        except _UNAVAILABLE_ERRORS:
            return HostSDKRefusal(reason="unavailable")
        except ValueError:
            return HostSDKRefusal(reason="invalid_request")
