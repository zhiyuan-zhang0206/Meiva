"""Live state owned by a single agent's delivery lane."""

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.harness.arp.events import ArpEvent, TurnCompleted, TurnFaulted, TurnStarted
from base.api_contracts.harness.values import TimelineItem
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from meiva_meta_harness.agent_host.invocation.host_local import HarnessTurn
from meiva_meta_harness.agent_host.invocation.provider.reply_stream import ProviderReplyDrafts
from meiva_meta_harness.agent_host.invocation.provider.work_steps import ProviderWorkSteps
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import OpenTurn
from meiva_meta_harness.agent_host.invocation.settlement.stop_note import (
    MAX_STOP_NOTES_IN_A_ROW,
    is_stop_note,
)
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
    cancelled: bool = False


class SessionDriver(Protocol):
    async def startup(self, agent: UUID) -> tuple[int, ...]:
        """Settle what the previous Host left of `agent`; return the read inputs not to offer again."""
        ...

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

    async def record_unread(
        self, agent: UUID, session: HarnessSession, keys: tuple[str, ...]
    ) -> None: ...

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

    def open_turn(self, session: HarnessSession | None, at: str) -> OpenTurn:
        return OpenTurn(
            "meiva" if session is None else Harness(session.harness).value,
            None,
            self.turn.provider_turn_id or self.turn.turn_id,
            at,
            at,
            # A turn the user stopped is not resumed.
            () if self.cancelled else tuple(sorted(self.members)),
        )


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
    # How many tries in a row ended before a session read each input.
    unread: dict[int, int] = field(default_factory=dict)
    # The newest input when the last try failed; only a newer one starts new tries.
    held_through: int = 0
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
    # What the previous Host left is settled. Nothing is offered or switched before that.
    settled: bool = False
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

    def keep_terminal(self, event: TurnCompleted | TurnFaulted, active: LiveTurn | None) -> None:
        """Keep how a turn ended, with the inputs it took, until its record is projected."""
        if active is None:
            opening = () if self.opening is None else (self.opening,)
            terminal = Terminal(event, None, frozenset(opening))
        else:
            keys = frozenset(active.keys)
            terminal = Terminal(event, active.turn, keys, cancelled=active.cancelled)
        self.terminals.append(terminal)

    def eligible(self) -> tuple[HostInboundFact, ...]:
        """The inputs the next turn may take, in the order it takes them."""
        through = self.controls[0].through if self.controls else None
        if (
            self.active is None
            and self.handoff_wake
            and self.handoff is not None
            and (through is None or self.handoff.receipt.inbox_id <= through)
        ):
            return (self.handoff,)
        facts = (
            self.pending[inbox_id]
            for inbox_id in sorted(self.pending)
            if inbox_id not in self.parked and (through is None or inbox_id <= through)
        )
        # What a stop interrupted comes before the messages that arrived during it.
        return tuple(sorted(facts, key=lambda fact: not is_stop_note(fact)))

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

    @property
    def held(self) -> bool:
        return self.cursor <= self.held_through

    def count_unsent(self, facts: tuple[HostInboundFact, ...]) -> bool:
        """Count a failed try for inputs that no session was offered. After the last try they wait
        for a newer input: the queue sweep wakes this lane about every second."""
        ids = {fact.receipt.inbox_id for fact in facts}
        if any(ids & {fact.receipt.inbox_id for fact in b.members} for b in self.offered.values()):
            return False
        for inbox_id in ids:
            self.unread[inbox_id] = self.unread.get(inbox_id, 0) + 1
        if all(self.unread[inbox_id] <= MAX_STOP_NOTES_IN_A_ROW for inbox_id in ids):
            return False
        for inbox_id in ids:
            del self.unread[inbox_id]
        self.held_through = self.cursor
        return True

    def count_unread(self) -> tuple[str, ...]:
        """Count a failed session for each input it never read; the batches that used all tries."""
        spent: list[str] = []
        for key, batch in self.offered.items():
            ids = {fact.receipt.inbox_id for fact in batch.members} - self.parked
            for inbox_id in ids:
                self.unread[inbox_id] = self.unread.get(inbox_id, 0) + 1
            if any(self.unread[inbox_id] > MAX_STOP_NOTES_IN_A_ROW for inbox_id in ids):
                spent.append(key)
        return tuple(spent)

    def apply_record(self, record: RecordDrain) -> None:
        for inbox_id in record.consumed:
            _ = self.pending.pop(inbox_id, None)
            self.parked.discard(inbox_id)
            _ = self.unread.pop(inbox_id, None)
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
