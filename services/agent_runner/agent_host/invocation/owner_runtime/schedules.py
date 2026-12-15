import asyncio
import logging
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from base.agents.inbox.owner_write import AgentFrozenError, NotCurrentOwnerError
from base.cluster.authority.peer_contract.trust import ClusterTrust, body_digest
from base.daemon.schedules.occurrence import OccurrenceKey
from base.host.env.agent_env import OWNER_SCHEDULE_SDK_SOCKET_ENV
from base.native_process.process_control import ProcessControl
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.wake.schedule_manager.owner_local import (
    OwnerScheduleConfigurationError,
    OwnerScheduleRunner,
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
from .machine_schedules import MachineScheduleHost
from .owner_sdk import OwnerSDKServer
from .peer.machine_peer import MachineSchedulePeer, MachineScheduleReceiptUnavailableError
from .peer.machine_peer_wire import MachineScheduleGrant, verify_machine_schedule_grant
from .schedule_wakes import ScheduleWakeDelivery

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ScheduleLaunch:
    interpreter: Path
    environment: Mapping[str, str]
    process_control: ProcessControl
    node_home: Path
    effective_uid: int


def start_schedule_tasks(
    tasks: asyncio.TaskGroup,
    writes: OwnerLocalWrites,
    config: NodeConfig,
    launch: ScheduleLaunch,
    now: Callable[[], datetime],
    workspaces: Mapping[UUID, Path],
    stop: asyncio.Event,
    *,
    delivery: AgentMessageDelivery | None,
    sdk: OwnerSDKServer | None,
    machine_peer: MachineSchedulePeer | None,
) -> None:
    wake_delivery = ScheduleWakeDelivery(writes, delivery)
    environment = dict(launch.environment)
    environment[OWNER_SCHEDULE_SDK_SOCKET_ENV] = "" if sdk is None else str(sdk.path)
    if not environment.get("MEIVA_MACHINE_NAME", "").strip():
        environment["MEIVA_MACHINE_NAME"] = config.node
    launch = replace(launch, environment=environment)
    enabled = {
        entry.agent: entry.schedule_script_digests
        for entry in config.agents
        if entry.enable_schedules and entry.agent in workspaces
    }
    if config.machine_schedules is not None:
        machine, workspace = _machine_runner(
            wake_delivery,
            config.machine_schedules,
            launch,
            now,
            sdk=sdk,
            machine_peer=machine_peer,
            peer=config.peer,
        )
        _ = tasks.create_task(_run_schedules(machine, config.node, workspace, stop, config.poll_s))
    if not enabled:
        return

    def permit(agent: UUID, schedule_id: int, digest: str) -> bool:
        return enabled[agent].get(str(schedule_id)) == digest

    runner = OwnerScheduleRunner[UUID](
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
    for agent in enabled:
        _ = tasks.create_task(_run_schedules(runner, agent, workspaces[agent], stop, config.poll_s))


def _machine_runner(
    wake_delivery: ScheduleWakeDelivery,
    config: MachineSchedulesConfig,
    launch: ScheduleLaunch,
    now: Callable[[], datetime],
    *,
    sdk: OwnerSDKServer | None,
    machine_peer: MachineSchedulePeer | None,
    peer: PeerConfig | None,
) -> tuple[OwnerScheduleRunner[str], Path]:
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
            raise OwnerScheduleConfigurationError("machine schedule has no approved secret file")
        try:
            return read_schedule_secret_env(
                path, home=launch.node_home, owner_uid=launch.effective_uid
            )
        except (OSError, ValueError):
            raise OwnerScheduleConfigurationError(
                "machine schedule secret file is invalid"
            ) from None

    return OwnerScheduleRunner(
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
    ), workspace


def _schedule_registration[Owner: UUID | str](
    sdk: OwnerSDKServer | None,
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
    runner: OwnerScheduleRunner[Owner],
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
        except (AgentFrozenError, NotCurrentOwnerError, OwnerScheduleConfigurationError) as exc:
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
