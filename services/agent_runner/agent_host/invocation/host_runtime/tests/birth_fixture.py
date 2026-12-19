import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import UUID

import httpx

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import OriginPrincipal
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import AttachedRunStatus
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from base.cluster.authority.peer_contract.trust import AgentNumbering
from base.cluster.authority.tests.hosting_fixture import record_hosts, record_local
from base.daemon.http_transport import start_daemon_http
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    HostScopeCheck,
)
from services.agent_runner.agent_host.invocation.host_runtime.birth import (
    BirthRequest,
    ManagedBirthService,
    prepare_managed_birth,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.lifecycle_capability import (
    LifecycleAccess,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.peer import PeerTurns
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    recorded_schedule_engine,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    NodeConfig,
    PeerConfig,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db import ensure_host_db
from services.agent_runner.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.agent_calls import (
    AgentPeerCalls,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.directory import PeerDirectory
from services.agent_runner.agent_host.invocation.host_runtime.peer.user_activity import (
    UserActivity,
    WorkerIdentity,
    managed_worker,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.user_relay import (
    UserRelay,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.user_roster import (
    USER_WORKERS_PEER_PATH,
    UserWorkersPeer,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.user_wire import (
    USER_DIRECTORY_PATH,
)
from services.agent_runner.agent_host.invocation.host_runtime.provision import (
    ensure_placement_directory,
    provision,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
    agent_row,
    route_row,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry_store import upsert_rows
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_projection import ProjectedTurnQuery
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)
from services.agent_runner.external_mcp import EventHub

CROSS_CHILD_ONE = UUID("0190a000-0000-7000-8000-000000000101")
CROSS_CHILD_TWO = UUID("0190a000-0000-7000-8000-000000000102")
CROSS_PARENT_ALIAS = 405
_NUMBERING = AgentNumbering("a" * 64, 1000, (("mini", 0), ("air", 1)))
type _BirthHarness = Literal[Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY]


class _NoWake:
    def wake(self, agent: UUID) -> None:
        pass


async def _no_attached_status(_agent: UUID, _authorize: HostScopeCheck) -> AttachedRunStatus | None:
    return None


class _FixtureEvidence:
    def read_reply(self, query: ProjectedTurnQuery) -> str | None:
        turn = query.turn  # type: ignore[attr-defined]
        return "reply:" + turn.result.provider_turn_id

    def read_work(
        self, query: ProjectedTurnQuery
    ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
        del query
        return None

    def read_input_timestamp(self, query: ProjectedTurnQuery) -> str | None:
        del query
        return None


def _fixture_projection(
    writes: HostLocalWrites,
    resolve: Callable[[UUID, HostTurnResult], Awaitable[str]],
    now_box: list[datetime],
) -> ProjectionReader:
    return ProjectionReader(
        writes,
        evidence=lambda _agent, _conn: _FixtureEvidence(),
        cli_reply=resolve,
        now=lambda: now_box[0],
    )


async def _unavailable_cascade(_cascade: str) -> AttachedRunStatus:
    return "unavailable"


def capability_bridge(
    *,
    state_dir: Path,
    local_node: str,
    writes: HostLocalWrites,
    provider_roster: Mapping[UUID, Harness],
    aliases: LegacyAgentAliases | None,
    turns: PeerTurns,
    clock: Callable[[], datetime],
    allocate_uuid: Callable[[], UUID],
    birth_service: ManagedBirthService | None = None,
    agent_calls: AgentPeerCalls | None = None,
    send_schedule_message: Callable[[UUID, str, str], None] | None = None,
    steps_notify: Callable[[UUID], None] | None = None,
    lifecycle: LifecycleAccess | None = None,
    projection: ProjectionReader | None = None,
) -> HostExternalMcpBridge:
    db = ensure_host_db(state_dir)
    return HostExternalMcpBridge(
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
        aliases=aliases,
        delivery=turns,
        attached_run_status=AttachedRunStatusReader(writes, _unavailable_cascade),
        birth_service=birth_service,
        agent_calls=agent_calls,
        send_schedule_message=send_schedule_message,
        steps_notify=steps_notify,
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
        local_token_file=home / "local-token",
    )
    config_path = home / "node.json"
    bootstrap = NodeConfig.model_validate(
        {key: value for key, value in config.model_dump().items() if key in NodeConfig.model_fields}
    )
    _ = config_path.write_text(bootstrap.model_dump_json(exclude_unset=True))
    fixture_registry(home).seed(source_sha256="0" * 64, agents=[old_agent])
    return BirthRequest(home, config_path, root, None), old_agent


def write_host_config(request: BirthRequest, config: HostConfig) -> None:
    """Persist a test bootstrap `host.json` and refresh the configured registry rows."""
    bootstrap = NodeConfig.model_validate(
        {key: value for key, value in config.model_dump().items() if key in NodeConfig.model_fields}
    )
    _ = request.config.write_text(bootstrap.model_dump_json(exclude_unset=True))
    registry = fixture_registry(request.home)
    with registry.write() as conn:
        _ = upsert_rows(
            conn,
            [
                *(agent_row(entry, "configured") for entry in config.agents),
                *(route_row(route) for route in config.routes),
            ],
            recorded_at=registry.recorded_at(),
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
    turns: HostTurnExecutor
    activity: UserActivity
    known: set[OriginPrincipal]
    active: set[UUID]
    calls: AgentPeerCalls
    workers_peer: UserWorkersPeer
    now_box: list[datetime]


def _make_peer_config(
    root: Path,
    *,
    name: str,
    peer_name: str,
    now: datetime,
    include_parent: bool,
    harness: _BirthHarness = Harness.CLAUDE_CODE,
) -> tuple[Path, HostConfig]:
    del now, harness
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
        agent_numbering=_NUMBERING,
        agents=agents,
        claude=executable,
        codex=executable,
        workspace_root=child_workspaces,
        port=45678 if name == "mini" else 45679,
        local_token_file=home / "local-token",
        peer=PeerConfig(
            port=46678 if name == "mini" else 46679,
            cluster_token_file=home / "cluster-token",
            endpoints={peer_name: "http://127.0.0.1:1"},
        ),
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
    execute_override: Callable[[HostTurnInput], Awaitable[HostTurnResult]] | None = None,
) -> PeerNodeFixture:
    home, config = _make_peer_config(
        tmp_path,
        name=name,
        peer_name=peer_name,
        now=now,
        include_parent=include_parent,
    )
    state = prepare_managed_birth(config, registry=fixture_registry(home), user_home=home)
    assert state is not None
    agents_dir = home / "state" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    known: set[OriginPrincipal] = {
        OriginPrincipal(f"user:{CLUSTER}"),
        *(OriginPrincipal(f"agent:{entry.agent}") for entry in state.config.agents),
    }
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
        lambda principal, agent: agent in active and principal in known,
        _NoWake(),
    )
    record_hosts(
        writes.node.host_db,
        name,
        *((entry.agent, entry.host_node) for entry in (*state.config.agents, *state.config.routes)),
    )
    provisioned = provision(writes, state.config, home=home, user_home=home)
    active.update(provisioned.local_agents)
    roster: dict[UUID, Harness] = {
        entry.agent: entry.harness for entry in state.config.agents if entry.agent in active
    }
    identities: dict[UUID, WorkerIdentity] = {}

    async def register(entry: AgentConfig) -> None:
        assert entry.managed_birth is not None
        worker = managed_worker(entry.managed_birth, entry.model)
        assert worker is not None
        _activate_hosted(writes, entry)
        roster[entry.agent] = entry.harness
        identities[entry.agent] = worker
        known.add(OriginPrincipal(f"agent:{entry.agent}"))
        if entry.managed_birth.parent is not None:
            known.add(OriginPrincipal(f"agent:{entry.managed_birth.parent}"))
        active.add(entry.agent)

    now_box = [now]
    ids = iter(allocated_ids)
    birth = ManagedBirthService(
        state,
        writes,
        provisioned.aliases,
        lambda: now_box[0],
        lambda: next(ids),
        register,
        asyncio.Event(),
        active=active,
    )
    directory = PeerDirectory(exchange, name, frozenset({peer_name}), retry_after_s=0)
    delivery = AgentMessageDelivery(writes, locator=directory)

    async def default_execute(turn: HostTurnInput) -> HostTurnResult:
        return HostTurnResult(
            harness=Harness.CLAUDE_CODE.value,
            session_id="fixture-session",
            provider_turn_id=turn.inbound.content,
            evidence_ref="sealed:" + turn.inbound.content,
            reply_ref="reply:" + turn.inbound.content,
        )

    async def resolve(_agent: UUID, result: HostTurnResult) -> str:
        return "reply:" + result.provider_turn_id

    turns = HostTurnExecutor(
        writes,
        execute_override or default_execute,
        lambda: now_box[0],
        resolve_reply=resolve,
    )
    aliases = (
        LegacyAgentAliases({CROSS_PARENT_ALIAS: AGENT}, {AGENT: CROSS_PARENT_ALIAS})
        if include_parent
        else None
    )
    activity = UserActivity(
        writes,
        roster,
        aliases,
        lambda _agent: (),
        {},
        identities,
        running_inbox=turns.running_inbox,
    )

    def on_remote_child(agent: UUID, alias: int) -> None:
        birth.record_remote_alias(agent, alias)
        known.add(OriginPrincipal(f"agent:{agent}"))

    calls = AgentPeerCalls(
        writes,
        turns,
        _peer_nonces(),
        delivery,
        exchange=exchange,
        remote_birth=birth.create_remote_child,
        external_birth=birth.create_external_child,
        on_remote_child=on_remote_child,
        read_attached_status=_no_attached_status,
        projection=_fixture_projection(writes, resolve, now_box),
    )
    workers_peer = UserWorkersPeer(name, activity, exchange)

    async def no_user(*_args: object) -> tuple[int, bytes, str]:
        raise AssertionError("the birth fixture serves no user calls")

    relay = UserRelay(
        writes,
        no_user,
        lambda: tuple(active),
        None,
        lambda: now_box[0],
        activity.read,
        activity.children,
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
            ("POST", USER_WORKERS_PEER_PATH): workers_peer.receive,
            ("POST", USER_DIRECTORY_PATH): relay.receive_directory,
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
        known,
        active,
        calls,
        workers_peer,
        now_box,
    )


@asynccontextmanager
async def two_node_birth_cluster(
    tmp_path: Path,
    *,
    air_execute: Callable[[HostTurnInput], Awaitable[HostTurnResult]] | None = None,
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
            execute_override=air_execute,
        )
        yield mini, air
