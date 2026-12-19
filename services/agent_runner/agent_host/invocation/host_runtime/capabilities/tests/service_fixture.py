"""A real `HostCapabilityService` over a temporary host.db, with recorded routing."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Generator, Iterable
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from threading import Lock
from uuid import UUID

from base.agents.incarnation.host_sdk import (
    AgentLastMessageRead,
    AgentStatusRead,
    HostAgentCall,
    HostAgentResult,
    ReadAgentLastMessage,
    ReadAgentStatus,
)
from base.api_contracts.live_chat import AgentRunStatus, AttachedRunStatus
from base.api_contracts.status import LiveHostPeerObservation, LiveHostState
from base.cluster.authority.tests.hosting_fixture import record_hosts
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.directory import (
    DirectoryLabels,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.peer import PeerAccess
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.service import (
    CapabilityRouting,
    HostCapabilityService,
    MemoryAccess,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import ManagedBirthFacts
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    AmbiguousAgentAliasError,
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.host_schedules import (
    HostScheduleEngine,
    ScriptLaunch,
)
from services.agent_runner.agent_host.invocation.host_turn_types import HostScopeCheck

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
ROOT = UUID("0190a000-0000-7000-8000-000000000001")
CHILD = UUID("0190a000-0000-7000-8000-000000000002")
GRANDCHILD = UUID("0190a000-0000-7000-8000-000000000003")
ALIASES = {ROOT: 405, CHILD: 406, GRANDCHILD: 407}


@dataclass
class RecordedAgents:
    ambiguous: set[int] = field(default_factory=set[int])

    def resolve(self, target: int | str) -> UUID | None:
        if isinstance(target, int):
            if target in self.ambiguous:
                raise AmbiguousAgentAliasError(target, (str(ROOT), str(CHILD)))
            return next((agent for agent, alias in ALIASES.items() if alias == target), None)
        try:
            return UUID(target)
        except ValueError:
            return None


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
        ScriptLaunch(Path("python"), root, {}, root / "work"),
        now,
    )


@dataclass
class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


@dataclass
class RecordedTurns:
    replies: dict[UUID, str | None] = field(default_factory=dict[UUID, str | None])

    async def read_latest_reply(self, agent: UUID, *, authorize: HostScopeCheck) -> str | None:
        del authorize
        return self.replies.get(agent)


@dataclass
class RecordedCalls:
    status: AgentRunStatus | Exception = "idling"
    last_message: str | Exception | None = None
    requests: list[tuple[UUID | None, UUID, HostAgentCall]] = field(
        default_factory=list[tuple[UUID | None, UUID, HostAgentCall]]
    )

    async def call(
        self,
        source: UUID | None,
        target: UUID,
        request: HostAgentCall,
        authorize_source: Callable[[Connection], None],
    ) -> HostAgentResult:
        connection = sqlite3.connect(":memory:")
        try:
            authorize_source(connection)
        finally:
            connection.close()
        self.requests.append((source, target, request))
        if isinstance(request, ReadAgentStatus):
            if isinstance(self.status, Exception):
                raise self.status
            return AgentStatusRead(status=self.status)
        if isinstance(request, ReadAgentLastMessage):
            if isinstance(self.last_message, Exception):
                raise self.last_message
            return AgentLastMessageRead(text=self.last_message)
        raise AssertionError(f"Unexpected peer read request: {type(request).__name__}")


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
    peer_status: RecordedPeerStatus | None = None
    available_harnesses: tuple[str, ...] = ("meiva",)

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


def capability_host(
    tmp_path: Path,
    *,
    memory: MemoryAccess | None = None,
    with_sender: bool = True,
    peer: RecordedPeer | None = None,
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
        lambda _principal, _agent: False,
        _NoWake(),
    )
    record_hosts(db, "mini", (ROOT, "mini"), (CHILD, "mini"), (GRANDCHILD, "air"))
    peer = RecordedPeer() if peer is None else peer
    access = PeerAccess(
        writes=writes,
        turns=peer.turns,
        calls=peer.calls,
        read_running=peer.read_running,
        read_attached=peer.read_attached,
        peer_status=peer.peer_status,
        available_harnesses=peer.available_harnesses,
    )

    def open_db(*, read_only: bool = False) -> AbstractContextManager[Connection]:
        return host_db_connection(db, read_only=read_only)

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
            CHILD: ManagedBirthFacts(receipt="a" * 64, parent=ROOT, alias=406, label="lead"),
            GRANDCHILD: ManagedBirthFacts(receipt="b" * 64, parent=CHILD, alias=407),
        },
        local_agents={ROOT, CHILD},
        directory_labels=DirectoryLabels(dict.fromkeys, dict),
        peer=access,
        send_schedule_message=sink.from_node if with_sender else None,
    )
    return CapabilityHost(service, agents, db, engine, sink, writes, peer)
