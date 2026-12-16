import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from sqlite3 import Connection
from typing import Literal, Protocol
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from base.agents.inbox.host_write import AgentFrozenError, NotCurrentHostError
from base.api_contracts.web.schedules import TriggerKind
from base.cluster.authority.peer_contract.trust import ClusterTrust, body_digest
from base.daemon.health import RouteHandler
from base.daemon.schedules.occurrence import OccurrenceKey
from base.host.env.agent_env import HOST_SCHEDULE_SDK_SOCKET_ENV
from base.native_process.process_control import ProcessControl
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_schedules import (
    HostScheduleEntry,
    HostSchedulesService,
)
from services.agent_runner.agent_host.invocation.host_schedules.contracts import (
    build_external_entry,
)
from services.wake.schedule_manager.host_local import (
    HostScheduleConfigurationError,
    HostScheduleRunner,
)

from .config import (
    MachineSchedulesConfig,
    NodeConfig,
    PeerConfig,
    ScheduleMessageTargets,
    read_node_key,
    read_schedule_secret_env,
    require_external_directory,
)
from .host_sdk import HostSDKServer
from .machine_schedules import MachineScheduleHost
from .peer.listener import PeerRoute
from .peer.machine_peer import MachineSchedulePeer, MachineScheduleReceiptUnavailableError
from .peer.machine_peer_wire import MachineScheduleGrant, verify_machine_schedule_grant
from .peer.peer_worker import PeerWorker
from .schedule_wakes import ScheduleWakeDelivery

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ScheduleLaunch:
    interpreter: Path
    environment: Mapping[str, str]
    process_control: ProcessControl
    node_home: Path
    effective_uid: int


@dataclass(frozen=True, slots=True)
class ScheduleRuntimeHandles:
    machine_host: MachineScheduleHost | None
    machine_runner: HostScheduleRunner[str] | None
    machine_workspace: Path | None
    agent_runner: HostScheduleRunner[UUID] | None
    agent_workspaces: Mapping[UUID, Path]


class _ExternalRecordLike(Protocol):
    @property
    def id(self) -> int: ...
    @property
    def name(self) -> str: ...
    @property
    def description(self) -> str | None: ...
    @property
    def trigger_kind(self) -> TriggerKind: ...
    @property
    def enabled(self) -> bool: ...
    @property
    def status(self) -> str: ...
    @property
    def last_error(self) -> str | None: ...
    @property
    def created_at(self) -> str: ...
    @property
    def updated_at(self) -> str: ...
    @property
    def machine(self) -> str: ...
    @property
    def creator_alias(self) -> int | None: ...
    @property
    def run_at(self) -> str | None: ...
    @property
    def cron_expr(self) -> str | None: ...
    @property
    def interval_seconds(self) -> int | None: ...
    @property
    def timezone(self) -> str: ...
    @property
    def timeout_seconds(self) -> int: ...
    @property
    def next_launch_at(self) -> str | None: ...


class _ExternalStoreLike(Protocol):
    def list_schedules(self, conn: Connection) -> Sequence[_ExternalRecordLike]: ...

    def get_schedule(self, conn: Connection, schedule_id: int) -> _ExternalRecordLike | None: ...


class _ExternalBridgeLike(Protocol):
    @property
    def schedule_store(self) -> _ExternalStoreLike: ...

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]: ...

    def manage_schedule(self, schedule_id: int, action: str) -> Awaitable[dict[str, object]]: ...


@dataclass(frozen=True, slots=True)
class _ExternalScheduleAdapter:
    host: str
    bridge: _ExternalBridgeLike

    def _to_entry(self, rec: _ExternalRecordLike) -> HostScheduleEntry:
        return build_external_entry(
            self.host,
            schedule_id=rec.id,
            name=rec.name,
            description=rec.description,
            trigger_kind=rec.trigger_kind,
            enabled=rec.enabled,
            status=rec.status,
            last_error=rec.last_error,
            created_at=rec.created_at,
            updated_at=rec.updated_at,
            machine=rec.machine,
            creator_alias=rec.creator_alias,
            run_at=rec.run_at,
            cron_expr=rec.cron_expr,
            interval_seconds=rec.interval_seconds,
            timezone=rec.timezone,
            timeout_seconds=rec.timeout_seconds,
            next_launch_at=rec.next_launch_at,
        )

    async def list_entries(self) -> tuple[HostScheduleEntry, ...]:
        def _load() -> tuple[HostScheduleEntry, ...]:
            with self.bridge.open_db(read_only=True) as conn:
                return tuple(
                    self._to_entry(rec) for rec in self.bridge.schedule_store.list_schedules(conn)
                )

        return await asyncio.to_thread(_load)

    async def get_entry(self, schedule_id: int) -> HostScheduleEntry | None:
        def _load() -> HostScheduleEntry | None:
            with self.bridge.open_db(read_only=True) as conn:
                rec = self.bridge.schedule_store.get_schedule(conn, schedule_id)
                return None if rec is None else self._to_entry(rec)

        return await asyncio.to_thread(_load)

    async def manage_entry(
        self, schedule_id: int, action: Literal["enable", "disable", "cancel", "run_now"]
    ) -> HostScheduleEntry:
        _ = await self.bridge.manage_schedule(schedule_id, action)
        updated = await self.get_entry(schedule_id)
        if updated is None:
            raise LookupError(f"Unknown schedule_id: {schedule_id}")
        return updated


def build_host_schedule_service(
    *,
    writes: HostLocalWrites,
    config: NodeConfig,
    launch: ScheduleLaunch,
    now: Callable[[], datetime],
    workspaces: Mapping[UUID, Path],
    delivery: AgentMessageDelivery | None,
    sdk: HostSDKServer | None,
    peer: PeerWorker | None,
    agents: Callable[[], Sequence[UUID]],
    agent_alias: Callable[[UUID], int | None],
    external_bridge: _ExternalBridgeLike,
    spawn_task: Callable[[Coroutine[object, object, None]], object],
) -> tuple[ScheduleRuntimeHandles, HostSchedulesService]:
    handles = build_schedule_runtimes(
        writes,
        config,
        launch,
        now,
        workspaces,
        delivery=delivery,
        sdk=sdk,
        machine_peer=None if peer is None else peer.machine,
    )
    endpoints: frozenset[str] = (
        frozenset() if peer is None or peer.endpoints is None else frozenset(peer.endpoints)
    )
    service = HostSchedulesService(
        node=config.node,
        read_trust=writes.read_membership_snapshot,
        clock=now,
        writes=writes,
        agents=agents,
        agent_alias=agent_alias,
        machine_host=handles.machine_host,
        machine_runner=handles.machine_runner,
        machine_workspace=handles.machine_workspace,
        agent_runner=handles.agent_runner,
        agent_workspaces=handles.agent_workspaces,
        external=_ExternalScheduleAdapter(config.node, external_bridge),
        spawn_task=spawn_task,
    ).with_peer(None if peer is None else peer.exchange, endpoints)
    return handles, service


def host_schedule_peer_routes(service: HostSchedulesService) -> tuple[PeerRoute, ...]:
    if service.peer is None:
        return ()
    path, handler, limit = service.peer.route_spec()
    return (PeerRoute(path, handler, limit),)


def start_host_schedules(
    tasks: asyncio.TaskGroup,
    writes: HostLocalWrites,
    config: NodeConfig,
    launch: ScheduleLaunch,
    now: Callable[[], datetime],
    workspaces: Mapping[UUID, Path],
    stop: asyncio.Event,
    *,
    delivery: AgentMessageDelivery | None,
    sdk: HostSDKServer | None,
    peer: PeerWorker | None,
    agents: Callable[[], Sequence[UUID]],
    agent_alias: Callable[[UUID], int | None],
    external_bridge: _ExternalBridgeLike,
) -> tuple[dict[tuple[str, str], RouteHandler], tuple[PeerRoute, ...]]:
    handles, service = build_host_schedule_service(
        writes=writes,
        config=config,
        launch=launch,
        now=now,
        workspaces=workspaces,
        delivery=delivery,
        sdk=sdk,
        peer=peer,
        agents=agents,
        agent_alias=agent_alias,
        external_bridge=external_bridge,
        spawn_task=tasks.create_task,
    )
    start_built_schedule_tasks(tasks, handles, config=config, stop=stop)
    return service.routes(), host_schedule_peer_routes(service)


def start_built_schedule_tasks(
    tasks: asyncio.TaskGroup,
    handles: ScheduleRuntimeHandles,
    *,
    config: NodeConfig,
    stop: asyncio.Event,
) -> None:
    if handles.machine_runner is not None and handles.machine_workspace is not None:
        _ = tasks.create_task(
            _run_schedules(
                handles.machine_runner,
                config.node,
                handles.machine_workspace,
                stop,
                config.poll_s,
            )
        )
    if handles.agent_runner is not None:
        for agent, workspace in handles.agent_workspaces.items():
            _ = tasks.create_task(
                _run_schedules(handles.agent_runner, agent, workspace, stop, config.poll_s)
            )


def build_schedule_runtimes(
    writes: HostLocalWrites,
    config: NodeConfig,
    launch: ScheduleLaunch,
    now: Callable[[], datetime],
    workspaces: Mapping[UUID, Path],
    *,
    delivery: AgentMessageDelivery | None,
    sdk: HostSDKServer | None,
    machine_peer: MachineSchedulePeer | None,
) -> ScheduleRuntimeHandles:
    wake_delivery = ScheduleWakeDelivery(writes, delivery)
    environment = dict(launch.environment)
    environment[HOST_SCHEDULE_SDK_SOCKET_ENV] = "" if sdk is None else str(sdk.path)
    if not environment.get("MEIVA_MACHINE_NAME", "").strip():
        environment["MEIVA_MACHINE_NAME"] = config.node
    launch = replace(launch, environment=environment)
    enabled = {
        entry.agent: entry.schedule_script_digests
        for entry in config.agents
        if entry.enable_schedules and entry.agent in workspaces
    }
    machine_host: MachineScheduleHost | None = None
    machine_runner: HostScheduleRunner[str] | None = None
    machine_workspace: Path | None = None
    if config.machine_schedules is not None:
        machine_host, machine_runner, machine_workspace = _machine_runner(
            wake_delivery,
            config.machine_schedules,
            launch,
            now,
            sdk=sdk,
            machine_peer=machine_peer,
            peer=config.peer,
        )
    if not enabled:
        return ScheduleRuntimeHandles(
            machine_host=machine_host,
            machine_runner=machine_runner,
            machine_workspace=machine_workspace,
            agent_runner=None,
            agent_workspaces={},
        )

    def permit(agent: UUID, schedule_id: int, digest: str) -> bool:
        return enabled[agent].get(str(schedule_id)) == digest

    runner = HostScheduleRunner[UUID](
        host=writes,
        interpreter=launch.interpreter,
        launch_env=launch.environment,
        process_control=launch.process_control,
        now=now,
        permit_script=permit,
        preserve_unapproved=True,
        send_wake=wake_delivery.agent,
        register_script=_schedule_registration(
            sdk, {entry.agent: entry.schedule_message_targets for entry in config.agents}
        ),
    )
    return ScheduleRuntimeHandles(
        machine_host=machine_host,
        machine_runner=machine_runner,
        machine_workspace=machine_workspace,
        agent_runner=runner,
        agent_workspaces={agent: workspaces[agent] for agent in enabled},
    )


def start_schedule_tasks(
    tasks: asyncio.TaskGroup,
    writes: HostLocalWrites,
    config: NodeConfig,
    launch: ScheduleLaunch,
    now: Callable[[], datetime],
    workspaces: Mapping[UUID, Path],
    stop: asyncio.Event,
    *,
    delivery: AgentMessageDelivery | None,
    sdk: HostSDKServer | None,
    machine_peer: MachineSchedulePeer | None,
    handles: ScheduleRuntimeHandles | None = None,
) -> ScheduleRuntimeHandles:
    runtime = handles or build_schedule_runtimes(
        writes,
        config,
        launch,
        now,
        workspaces,
        delivery=delivery,
        sdk=sdk,
        machine_peer=machine_peer,
    )
    if runtime.machine_runner is not None and runtime.machine_workspace is not None:
        _ = tasks.create_task(
            _run_schedules(
                runtime.machine_runner,
                config.node,
                runtime.machine_workspace,
                stop,
                config.poll_s,
            )
        )
    if runtime.agent_runner is not None:
        for agent, workspace in runtime.agent_workspaces.items():
            _ = tasks.create_task(
                _run_schedules(runtime.agent_runner, agent, workspace, stop, config.poll_s)
            )
    return runtime


def _machine_runner(
    wake_delivery: ScheduleWakeDelivery,
    config: MachineSchedulesConfig,
    launch: ScheduleLaunch,
    now: Callable[[], datetime],
    *,
    sdk: HostSDKServer | None,
    machine_peer: MachineSchedulePeer | None,
    peer: PeerConfig | None,
) -> tuple[MachineScheduleHost, HostScheduleRunner[str], Path]:
    host = MachineScheduleHost(wake_delivery.writes.node)
    if (
        peer is not None
        and peer.node_key_home is not None
        and config.node_key_file == peer.node_key_file
    ):
        raw_key = peer.read_enrolled_key(home=launch.node_home, owner_uid=launch.effective_uid)
    else:
        raw_key = read_node_key(config.node_key_file, home=launch.node_home)
    key = Ed25519PrivateKey.from_private_bytes(raw_key)
    host.authorize(key.public_key().public_bytes_raw())
    workspace = require_external_directory(config.workspace, home=launch.node_home)

    def permit(_owner: str, schedule_id: int, digest: str) -> bool:
        return config.script_digests.get(str(schedule_id)) == digest

    def resolve(_owner: str, schedule_id: int, _names: tuple[str, ...]) -> Mapping[str, str]:
        path = config.secret_env_files.get(str(schedule_id))
        if path is None:
            raise HostScheduleConfigurationError("machine schedule has no approved secret file")
        try:
            return read_schedule_secret_env(
                path, home=launch.node_home, owner_uid=launch.effective_uid
            )
        except (OSError, ValueError):
            raise HostScheduleConfigurationError(
                "machine schedule secret file is invalid"
            ) from None

    return (
        host,
        HostScheduleRunner(
            host=host,
            interpreter=launch.interpreter,
            launch_env=launch.environment,
            process_control=launch.process_control,
            now=now,
            permit_script=permit,
            preserve_unapproved=True,
            send_wake=wake_delivery.machine,
            resolve_secrets=resolve,
            effects_resolved=None
            if machine_peer is None
            else lambda slot: not machine_peer.has_pending(slot),
            register_script=_schedule_registration(
                sdk, {wake_delivery.writes.node.local_node: config.schedule_message_targets}
            ),
        ),
        workspace,
    )


def _schedule_registration[Owner: UUID | str](
    sdk: HostSDKServer | None,
    approved: Mapping[Owner, ScheduleMessageTargets],
) -> Callable[[Owner, OccurrenceKey, int, int], AbstractContextManager[None]]:
    def register(
        owner: Owner, slot: OccurrenceKey, generation: int, pid: int
    ) -> AbstractContextManager[None]:
        if sdk is None:
            return nullcontext()
        entries = approved[owner].get(slot.schedule_id)
        if entries is None and not sdk.has_schedule_read(owner, slot):
            return nullcontext()
        return sdk.schedule(
            owner, slot, generation, pid, {entry.alias: entry.agent for entry in entries or ()}
        )

    return register


async def _run_schedules[Owner: UUID | str](
    runner: HostScheduleRunner[Owner],
    owner: Owner,
    workspace: Path,
    stop: asyncio.Event,
    poll_s: float,
) -> None:
    last_error: str | None = None
    while not stop.is_set():
        try:
            _ = await asyncio.to_thread(runner.run_due, owner, workspace)
            last_error = None
        except (AgentFrozenError, NotCurrentHostError, HostScheduleConfigurationError) as exc:
            issue = str(exc)
            if issue != last_error:
                _log.warning("Owner-local schedules paused for %s: %s", owner, issue)
                last_error = issue
        with suppress(TimeoutError):
            _ = await asyncio.wait_for(stop.wait(), timeout=poll_s)


def machine_grants(config: NodeConfig, trust: ClusterTrust) -> dict[str, MachineScheduleGrant]:
    grants: dict[str, MachineScheduleGrant] = {}
    routes: set[tuple[str, int, UUID]] = set()
    for document in config.machine_schedule_peer_grants:
        payload, signature = document.evidence()
        grant = verify_machine_schedule_grant(trust, payload, signature)
        route = grant.source, grant.schedule, grant.target
        if config.node not in {grant.source, grant.audience} or route in routes:
            raise ValueError("machine schedule grants must have a unique route involving this node")
        routes.add(route)
        grants[body_digest(payload)] = grant
    return grants


def require_machine_routes(config: NodeConfig, peer: MachineSchedulePeer | None) -> None:
    machine = config.machine_schedules
    if machine is None:
        return
    local = {entry.agent for entry in config.agents}
    for sid, targets in machine.schedule_message_targets.items():
        for target in targets:
            grant = None if peer is None else peer.approved_route(sid, target.agent)
            if (target.agent in local) == (grant is not None):
                raise ValueError(
                    "machine schedule target requires one local or signed remote route"
                )


def send_machine_schedule(
    machine: MachineSchedulePeer,
    exchange: AgentMessagePeerExchange,
    loop: asyncio.AbstractEventLoop,
    slot: OccurrenceKey,
    target: UUID,
    caller_birth: str,
    ordinal: int,
    content: str,
    *,
    timeout_s: float = 5.0,
) -> bool:
    grant = machine.approved_route(slot.schedule_id, target)
    if grant is None:
        return False
    task = asyncio.run_coroutine_threadsafe(
        machine.send(grant, slot, caller_birth, ordinal, content, exchange), loop
    )
    try:
        task.result(timeout=timeout_s)
    except TimeoutError:
        _ = task.cancel()
        raise MachineScheduleReceiptUnavailableError(
            "machine schedule receipt remains unknown"
        ) from None
    return True


def machine_schedule_sender(
    config: NodeConfig,
    peer: PeerWorker | None,
    loop: asyncio.AbstractEventLoop,
    *,
    timeout_s: float = 5.0,
) -> Callable[[OccurrenceKey, UUID, str, int, str], bool] | None:
    machine = None if peer is None else peer.machine
    require_machine_routes(config, machine)
    if peer is None or machine is None:
        return None
    return partial(send_machine_schedule, machine, peer.exchange, loop, timeout_s=timeout_s)
