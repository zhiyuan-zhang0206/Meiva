import asyncio
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import UUID

import httpx

from base.agents.inbox.host_write import OperationKey, OriginPrincipal
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import AttachedRunStatus
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    signed_origin,
)
from base.cluster.authority.peer_contract.trust import OPERATOR, AgentNumbering, body_digest
from base.cluster.authority.tests.hosting_fixture import record_hosts, record_local
from base.daemon.http_transport import start_daemon_http
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.agent_message_http import (
    AGENT_MESSAGE_PEER_PATH,
    AgentMessagePeerExchange,
    agent_message_peer_route,
)
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.birth import (
    BirthRequest,
    ManagedBirthService,
    prepare_managed_birth,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    NodeConfig,
    PeerConfig,
    SignedDocument,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.agent_calls import (
    AgentPeerCalls,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.directory import PeerDirectory
from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_activity import (
    OperatorActivity,
    WorkerIdentity,
    managed_worker,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_relay import (
    OperatorRelay,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_roster import (
    OPERATOR_WORKERS_PEER_PATH,
    OperatorWorkersPeer,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.operator_wire import (
    OPERATOR_DIRECTORY_PATH,
)
from services.agent_runner.agent_host.invocation.host_runtime.provision import (
    ensure_placement_directory,
    provision,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostScopeCheck,
    HostTurnInput,
    HostTurnResult,
)

CROSS_CHILD_ONE = UUID("0190a000-0000-7000-8000-000000000101")
CROSS_CHILD_TWO = UUID("0190a000-0000-7000-8000-000000000102")
CROSS_PARENT_ALIAS = 405
type _BirthHarness = Literal[Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY]


class _NoWake:
    def wake(self, agent: UUID) -> None:
        pass


async def _no_attached_status(_agent: UUID, _authorize: HostScopeCheck) -> AttachedRunStatus | None:
    return None


def fixture_registry(home: Path) -> HostRegistry:
    return HostRegistry(
        home.resolve(), darwin=False, now=lambda: datetime(2026, 12, 17, tzinfo=UTC)
    )


def birth_fixture(path: Path) -> tuple[BirthRequest, AgentConfig]:
    home = path / "node"
    home.mkdir()
    key_file = home / "node-key"
    _ = key_file.write_text(KEYS["mini"].private_bytes_raw().hex())
    key_file.chmod(0o600)
    root = home / "workspaces"
    root.mkdir()
    workspace = root / "prior"
    workspace.mkdir()
    (home / ".claude").mkdir(exist_ok=True)
    (home / ".codex").mkdir(exist_ok=True)
    genesis = signed_membership()
    placement = signed_origin("mini")
    old_agent = AgentConfig(
        agent=AGENT,
        workspace=workspace,
        activate=True,
        placement=[
            SignedDocument(
                payload=placement.signing_bytes().decode(),
                signature=placement.signature.hex(),
            )
        ],
    )
    config = NodeConfig(
        node="mini",
        cluster=CLUSTER,
        operator_key=public_key(KEYS[OPERATOR]).hex(),
        genesis_digest=body_digest(genesis.signing_bytes()),
        membership=[
            SignedDocument(
                payload=genesis.signing_bytes().decode(), signature=genesis.signature.hex()
            )
        ],
        agents=[old_agent],
        claude=Path("/usr/bin/false"),
        port=45678,
        local_token_file=home / "local-token",
    )
    config_path = home / "node.json"
    _ = config_path.write_text(config.model_dump_json(exclude_unset=True))
    return BirthRequest(
        home, config_path, root, OperationKey("create-next"), key_file, None
    ), old_agent


def birth_writer(request: BirthRequest, config: NodeConfig) -> HostLocalWrites:
    agents = request.home / "state" / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(
        agents,
        agents.parent / "host.db",
        MembershipLog(CLUSTER, public_key(KEYS[OPERATOR]), config.genesis_digest),
        "mini",
        False,
        2,
        Lock(),
    )
    # The registry import of a real boot records each configured placement's host.
    record_hosts(
        node.host_db,
        node.local_node,
        *(entry.chain()[-1] for entry in (*config.agents, *config.routes)),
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
    activity: OperatorActivity
    known: set[OriginPrincipal]
    active: set[UUID]
    calls: AgentPeerCalls
    workers_peer: OperatorWorkersPeer
    now_box: list[datetime]


def _make_peer_config(
    root: Path,
    *,
    name: str,
    peer_name: str,
    membership_bytes: bytes,
    genesis: str,
    now: datetime,
    include_parent: bool,
    harness: _BirthHarness = Harness.CLAUDE_CODE,
) -> tuple[Path, NodeConfig]:
    del now, harness
    home = root / name
    home.mkdir()
    key_file = home / "node-key"
    _ = key_file.write_text(KEYS[name].private_bytes_raw().hex())
    key_file.chmod(0o600)
    (home / ".claude").mkdir(mode=0o700)
    (home / ".codex").mkdir(mode=0o700)
    child_workspaces = home / "child-workspaces"
    child_workspaces.mkdir(mode=0o700)
    agents: list[AgentConfig] = []
    if include_parent:
        parent_ws = home / "parent-workspace"
        parent_ws.mkdir(mode=0o700)
        placement = signed_origin(name)
        agents.append(
            AgentConfig(
                agent=AGENT,
                workspace=parent_ws,
                activate=True,
                placement=[
                    SignedDocument(
                        payload=placement.signing_bytes().decode(),
                        signature=placement.signature.hex(),
                    )
                ],
            )
        )
    executable = Path("/usr/bin/false").resolve()
    config = NodeConfig(
        node=name,
        cluster=CLUSTER,
        operator_key=public_key(KEYS[OPERATOR]).hex(),
        genesis_digest=genesis,
        membership=[
            SignedDocument(
                payload=membership_bytes.decode(),
                signature=KEYS[OPERATOR].sign(membership_bytes).hex(),
            )
        ],
        agents=agents,
        claude=executable,
        codex=executable,
        workspace_root=child_workspaces,
        node_key_file=key_file,
        port=45678 if name == "mini" else 45679,
        local_token_file=home / "local-token",
        peer=PeerConfig(
            port=46678 if name == "mini" else 46679,
            node_key_file=key_file,
            cluster_token_file=home / "cluster-token",
            endpoints={peer_name: "http://127.0.0.1:1"},
        ),
        enable_sdk=True,
    )
    return home, config


def _activate_hosted(writes: HostLocalWrites, entry: AgentConfig) -> None:
    """Activate a newborn here and record its host, as the registry of a real birth does."""
    _ = ensure_placement_directory(writes, entry.agent)
    writes.activate(entry.agent, entry.chain())
    record_local(writes.node.host_db, writes.node.local_node, entry.agent)


async def _start_peer_node(
    stack: AsyncExitStack,
    tmp_path: Path,
    *,
    name: str,
    peer_name: str,
    membership_bytes: bytes,
    genesis: str,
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
        membership_bytes=membership_bytes,
        genesis=genesis,
        now=now,
        include_parent=include_parent,
    )
    state = prepare_managed_birth(
        config, registry=fixture_registry(home), uid=os.geteuid(), user_home=home
    )
    assert state is not None
    agents_dir = home / "state" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    known: set[OriginPrincipal] = {
        OriginPrincipal(f"operator:{CLUSTER}"),
        *(OriginPrincipal(f"agent:{entry.agent}") for entry in state.config.agents),
    }
    active: set[UUID] = set()
    writes = HostLocalWrites(
        HostLocalNode(
            agents_dir,
            agents_dir.parent / "host.db",
            MembershipLog(CLUSTER, public_key(KEYS[OPERATOR]), genesis),
            name,
            False,
            2,
            Lock(),
        ),
        lambda principal, agent: agent in active and principal in known,
        _NoWake(),
    )
    # The registry import of a real boot records each configured placement's host.
    record_hosts(
        writes.node.host_db,
        name,
        *(entry.chain()[-1] for entry in (*state.config.agents, *state.config.routes)),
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
        provisioned.trust,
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
    activity = OperatorActivity(writes, roster, aliases, lambda _agent: (), {}, identities)

    def on_remote_child(agent: UUID, alias: int) -> None:
        birth.record_remote_alias(agent, alias)
        known.add(OriginPrincipal(f"agent:{agent}"))

    calls = AgentPeerCalls(
        writes,
        turns,
        _peer_nonces(),
        delivery,
        exchange,
        remote_birth=birth.create_remote_child,
        external_birth=birth.create_external_child,
        on_remote_child=on_remote_child,
        read_attached_status=_no_attached_status,
    )
    workers_peer = OperatorWorkersPeer(name, activity, exchange)

    async def no_operator(*_args: object) -> tuple[int, bytes, str]:
        raise AssertionError("the birth fixture serves no operator calls")

    relay = OperatorRelay(
        writes,
        no_operator,
        lambda: tuple(active),
        None,
        lambda: now_box[0],
        activity.read,
        activity.children,
    )
    server = await start_daemon_http(
        host="127.0.0.1",
        port=0,
        health_response=lambda: (200, b"{}"),
        extra_routes={
            ("POST", AGENT_MESSAGE_PEER_PATH): agent_message_peer_route(
                delivery, agent_call=calls.peer_handler()
            ),
            ("POST", OPERATOR_WORKERS_PEER_PATH): workers_peer.receive,
            ("POST", OPERATOR_DIRECTORY_PATH): relay.receive_directory,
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
    unsigned = replace(
        signed_membership(),
        agent_numbering=AgentNumbering("a" * 64, 1000, (("mini", 0), ("air", 1))),
    )
    membership_bytes = unsigned.signing_bytes()
    genesis = body_digest(membership_bytes)
    urls: dict[str, httpx.URL] = {}
    async with AsyncExitStack() as stack:
        http = await stack.enter_async_context(httpx.AsyncClient(timeout=5, trust_env=False))
        exchange = AgentMessagePeerExchange(http, urls.__getitem__)
        mini = await _start_peer_node(
            stack,
            tmp_path,
            name="mini",
            peer_name="air",
            membership_bytes=membership_bytes,
            genesis=genesis,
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
            membership_bytes=membership_bytes,
            genesis=genesis,
            now=now,
            exchange=exchange,
            urls=urls,
            include_parent=False,
            allocated_ids=(CROSS_CHILD_ONE, CROSS_CHILD_TWO),
            execute_override=air_execute,
        )
        yield mini, air
