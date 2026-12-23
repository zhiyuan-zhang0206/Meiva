import asyncio
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import UUID, uuid4

import httpx

from base.api_contracts.agent_contract import Harness
from base.api_contracts.harness.values import AttachedRunStatus
from base.api_contracts.host.agent_roster import RosterAgent
from base.clock.tests.fakes import system_clock
from base.daemon.http_transport import start_daemon_http
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_hosts,
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    HostScopeCheck,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import (
    BirthRequest,
    ManagedBirthService,
    ManagedBirthState,
    prepare_managed_birth,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.lifecycle_capability import (
    LifecycleAccess,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedTurns,
    background,
    recorded_schedule_engine,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    NodeConfig,
    read_config,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import ensure_host_db
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import HostLocalAPI
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provider_settings import CheckModel
from meiva_meta_harness.agent_host.invocation.host_runtime.provision import (
    ensure_placement_directory,
    provision,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
    agent_row,
    route_row,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry_store import upsert_rows
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.session_fixture import (
    FixtureSession,
    FixtureSessionDriver,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    ReadPeerDirectory,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.turn_calls import (
    TurnCancelPort,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
    WorkerIdentity,
    worker_identity,
)
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal, host_admits
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.fleet.agents.agent_calls import AgentPeerCalls
from meiva_meta_harness.fleet.agents.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from meiva_meta_harness.fleet.aliases import FleetAliasSync
from meiva_meta_harness.fleet.user.directory import PeerDirectory
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.fleet.user.user_wire import (
    USER_DIRECTORY_PATH,
    USER_ROSTER_PATH,
)

CROSS_CHILD_ONE = UUID("0190a000-0000-7000-8000-000000000101")
CROSS_CHILD_TWO = UUID("0190a000-0000-7000-8000-000000000102")
CROSS_PARENT_ALIAS = 305
type _BirthHarness = Literal[Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY]


class _NoWake:
    def wake(self, agent: UUID) -> None:
        pass


async def _no_attached_status(_agent: UUID, _authorize: HostScopeCheck) -> AttachedRunStatus | None:
    return None


async def _nothing_unnamed() -> tuple[UUID, ...]:
    return ()


def alone_alias_at_birth(fleet: FleetAliasStore) -> Callable[[UUID], Awaitable[int | None]]:
    """What a host with no peers does at birth: claim the alias itself."""

    async def claim(agent: UUID) -> int | None:
        sync = FleetAliasSync(
            fleet,
            exchange=None,
            peers=frozenset(),
            unnamed=_nothing_unnamed,
            new_claim_id=lambda: uuid4().hex,
        )
        return await sync.alias_at_birth(agent)

    return claim


def fixture_fleet(state_dir: Path, *known: tuple[UUID, int], node: str = "mini") -> FleetAliasStore:
    """The alias store of host `node`, holding the `known` settled aliases."""
    database = ensure_host_db(state_dir)
    store = FleetAliasStore(database, node, darwin=False, timeout_s=2, clock=time.time)
    store.record(dict(known))
    return store


def capability_bridge(
    *,
    state_dir: Path,
    local_node: str,
    writes: HostLocalWrites,
    provider_roster: Mapping[UUID, Harness],
    turns: TurnCancelPort,
    clock: Callable[[], datetime],
    allocate_uuid: Callable[[], UUID],
    fleet: FleetAliasStore | None = None,
    entries: Mapping[UUID, AgentConfig] | None = None,
    birth_service: ManagedBirthService | None = None,
    agent_calls: AgentPeerCalls | None = None,
    send_schedule_message: Callable[[UUID, str, str], None] | None = None,
    lifecycle: LifecycleAccess | None = None,
    peer_directory: ReadPeerDirectory | None = None,
    projection: ProjectionReader | None = None,
) -> HostExternalMcpBridge:
    db = ensure_host_db(state_dir)
    return HostExternalMcpBridge(
        peer_directory=peer_directory,
        host_db_path=db,
        schedule_engine=recorded_schedule_engine(db, state_dir.parent, clock),
        default_timezone="UTC",
        local_node=local_node,
        darwin=False,
        clock=clock,
        allocate_uuid=allocate_uuid,
        hub=EventHub(clock=clock),
        writes=writes,
        provider_roster=provider_roster,
        entries={} if entries is None else entries,
        fleet=fixture_fleet(state_dir, node=local_node) if fleet is None else fleet,
        delivery=turns,
        attached_run_status=AttachedRunStatusReader(writes, lambda _agent: None),
        birth_service=birth_service,
        agent_calls=agent_calls,
        message_delivery=None if agent_calls is None else agent_calls.delivery,
        send_schedule_message=send_schedule_message,
        lifecycle=LifecycleAccess() if lifecycle is None else lifecycle,
        projection=ProjectionReader(writes, now=clock) if projection is None else projection,
    )


def fixture_registry(home: Path) -> HostRegistry:
    return HostRegistry(
        home.resolve(), darwin=False, now=lambda: datetime(2026, 12, 17, tzinfo=UTC)
    )


def birth_fixture(path: Path) -> tuple[BirthRequest, AgentConfig]:
    home = path / "node"
    home.mkdir()
    root = home / "workspaces"
    root.mkdir()
    workspace = root / "prior"
    workspace.mkdir()
    (home / ".claude").mkdir(exist_ok=True)
    (home / ".codex").mkdir(exist_ok=True)
    old_agent = AgentConfig(
        agent=AGENT,
        workspace=workspace,
        activate=True,
        host_node="mini",
    )
    config = HostConfig(
        node="mini",
        cluster=CLUSTER,
        agents=[old_agent],
        claude=Path("/usr/bin/false"),
        port=45678,
    )
    config_path = home / "node.json"
    bootstrap = config.model_dump_json(include=set(NodeConfig.model_fields))
    _ = config_path.write_text(bootstrap)
    fixture_registry(home).seed(source_sha256="0" * 64, agents=[old_agent])
    return BirthRequest(home, config_path, root, None), old_agent


def managed_birth_state(
    root: Path,
    *,
    with_profiles: bool = True,
    meiva_harness_executable: Path | None = None,
) -> tuple[BirthRequest, ManagedBirthState, AgentConfig]:
    root.mkdir(parents=True, exist_ok=True)
    request, parent = birth_fixture(root)
    workspace = root / "child-workspaces"
    workspace.mkdir(mode=0o700)
    node = read_config(request.config, home=request.home).model_copy(
        update={
            "codex": Path("/usr/bin/false").resolve(),
            "meiva_harness_executable": meiva_harness_executable,
            "workspace_root": workspace,
            "enable_sdk": True,
        }
    )
    registry = fixture_registry(request.home)
    prepared = prepare_managed_birth(node, registry=registry, meiva_home=request.home)
    assert prepared is not None
    profiles = prepared.profiles if with_profiles else ()
    return request, ManagedBirthState(prepared.config, profiles, registry), parent


def write_host_config(request: BirthRequest, config: HostConfig) -> None:
    """Persist a test bootstrap `host.json` and refresh the configured registry rows."""
    bootstrap = config.model_dump_json(include=set(NodeConfig.model_fields))
    _ = request.config.write_text(bootstrap)
    registry = fixture_registry(request.home)
    with registry.write() as conn:
        _ = upsert_rows(
            conn,
            [
                *(agent_row(entry, "configured") for entry in config.agents),
                *(route_row(route) for route in config.routes),
            ],
        )


def birth_writer(request: BirthRequest, config: HostConfig) -> HostLocalWrites:
    agents = request.home / "state" / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(
        agents,
        agents.parent / "host.db",
        CLUSTER,
        frozenset({"mini"}),
        "mini",
        False,
        2,
        Lock(),
    )
    record_hosts(
        node.host_db,
        node.local_node,
        *((entry.agent, entry.host_node) for entry in (*config.agents, *config.routes)),
    )
    return HostLocalWrites(node, lambda _principal, _agent: True, _NoWake())


def _peer_nonces() -> Callable[[], str]:
    seq = count(1)
    return lambda: f"nonce-{next(seq)}"


@dataclass(slots=True)
class PeerNodeFixture:
    name: str
    home: Path
    writes: HostLocalWrites
    delivery: AgentMessageDelivery
    birth: ManagedBirthService
    turns: RecordedTurns
    activity: UserActivity
    roster: dict[UUID, Harness]
    active: set[UUID]
    calls: AgentPeerCalls
    fleet: FleetAliasStore
    now_box: list[datetime]
    directory: ReadPeerDirectory


def _make_peer_config(
    root: Path,
    *,
    name: str,
    peer_name: str,
    now: datetime,
    include_parent: bool,
    harness: _BirthHarness = Harness.CLAUDE_CODE,
) -> tuple[Path, HostConfig]:
    del now, harness, peer_name
    home = root / name
    home.mkdir()
    (home / ".claude").mkdir(mode=0o700)
    (home / ".codex").mkdir(mode=0o700)
    child_workspaces = home / "child-workspaces"
    child_workspaces.mkdir(mode=0o700)
    agents: list[AgentConfig] = []
    if include_parent:
        parent_ws = home / "parent-workspace"
        parent_ws.mkdir(mode=0o700)
        agents.append(
            AgentConfig(
                agent=AGENT,
                workspace=parent_ws,
                activate=True,
                host_node=name,
            )
        )
    executable = Path("/usr/bin/false").resolve()
    config = HostConfig(
        node=name,
        cluster=CLUSTER,
        agents=agents,
        claude=executable,
        codex=executable,
        workspace_root=child_workspaces,
        port=45678 if name == "mini" else 45679,
        enable_sdk=True,
    )
    return home, config


def _activate_hosted(writes: HostLocalWrites, entry: AgentConfig) -> None:
    """Activate a newborn here and record its host, as the registry of a real birth does."""
    _ = ensure_placement_directory(writes, entry.agent)
    writes.activate(entry.agent)
    record_local(writes.node.host_db, writes.node.local_node, entry.agent)


async def _start_peer_node(
    stack: AsyncExitStack,
    tmp_path: Path,
    *,
    name: str,
    peer_name: str,
    now: datetime,
    exchange: AgentMessagePeerExchange,
    urls: dict[str, httpx.URL],
    include_parent: bool,
    allocated_ids: tuple[UUID, ...],
    check_model: CheckModel | None = None,
) -> PeerNodeFixture:
    home, config = _make_peer_config(
        tmp_path,
        name=name,
        peer_name=peer_name,
        now=now,
        include_parent=include_parent,
    )
    state = prepare_managed_birth(config, registry=fixture_registry(home), meiva_home=home)
    assert state is not None
    agents_dir = home / "state" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    user = OriginPrincipal(f"user:{CLUSTER}")
    active: set[UUID] = set()
    writes = HostLocalWrites(
        HostLocalNode(
            agents_dir,
            agents_dir.parent / "host.db",
            CLUSTER,
            frozenset({name, peer_name}),
            name,
            False,
            2,
            Lock(),
        ),
        lambda principal, agent: agent in active and host_admits(principal, user=user),
        _NoWake(),
    )
    record_hosts(
        writes.node.host_db,
        name,
        *((entry.agent, entry.host_node) for entry in (*state.config.agents, *state.config.routes)),
    )
    known = ((AGENT, CROSS_PARENT_ALIAS),) if include_parent else ()
    fleet = fixture_fleet(home / "state", *known, node=name)
    provisioned = provision(writes, state.config, home=home, user_home=home)
    active.update(provisioned.local_agents)
    roster: dict[UUID, Harness] = {
        entry.agent: entry.harness for entry in state.config.agents if entry.agent in active
    }
    identities: dict[UUID, WorkerIdentity] = {}

    async def register(entry: AgentConfig) -> None:
        worker = worker_identity(entry)
        assert worker is not None
        _activate_hosted(writes, entry)
        roster[entry.agent] = entry.harness
        identities[entry.agent] = worker
        active.add(entry.agent)

    now_box = [now]
    ids = iter(allocated_ids)
    birth = ManagedBirthService(
        state,
        writes,
        fleet,
        alone_alias_at_birth(fleet),
        lambda: now_box[0],
        lambda: next(ids),
        register,
        asyncio.Event(),
        active=active,
        peer_nodes=frozenset({peer_name}),
        check_model=check_model,
        current_harness=roster.get,
    )
    directory = PeerDirectory(exchange, name, frozenset({peer_name}))
    delivery = AgentMessageDelivery(writes, locator=directory, exchange=exchange)

    turns = RecordedTurns()
    activity = UserActivity(
        writes,
        roster,
        fleet.alias,
        background(),
        {},
        identities,
        running_turn_id=turns.running_turn_id,
    )

    idle_delivery = DeliveryService(
        writes,
        system_clock(),
        FixtureSessionDriver(FixtureSession()),
        mint_selection=_peer_nonces(),
    )
    calls = AgentPeerCalls(
        writes,
        idle_delivery,
        _peer_nonces(),
        delivery,
        exchange=exchange,
        remote_birth=birth.create_remote_child,
        external_birth=birth.create_external_child,
        read_attached_status=_no_attached_status,
        projection=ProjectionReader(writes, now=lambda: now_box[0]),
    )

    async def no_user(*_args: object) -> tuple[int, bytes, str]:
        raise AssertionError("the birth fixture serves no user calls")

    async def agent_rows() -> tuple[RosterAgent, ...]:
        return tuple(
            RosterAgent(
                agent=agent,
                alias=fleet.alias(agent),
                harness=roster[agent].value,
                node=name,
                label=None,
                display_to_user=True,
                last_active_at=None,
            )
            for agent in sorted(active)
            if agent in roster
        )

    relay = UserRelay(
        HostLocalAPI(
            writes=writes,
            apply=no_user,
            local_agents=lambda: tuple(active),
            activity=activity.read,
            local_children=activity.children,
            workers=identities,
            agent_rows=agent_rows,
        ),
        exchange=None,
        peer_nodes=frozenset({peer_name}),
    )
    server = await start_daemon_http(
        host="127.0.0.1",
        port=0,
        health_response=lambda: (200, b"{}"),
        extra_routes={
            ("POST", AGENT_MESSAGE_PEER_PATH): agent_message_peer_route(
                delivery, agent_call=calls.peer_handler()
            ),
            ("POST", USER_DIRECTORY_PATH): relay.receive_directory,
            ("POST", USER_ROSTER_PATH): relay.receive_roster,
        },
    )
    _ = await stack.enter_async_context(server)
    address = object_of(server.sockets[0].getsockname)
    match address:
        case (str() as host, int() as port):
            urls[name] = httpx.URL(f"http://{host}:{port}")
        case _:
            raise AssertionError("fixture server did not bind IPv4")
    return PeerNodeFixture(
        name,
        home,
        writes,
        delivery,
        birth,
        turns,
        activity,
        roster,
        active,
        calls,
        fleet,
        now_box,
        directory,
    )


@asynccontextmanager
async def two_node_birth_cluster(
    tmp_path: Path, *, air_checks: CheckModel | None = None
) -> AsyncGenerator[tuple[PeerNodeFixture, PeerNodeFixture]]:
    now = datetime(2026, 12, 13, tzinfo=UTC)
    urls: dict[str, httpx.URL] = {}
    async with AsyncExitStack() as stack:
        http = await stack.enter_async_context(httpx.AsyncClient(timeout=5, trust_env=False))
        exchange = AgentMessagePeerExchange(http, urls.__getitem__)
        mini = await _start_peer_node(
            stack,
            tmp_path,
            name="mini",
            peer_name="air",
            now=now,
            exchange=exchange,
            urls=urls,
            include_parent=True,
            allocated_ids=(),
        )
        air = await _start_peer_node(
            stack,
            tmp_path,
            name="air",
            peer_name="mini",
            now=now,
            exchange=exchange,
            urls=urls,
            include_parent=False,
            allocated_ids=(CROSS_CHILD_ONE, CROSS_CHILD_TWO),
            check_model=air_checks,
        )
        yield mini, air
