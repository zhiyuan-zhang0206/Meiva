"""Live state owned by a single agent's delivery lane."""

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import UUID

from base.api_contracts.harness.arp.events import ArpEvent, TurnCompleted, TurnFaulted, TurnStarted
from base.api_contracts.harness.values import TimelineItem
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from meiva_meta_harness.agent_host.invocation.host_local import HarnessTurn
from meiva_meta_harness.agent_host.invocation.provider.reply_stream import ProviderReplyDrafts
from meiva_meta_harness.agent_host.invocation.provider.work_steps import ProviderWorkSteps
from meiva_meta_harness.domain.inbox.sqlite_store import HostInboundFact


@dataclass(frozen=True, slots=True)
class RecordDrain:
    consumed: frozenset[int]
    ambiguous: bool = False


@dataclass(frozen=True, slots=True)
class Terminal:
    event: TurnCompleted | TurnFaulted
    started: TurnStarted | None
    keys: frozenset[str]


class SessionDriver(Protocol):
    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession: ...

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, batch: HarnessTurn
    ) -> HarnessInput: ...

    def withdraw_input(self, session: HarnessSession, key: str) -> None:
        """Forget a prepared input the session never took; no event will report it."""
        ...

    async def observe_event(
        self, agent: UUID, session: HarnessSession, event: ArpEvent
    ) -> bool: ...

    async def project(
        self,
        agent: UUID,
        session: HarnessSession,
        *,
        writer_alive: bool,
        terminal: Terminal | None,
        submitted: tuple[HarnessTurn, ...],
    ) -> RecordDrain: ...

    async def close_session(self, agent: UUID, session: HarnessSession, *, reason: str) -> None: ...


@dataclass(slots=True)
class LiveTurn:
    turn: TurnStarted
    selection: str
    started: datetime
    keys: set[str] = field(default_factory=set)
    members: dict[int, HostInboundFact] = field(default_factory=dict)
    work: dict[str, TimelineItem] = field(default_factory=dict)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: bool = False
    steps: ProviderWorkSteps | None = None
    drafts: ProviderReplyDrafts | None = None
    stream_revs: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Compact:
    operation: str
    through: int


@dataclass(slots=True)
class AgentLane:
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    tasks: asyncio.TaskGroup | None = None
    pending: dict[int, HostInboundFact] = field(default_factory=dict)
    offered: dict[str, HarnessTurn] = field(default_factory=dict)
    parked: set[int] = field(default_factory=set)
    controls: deque[Compact] = field(default_factory=deque)
    active: LiveTurn | None = None
    session: HarnessSession | None = None
    reader: asyncio.Task[None] | None = None
    projection: asyncio.Task[None] | None = None
    terminals: deque[Terminal] = field(default_factory=deque)
    lost: set[str] = field(default_factory=set)
    tail_dirty: bool = False
    cursor: int = 0
    opening: str | None = None
    interrupt: asyncio.Task[None] | None = None
    interrupt_target: str | None = None
    flush: bool = False
    exited: bool = False
    closing: bool = False
    compacting: bool = False
    unreaped: bool = False
    handoff: HostInboundFact | None = None
    handoff_wake: bool = False
    last_used: float = 0.0
    close_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def task_group(self) -> asyncio.TaskGroup:
        if self.tasks is None:
            raise RuntimeError("The agent delivery lane has no owning task group")
        return self.tasks

    @property
    def busy(self) -> bool:
        return self.active is not None or self.opening is not None or self.compacting

    def release(self, key: str) -> None:
        batch = self.offered.pop(key, None)
        if self.opening == key:
            self.opening = None
        if batch is not None:
            for fact in batch.members:
                if fact is self.handoff:
                    self.handoff_wake = True
                else:
                    self.pending[fact.receipt.inbox_id] = fact

    def apply_record(self, record: RecordDrain) -> None:
        for inbox_id in record.consumed:
            _ = self.pending.pop(inbox_id, None)
            self.parked.discard(inbox_id)
        for key, batch in tuple(self.offered.items()):
            if all(fact.receipt.inbox_id in record.consumed for fact in batch.members):
                _ = self.offered.pop(key)
                if self.opening == key:
                    self.opening = None

    def attribute(self, key: str, active: LiveTurn) -> None:
        active.keys.add(key)
        if self.opening == key:
            self.opening = None
        batch = self.offered.get(key)
        if batch is not None:
            active.members.update((fact.receipt.inbox_id, fact) for fact in batch.members)
