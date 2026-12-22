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

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.harness.values import AgentRunStatus, AttachedRunStatus
from base.api_contracts.host.agent_roster import RosterAgent
from base.api_contracts.host.status import LiveHostState
from base.clock import SYSTEM_TIMERS
from base.host.env.processes import ProcessHomes
from meiva.support.host_sdk import (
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
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_hosts,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    HostScopeCheck,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.callers import (
    CapabilityRouting,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.lifecycle_capability import (
    LifecycleAccess,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.peer import PeerAccess
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.self_capability import (
    SelfAccess,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.service import (
    HostCapabilityService,
    MemoryAccess,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.capability import (
    UserAccess,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import (
    ensure_host_db,
    host_db_connection,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_call_contracts import (
    InterruptResult,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    AmbiguousAgentAliasError,
    HostDirectorySnapshot,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    RosterFacts,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.status_contracts import (
    HostStatusAck,
)
from meiva_meta_harness.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    ScriptLaunch,
)
from meiva_meta_harness.agent_host.invocation.inbound_result import HostDeliverReply
from meiva_meta_harness.domain.inbox.host_write import InboundRequest, OperationKey
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.domain.timeline.visibility import evaluate_assistant_visibility
from meiva_meta_harness.host.net.read_snapshot import PeerRead
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
ROOT = UUID("0190a000-0000-7000-8000-000000000001")
CHILD = UUID("0190a000-0000-7000-8000-000000000002")
GRANDCHILD = UUID("0190a000-0000-7000-8000-000000000003")
REMOTE = UUID("0190a000-0000-7000-8000-000000000004")
REMOTE_CHILD = UUID("0190a000-0000-7000-8000-000000000601")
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
                return parsed if parsed in {ROOT, CHILD} else None
        if target in self.ambiguous:
            raise AmbiguousAgentAliasError(target, (str(ROOT), str(CHILD)))
        return next(
            (
                agent
                for agent, alias in ALIASES.items()
                if alias == target and agent in {ROOT, CHILD}
            ),
            None,
        )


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
        path = self.root / f"{agent}.db"
        AGENT_DB.ensure(path, darwin=False, timeout_s=1)
        return self._open(path)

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
            interpreter=Path("python"),
            environ={},
            work_root=root / "work",
            homes=ProcessHomes(root, root, root),
            node="mini",
            sdk_socket=root / "schedule.sock",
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
    interrupts: list[tuple[InboundRequest, str | None]] = field(
        default_factory=list[tuple[InboundRequest, str | None]]
    )
    active_turns: dict[UUID, str] = field(default_factory=dict[UUID, str])
    active_inboxes: dict[UUID, int] = field(default_factory=dict[UUID, int])
    stopped_inbox: int | None = None
    canceled: list[tuple[UUID, str]] = field(default_factory=list[tuple[UUID, str]])

    async def read_latest_reply(self, agent: UUID, *, authorize: HostScopeCheck) -> str | None:
        del authorize
        return self.replies.get(agent)

    def queue_compact(self, agent: UUID, operation_key: str) -> None:
        raise AssertionError(f"Unexpected compact request for {agent}: {operation_key}")

    async def read_reply(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        del inbox_id, authorize
        return self.replies.get(agent)

    def running_inbox(self, agent: UUID) -> int | None:
        return self.active_inboxes.get(agent)

    def running_turn_id(self, agent: UUID) -> str | None:
        return self.active_turns.get(agent)

    def interrupt_with_reason(
        self, request: InboundRequest, *, selected: str | None, authorize: HostScopeCheck
    ) -> tuple[bool, int | None]:
        del authorize
        self.interrupts.append((request, selected))
        return selected is not None, self.stopped_inbox

    def request_cancel(
        self, agent: UUID, *, turn_id: str, authorize: HostScopeCheck | None = None
    ) -> bool:
        del authorize
        self.canceled.append((agent, turn_id))
        return turn_id == self.running_turn_id(agent)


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
    spawn_agent: UUID = REMOTE_CHILD
    spawned_remote: list[tuple[UUID, int | None, str, SpawnAgent]] = field(
        default_factory=list[tuple[UUID, int | None, str, SpawnAgent]]
    )
    spawned_external: list[tuple[UUID, str, SpawnAgent]] = field(
        default_factory=list[tuple[UUID, str, SpawnAgent]]
    )
    requests: list[tuple[UUID | None, UUID, HostAgentCall]] = field(
        default_factory=list[tuple[UUID | None, UUID, HostAgentCall]]
    )

    interrupt_requests: list[tuple[UUID | None, UUID, str | None, str | None]] = field(
        default_factory=list[tuple[UUID | None, UUID, str | None, str | None]]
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

    async def interrupt_target(
        self,
        source: UUID | None,
        target: UUID,
        message: str | None,
        operation_key: str | None,
        authorize_source: Callable[[Connection], None] = _no_claim,
    ) -> InterruptResult:
        _claim(authorize_source)
        self.interrupt_requests.append((source, target, message, operation_key))
        return InterruptResult(interrupted=self.interrupted, inbox_id=None)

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
    ) -> tuple[int, UUID]:
        self.spawned_external.append((spawner, target_host, request))
        return self.spawn_alias, self.spawn_agent


def _born(agent: UUID, parent: UUID, label: str | None) -> AgentConfig:
    return AgentConfig(
        agent=agent,
        host_node="mini",
        workspace=Path("/workspaces") / str(agent),
        activate=True,
        parent=parent,
        label=label,
    )


def _default_external_child() -> UUID:
    return UUID("0190a000-0000-7000-8000-000000000777")


@dataclass
class RecordedBirths:
    machines: dict[str | None, str] = field(default_factory=dict[str | None, str])
    local_alias: int = 501
    external_alias: int = 502
    external_child: UUID = field(default_factory=_default_external_child)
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
        return self.external_alias, self.external_child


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

    async def observations(self, nodes: frozenset[str]) -> PeerRead[HostStatusAck]:
        replies = {
            node: HostStatusAck(node=node, ok=True, harnesses=(Harness.ANTIGRAVITY,))
            for node in nodes & self.endpoints
            if self.states.get(node, "responding") == "responding"
        }
        return PeerRead(replies, tuple(sorted(nodes - replies.keys())))


@dataclass
class RecordedDirectory:
    rows: tuple[RosterAgent, ...] = ()
    on_read: Callable[[], None] | None = None

    async def snapshot(self) -> PeerRead[HostDirectorySnapshot]:
        if self.on_read is not None:
            self.on_read()
        return PeerRead(
            {
                node: HostDirectorySnapshot(
                    node=node, agents=tuple(row for row in self.rows if row.node == node)
                )
                for node in {row.node for row in self.rows}
            },
            (),
        )


@dataclass
class RecordedPeer:
    attached: dict[UUID, AttachedRunStatus] = field(default_factory=dict[UUID, AttachedRunStatus])
    turns: RecordedTurns = field(default_factory=RecordedTurns)
    calls: RecordedCalls | None = None
    births: RecordedBirths | None = None
    delivery: RecordedDelivery | None = None
    host_deliver: RecordedHostDeliver | None = None
    peer_status: RecordedPeerStatus | None = None
    directory: RecordedDirectory | None = None
    available_harnesses: tuple[str, ...] = ("meiva",)
    allocate_uuid: Callable[[], UUID] = _default_uuid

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
                latest_item = TimelineStoreV4().latest_assistant_message(
                    conn, user_facing_only=True
                )
                return (
                    None
                    if latest_item is None
                    else evaluate_assistant_visibility(latest_item).display_text
                )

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
        read_running=peer.turns.running_turn_id,
        read_attached=peer.read_attached,
        peer_status=peer.peer_status,
        directory=peer.directory
        or RecordedDirectory(
            (
                RosterAgent(
                    agent=GRANDCHILD,
                    node="air",
                    alias=ALIASES[GRANDCHILD],
                    label=None,
                    harness="antigravity",
                    display_to_user=True,
                    last_active_at=None,
                ),
            )
        ),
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
        entries={
            CHILD: _born(CHILD, ROOT, "lead"),
            GRANDCHILD: _born(GRANDCHILD, CHILD, None),
        },
        provider_roster={ROOT: Harness.MEIVA, CHILD: Harness.CLAUDE_CODE},
        roster_facts=lambda agents: {agent: RosterFacts(None, True, None) for agent in agents},
        peer=access,
        send_schedule_message=sink.from_node if with_sender else None,
        self_access=SelfAccess(
            writes=writes,
            inbox=None,
            questions=None,
            steps=None,
            record_free_check=lambda _conn: None,
        ),
        lifecycle=lifecycle,
        user=UserAccess(),
    )
    return CapabilityHost(service, agents, db, engine, sink, writes, peer, lifecycle)
