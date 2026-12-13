import asyncio
import os
import stat
from collections.abc import AsyncGenerator, Generator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from sqlite3 import Connection, Error
from tempfile import TemporaryDirectory

import psutil

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    NotCurrentOwnerError,
    OperationKey,
    OperationKeyConflictError,
)
from base.agents.incarnation.owner_sdk import (
    OWNER_SDK_FRAME_LIMIT,
    OWNER_SDK_REQUEST,
    CallerIdentity,
    IdentifyCaller,
    OwnerSDKRefusal,
    SendAccepted,
)
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.host.boundary.untyped import object_of
from base.native_process.ownership import OwnedProcess
from base.native_process.root_control.client import RootClientError, UnixPeerSocket, peer_pid
from base.paths import run_dir
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn import require_running_claim
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerTurnInput
from services.agent_runner.agent_host.invocation.provider.owner_turn import (
    OwnerHarnessConfig,
    OwnerToolLaunch,
)

_REQUEST_TIMEOUT = 3.0


class _UnverifiedCallerError(PermissionError): ...


@dataclass(frozen=True, slots=True)
class _Launch:
    process: OwnedProcess
    turn: OwnerTurnInput
    workspace: Path

    def require_claim(self, conn: Connection, generation: int) -> None:
        if generation != self.turn.generation:
            raise NotCurrentOwnerError("Provider tool belongs to a superseded owner")
        claim = require_running_claim(conn, self.turn)
        if claim.cancel_requested:
            raise _UnverifiedCallerError("Provider turn has a stop request")


class OwnerSDKServer:
    def __init__(
        self,
        path: Path,
        interpreter: Path,
        owner_pid: int,
        writes: OwnerLocalWrites,
        delivery: AgentMessageDelivery | None,
        aliases: LegacyAgentAliases | None = None,
    ) -> None:
        self.path = path
        self.interpreter = interpreter
        self._owner = OwnedProcess.capture(psutil.Process(owner_pid))
        self._writes = writes
        self._delivery = delivery
        self._aliases = aliases
        self._launched: dict[int, _Launch] = {}

    def tools(self, turn: OwnerTurnInput, config: OwnerHarnessConfig) -> OwnerToolLaunch:
        return OwnerToolLaunch(
            self.path, self.interpreter, partial(self._register, turn, config.workspace)
        )

    @contextmanager
    def _register(
        self, turn: OwnerTurnInput, workspace: Path, cli_pid: int | None
    ) -> Generator[None]:
        if cli_pid is None or cli_pid in self._launched:
            raise _UnverifiedCallerError("Provider did not expose a distinct local process")
        process = psutil.Process(cli_pid)
        provider = OwnedProcess.capture(process)
        if not any(
            parent.pid == self._owner.pid and self._owner.birth_matches(parent)
            for parent in process.parents()
        ):
            raise _UnverifiedCallerError("Provider process is outside this owner")
        self._launched[cli_pid] = _Launch(provider, turn, workspace)
        try:
            yield
        finally:
            del self._launched[cli_pid]

    def _authenticate(self, peer: OwnedProcess) -> _Launch:
        process = psutil.Process(peer.pid)
        if not peer.birth_matches(process):
            raise _UnverifiedCallerError("Peer identity changed during the request")
        for candidate in (process, *process.parents()):
            launch = self._launched.get(candidate.pid)
            if launch is not None and launch.process.birth_matches(candidate):
                return launch
        raise _UnverifiedCallerError("Peer has no live provider registration")

    def _dispatch(
        self, launch: _Launch, line: bytes
    ) -> CallerIdentity | SendAccepted | OwnerSDKRefusal:
        request = OWNER_SDK_REQUEST.validate_json(line)
        agent = launch.turn.inbound.receipt.agent
        if isinstance(request, IdentifyCaller):
            self._require_active(launch)
            alias = None if self._aliases is None else self._aliases.by_agent.get(agent)
            return CallerIdentity(agent=agent, workspace=launch.workspace, alias=alias)
        if self._delivery is None:
            raise NotCurrentOwnerError("This owner has no agent delivery configured")
        target = request.target
        if isinstance(target, int):
            target = None if self._aliases is None else self._aliases.by_alias.get(target)
            if target is None:
                self._require_active(launch)
                return OwnerSDKRefusal(reason="unknown_alias")
        _ = self._delivery.enqueue(
            agent,
            target,
            OperationKey(request.operation_key),
            request.content,
            kind="chat",
            authorize_source=launch.require_claim,
        )
        return SendAccepted()

    def _require_active(self, launch: _Launch) -> None:
        agent = launch.turn.inbound.receipt.agent
        with self._writes.local_turn_transaction(agent, write=False) as (conn, state):
            if not state.writable:
                raise NotCurrentOwnerError("Provider tools require the active local owner")
            launch.require_claim(conn, state.placement.generation)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            response = await self._reply(reader, writer)
            writer.write(response.model_dump_json().encode() + b"\n")
            await writer.drain()
        except OSError:
            return
        finally:
            writer.close()

    async def _reply(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> CallerIdentity | SendAccepted | OwnerSDKRefusal:
        try:
            transport = object_of(writer.get_extra_info, "socket")
            if not isinstance(transport, UnixPeerSocket):
                return OwnerSDKRefusal(reason="unauthorized")
            peer = OwnedProcess.capture(psutil.Process(peer_pid(transport)))
            line = await asyncio.wait_for(reader.readline(), timeout=_REQUEST_TIMEOUT)
            if not line.endswith(b"\n") or len(line) > OWNER_SDK_FRAME_LIMIT:
                return OwnerSDKRefusal(reason="invalid_request")
            return self._dispatch(self._authenticate(peer), line)
        except (psutil.Error, RootClientError, _UnverifiedCallerError):
            return OwnerSDKRefusal(reason="unauthorized")
        except OperationKeyConflictError:
            return OwnerSDKRefusal(reason="operation_conflict")
        except (AgentFrozenError, NotCurrentOwnerError, Error, OSError, RuntimeError):
            return OwnerSDKRefusal(reason="unavailable")
        except ValueError:
            return OwnerSDKRefusal(reason="invalid_request")


def owner_sdk_socket_path(home: Path, lifetime: AsyncExitStack) -> Path:
    path = run_dir(home) / "owner-sdk.sock"
    if len(os.fsencode(path)) < 104:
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
