"""A real `HostCapabilityService` over a temporary host.db, with recorded routing."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable, Generator, Iterable
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from threading import Lock
from typing import assert_never
from uuid import UUID

from base.agents.inbox.host_write import InboundRequest, OperationKey
from base.agents.incarnation.host_sdk import (
    AgentInterruptResult,
    AgentLastMessageRead,
    AgentStatusRead,
    HostAgentCall,
    HostAgentResult,
    InterruptAgent,
    ReadAgentLastMessage,
    ReadAgentStatus,
    SpawnAgent,
)
from base.agents.to_user.delivery.sqlite_store import inline_publications_before
from base.api_contracts.agent_contract import Harness
from base.api_contracts.inbox_delivery import InboxDelivery
from base.api_contracts.live_chat import AgentRunStatus, AttachedRunStatus
from base.api_contracts.runtime_event import MAX_SEQ
from base.api_contracts.status import LiveHostPeerObservation, LiveHostState
from base.clock import SYSTEM_TIMERS
from base.cluster.authority.tests.hosting_fixture import record_hosts
from base.host.env.processes import ProcessHomes
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    HostScopeCheck,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.callers import (
    CapabilityRouting,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.directory import (
    DirectoryLabels,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.lifecycle_capability import (
    LifecycleAccess,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.peer import PeerAccess
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.self_capability import (
    SelfAccess,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.service import (
    HostCapabilityService,
    MemoryAccess,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.user.capability import (
    UserAccess,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import ManagedBirthFacts
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    AmbiguousAgentAliasError,
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.host_deliver import (
    HostDeliverReply,
)
from services.agent_runner.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    ScriptLaunch,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnRecord,
    HostTurnStatus,
)

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
ROOT = UUID("0190a000-0000-7000-8000-000000000001")
CHILD = UUID("0190a000-0000-7000-8000-000000000002")
GRANDCHILD = UUID("0190a000-0000-7000-8000-000000000003")
REMOTE = UUID("0190a000-0000-7000-8000-000000000004")
ALIASES = {ROOT: 405, CHILD: 406, GRANDCHILD: 407}


@dataclass
class RecordedAgents:
    ambiguous: set[int] = field(default_factory=set[int])

    def resolve(self, target: int | str) -> UUID | None:
        if isinstance(target, str):
            try:
                parsed = UUID(target)
            except ValueError:
                if not target.strip().isdigit():
                    return None
                target = int(target)
            else:
                return parsed if parsed in ALIASES else None
        if target in self.ambiguous:
            raise AmbiguousAgentAliasError(target, (str(ROOT), str(CHILD)))
        return next((agent for agent, alias in ALIASES.items() if alias == target), None)


@dataclass
class RecordedSink:
    sent: list[tuple[str, UUID, str, str]] = field(default_factory=list[tuple[str, UUID, str, str]])

    def from_agent(self, owner: UUID, target: UUID, key: str, content: str) -> None:
        self.sent.append((str(owner), target, key, content))

    def from_node(self, target: UUID, key: str, content: str) -> None:
        self.sent.append(("node", target, key, content))


@dataclass
class _Databases:
    host_db: Path
    root: Path

    @contextmanager
    def _open(self, path: Path) -> Generator[sqlite3.Connection]:
        with closing(sqlite3.connect(path, autocommit=True)) as conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            yield conn
            _ = conn.execute("COMMIT")

    def host_transaction(self, *, write: bool) -> AbstractContextManager[sqlite3.Connection]:
        del write
        return self._open(self.host_db)

    def agent_transaction(
        self, agent: UUID, *, write: bool
    ) -> AbstractContextManager[sqlite3.Connection]:
        del write
        return self._open(self.root / f"{agent}.db")

    def active_agents(self) -> Iterable[UUID]:
        return (ROOT, CHILD)


def recorded_schedule_engine(
    host_db: Path, root: Path, now: Callable[[], datetime]
) -> HostScheduleEngine:
    """An engine over `host_db` (agent schedules in `root`) whose fires land in a `RecordedSink`."""
    return HostScheduleEngine(
        _Databases(host_db, root),
        RecordedSink(),
        ScriptLaunch(
            Path("python"),
            root,
            {},
            root / "work",
            ProcessHomes(root, root, root),
            "mini",
            root / "schedule.sock",
        ),
        now,
        timers=SYSTEM_TIMERS,
    )


@dataclass
class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


@dataclass
class RecordedTurns:
    replies: dict[UUID, str | None] = field(default_factory=dict[UUID, str | None])
    interrupts: list[tuple[InboundRequest, int | None]] = field(
        default_factory=list[tuple[InboundRequest, int | None]]
    )
    stopped_inbox: int | None = None
    interrupted: bool = True
    signaled: list[UUID] = field(default_factory=list[UUID])
    canceled: list[tuple[UUID, int]] = field(default_factory=list[tuple[UUID, int]])
    cancel_records: dict[tuple[UUID, int], HostTurnRecord] = field(
        default_factory=dict[tuple[UUID, int], HostTurnRecord]
    )

    async def read_latest_reply(self, agent: UUID, *, authorize: HostScopeCheck) -> str | None:
        del authorize
        return self.replies.get(agent)

    def running_inbox(self, agent: UUID) -> int | None:
        del agent
        return None

    def interrupt_with_reason(
        self, request: InboundRequest, *, selected: int | None, authorize: HostScopeCheck
    ) -> tuple[bool, HostTurnRecord | None]:
        del authorize
        self.interrupts.append((request, selected))
        record = (
            None
            if self.stopped_inbox is None
            else HostTurnRecord(
                inbox_id=self.stopped_inbox,
                inbox_operation_id=f"op-{self.stopped_inbox}",
                receipt_digest="digest",
                status=HostTurnStatus.RUNNING,
            )
        )
        return self.interrupted, record

    def signal_cancel(self, agent: UUID, record: HostTurnRecord) -> None:
        del record
        self.signaled.append(agent)

    def request_cancel(self, agent: UUID, inbox_id: int) -> HostTurnRecord:
        self.canceled.append((agent, inbox_id))
        return self.cancel_records.get(
            (agent, inbox_id),
            HostTurnRecord(
                inbox_id=inbox_id,
                inbox_operation_id=f"op-{inbox_id}",
                receipt_digest="digest",
                status=HostTurnStatus.RUNNING,
            ),
        )


def _no_claim(_conn: Connection) -> None:
    return None


def _claim(authorize_source: Callable[[Connection], None]) -> None:
    connection = sqlite3.connect(":memory:")
    try:
        authorize_source(connection)
    finally:
        connection.close()


@dataclass
class RecordedCalls:
    status: AgentRunStatus | Exception = "idling"
    last_message: str | Exception | None = None
    interrupted: bool = True
    interrupt_exception: Exception | None = None
    spawn_alias: int = 601
    spawned_remote: list[tuple[UUID, int | None, str, SpawnAgent]] = field(
        default_factory=list[tuple[UUID, int | None, str, SpawnAgent]]
    )
    spawned_external: list[tuple[UUID, str, SpawnAgent]] = field(
        default_factory=list[tuple[UUID, str, SpawnAgent]]
    )
    requests: list[tuple[UUID | None, UUID, HostAgentCall]] = field(
        default_factory=list[tuple[UUID | None, UUID, HostAgentCall]]
    )

    async def call(
        self,
        source: UUID | None,
        target: UUID,
        request: HostAgentCall,
        authorize_source: Callable[[Connection], None] = _no_claim,
    ) -> HostAgentResult:
        _claim(authorize_source)
        self.requests.append((source, target, request))
        if isinstance(request, ReadAgentStatus):
            if isinstance(self.status, Exception):
                raise self.status
            return AgentStatusRead(status=self.status)
        if isinstance(request, ReadAgentLastMessage):
            if isinstance(self.last_message, Exception):
                raise self.last_message
            return AgentLastMessageRead(text=self.last_message)
        if isinstance(request, InterruptAgent):
            if self.interrupt_exception is not None:
                raise self.interrupt_exception
            return AgentInterruptResult(interrupted=self.interrupted)
        assert_never(request)

    async def spawn_remote(
        self,
        source: UUID,
        source_alias: int | None,
        target_host: str,
        request: SpawnAgent,
        authorize_source: Callable[[Connection], None],
    ) -> int:
        _claim(authorize_source)
        self.spawned_remote.append((source, source_alias, target_host, request))
        return self.spawn_alias

    async def spawn_remote_external(
        self, spawner: UUID, target_host: str, request: SpawnAgent
    ) -> int:
        self.spawned_external.append((spawner, target_host, request))
        return self.spawn_alias


def _default_external_child() -> UUID:
    return UUID("0190a000-0000-7000-8000-000000000777")


@dataclass
class RecordedBirths:
    machines: dict[str | None, str] = field(default_factory=dict[str | None, str])
    local_alias: int = 501
    external_alias: int = 502
    external_child: UUID = field(default_factory=_default_external_child)
    lookup_aliases: dict[int, UUID] = field(default_factory=dict[int, UUID])
    authorize_remote_exception: Exception | None = None
    children: list[tuple[UUID, SpawnAgent]] = field(default_factory=list[tuple[UUID, SpawnAgent]])
    remote_authorized: list[tuple[UUID, SpawnAgent]] = field(
        default_factory=list[tuple[UUID, SpawnAgent]]
    )
    external_children: list[tuple[SpawnAgent, UUID]] = field(
        default_factory=list[tuple[SpawnAgent, UUID]]
    )

    def resolve_host(self, target: str | None) -> str:
        if target is None:
            return self.machines.get(None, "mini")
        host = self.machines.get(target)
        if host is None:
            raise ValueError(f"Unknown target host: {target}")
        return host

    async def create_child(
        self,
        parent: UUID,
        request: SpawnAgent,
        scope: Callable[[], AbstractContextManager[None]],
    ) -> int:
        with scope():
            self.children.append((parent, request))
        return self.local_alias

    def authorize_remote_spawn(self, parent: UUID, request: SpawnAgent) -> str:
        self.remote_authorized.append((parent, request))
        if self.authorize_remote_exception is not None:
            raise self.authorize_remote_exception
        return self.resolve_host(request.machine)

    async def create_external_child(
        self, request: SpawnAgent, *, spawner: UUID
    ) -> tuple[int, UUID]:
        self.external_children.append((request, spawner))
        self.lookup_aliases[self.external_alias] = self.external_child
        return self.external_alias, self.external_child

    def lookup(self, alias: int) -> UUID | None:
        return self.lookup_aliases.get(alias)


@dataclass
class RecordedDelivery:
    enqueued: list[tuple[UUID, UUID, OperationKey, str, str, InboxDelivery | None]] = field(
        default_factory=list[tuple[UUID, UUID, OperationKey, str, str, InboxDelivery | None]]
    )

    def enqueue(
        self,
        source: UUID,
        target: UUID,
        operation_key: OperationKey,
        content: str,
        *,
        kind: str = "message",
        payload_json: str | None = None,
        delivery: InboxDelivery | None = None,
        authorize_source: Callable[[Connection], None] | None = None,
    ) -> object:
        del payload_json
        if authorize_source is not None:
            _claim(authorize_source)
        self.enqueued.append((source, target, operation_key, content, kind, delivery))
        return None


@dataclass
class RecordedHostDeliver:
    calls: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    inbox_id: int = 77

    async def __call__(
        self,
        *,
        target_node: str,
        target_agent: UUID,
        sender_principal: str,
        operation_key: str,
        content: str,
        kind: str = "chat",
        payload_json: str | None = None,
        delivery: InboxDelivery | None = None,
    ) -> HostDeliverReply:
        self.calls.append(
            {
                "target_node": target_node,
                "target_agent": target_agent,
                "sender_principal": sender_principal,
                "operation_key": operation_key,
                "content": content,
                "kind": kind,
                "payload_json": payload_json,
                "delivery": delivery,
            }
        )
        return HostDeliverReply(delivered=True, host=target_node, inbox_id=self.inbox_id)


def _default_uuid() -> UUID:
    return UUID("0190a000-0000-7000-8000-000000000900")


@dataclass
class RecordedPeerStatus:
    endpoints: frozenset[str] = frozenset()
    states: dict[str, LiveHostState] = field(default_factory=dict[str, LiveHostState])

    async def observe(self, node: str) -> LiveHostPeerObservation:
        return LiveHostPeerObservation(node=node, state=self.states.get(node, "responding"))


@dataclass
class RecordedPeer:
    running: dict[UUID, int | None] = field(default_factory=dict[UUID, int | None])
    attached: dict[UUID, AttachedRunStatus] = field(default_factory=dict[UUID, AttachedRunStatus])
    turns: RecordedTurns = field(default_factory=RecordedTurns)
    calls: RecordedCalls | None = None
    births: RecordedBirths | None = None
    delivery: RecordedDelivery | None = None
    host_deliver: RecordedHostDeliver | None = None
    peer_status: RecordedPeerStatus | None = None
    available_harnesses: tuple[str, ...] = ("meiva",)
    allocate_uuid: Callable[[], UUID] = _default_uuid

    def read_running(self, agent: UUID) -> int | None:
        return self.running.get(agent)

    async def read_attached(self, agent: UUID) -> AttachedRunStatus | None:
        return self.attached.get(agent)


@dataclass
class CapabilityHost:
    service: HostCapabilityService
    agents: RecordedAgents
    db: Path
    engine: HostScheduleEngine
    sink: RecordedSink
    writes: HostLocalWrites
    peer: RecordedPeer
    lifecycle: LifecycleAccess


def capability_host(
    tmp_path: Path,
    *,
    memory: MemoryAccess | None = None,
    with_sender: bool = True,
    peer: RecordedPeer | None = None,
    lifecycle: LifecycleAccess | None = None,
) -> CapabilityHost:
    db = ensure_host_db(tmp_path / "state")
    agents = RecordedAgents()
    engine = recorded_schedule_engine(db, tmp_path, lambda: NOW)
    sink = engine.sink
    assert isinstance(sink, RecordedSink)
    agents_dir = tmp_path / "state" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    writes = HostLocalWrites(
        HostLocalNode(
            agents_dir,
            db,
            "preview-a",
            frozenset({"mini", "air"}),
            "mini",
            False,
            2.0,
            Lock(),
        ),
        lambda _principal, _agent: True,
        _NoWake(),
    )
    for agent in (ROOT, CHILD):
        (agents_dir / str(agent)).mkdir(parents=True, exist_ok=True)
        writes.activate(agent)
    record_hosts(db, "mini", (ROOT, "mini"), (CHILD, "mini"), (GRANDCHILD, "air"))
    peer = RecordedPeer() if peer is None else peer

    async def latest_reply(agent: UUID, authorize: HostScopeCheck) -> str | None:
        def inline() -> str | None:
            with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
                conn,
                _,
            ):
                rows = inline_publications_before(conn, MAX_SEQ, 1)
                return rows[0].content if rows else None

        found = await asyncio.to_thread(inline)
        if found is not None:
            return found
        return await peer.turns.read_latest_reply(agent, authorize=authorize)

    access = PeerAccess(
        writes=writes,
        turns=peer.turns,
        latest_reply=latest_reply,
        births=peer.births,
        delivery=peer.delivery,
        calls=peer.calls,
        host_deliver=peer.host_deliver,
        read_running=peer.read_running,
        read_attached=peer.read_attached,
        peer_status=peer.peer_status,
        available_harnesses=peer.available_harnesses,
        allocate_uuid=peer.allocate_uuid,
    )

    def open_db(*, read_only: bool = False) -> AbstractContextManager[Connection]:
        return host_db_connection(db, read_only=read_only)

    lifecycle = LifecycleAccess() if lifecycle is None else lifecycle
    service = HostCapabilityService(
        open_db=open_db,
        clock=lambda: NOW,
        now_iso=lambda: "2026-12-17T12:00:00Z",
        local_node="mini",
        engine=engine,
        default_timezone="Asia/Shanghai",
        routing=CapabilityRouting(agents.resolve, ALIASES.get),
        memory=MemoryAccess(None) if memory is None else memory,
        births={
            CHILD: ManagedBirthFacts(parent=ROOT, alias=406, label="lead"),
            GRANDCHILD: ManagedBirthFacts(parent=CHILD, alias=407),
        },
        provider_roster={ROOT: Harness.MEIVA, CHILD: Harness.CLAUDE_CODE},
        directory_labels=DirectoryLabels(dict.fromkeys, dict),
        peer=access,
        send_schedule_message=sink.from_node if with_sender else None,
        self_access=SelfAccess(
            writes=writes,
            inbox=None,
            questions=None,
            steps=None,
            client_claim=lambda _client: lambda _conn: None,
        ),
        lifecycle=lifecycle,
        user=UserAccess(),
    )
    return CapabilityHost(service, agents, db, engine, sink, writes, peer, lifecycle)
