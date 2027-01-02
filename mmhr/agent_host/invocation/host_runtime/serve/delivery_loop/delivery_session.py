"""Live state owned by a single agent's delivery lane."""

import asyncio
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, override
from uuid import UUID

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox.inbox_kind import DELIVERABLE_INBOX_KINDS, InboxKind
from base.api_contracts.harness.arp.events import ArpEvent, TurnCompleted, TurnFaulted, TurnStarted
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from base.lm.system_note import CONTEXT_WINDOW_KEY_PREFIX
from mmhr.agent_host.invocation.host_local import HarnessTurn
from mmhr.agent_host.invocation.projected_turn import ProviderTurn
from mmhr.agent_host.invocation.settlement.open_turn import OpenTurn, TurnStop, projected_harness
from mmhr.agent_host.invocation.settlement.stop_note import (
    MAX_STOP_NOTES_IN_A_ROW,
    is_stop_note,
)
from mmhr.domain.inbox.quiet_notice import is_quiet_notice
from mmhr.domain.inbox.sqlite_store import HostInboundFact

from .lane_records import StoppedTurn
from .live_timeline import TurnView


@dataclass(frozen=True, slots=True)
class RecordDrain:
    """What the record says of the submitted inputs: those that are settled, and those that a turn
    took but whose outcome it does not tell. A record that cannot be read decides about none, and
    `undecided` are the ones that wait until it can. The session never read the others."""

    consumed: frozenset[int]
    uncertain: frozenset[int] = frozenset()
    undecided: frozenset[int] = frozenset()


@dataclass(frozen=True, slots=True)
class Terminal:
    event: TurnCompleted | TurnFaulted
    started: TurnStarted | None
    keys: frozenset[str]
    cancelled: bool = False
    # When the Host saw the turn start.
    began: datetime | None = None
    view: TurnView | None = None


class SessionDriver(Protocol):
    async def shutdown_session(self, session: HarnessSession, *, turn_id: str) -> bool: ...

    async def startup(self, agent: UUID) -> frozenset[int]:
        """Settle what the previous Host left of `agent`; the inputs that stay undecided."""
        ...

    async def decide(self, agent: UUID, undecided: frozenset[int]) -> RecordDrain:
        """Read the record again for inputs that it could not decide about. No session is open."""
        ...

    async def catch_up(self, agent: UUID, publishing: Callable[[], bool]) -> bool:
        """Show what the timeline of `agent` lacks; whether it lacked anything.

        It changes no row while a turn runs or `publishing` says that the lane still adds to one.
        Nothing may wait for this."""
        ...

    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession: ...

    def session_identity(self, session: HarnessSession) -> str:
        """The session ID that the record of `session` has."""
        ...

    async def broken_by_update(self, session: HarnessSession) -> bool:
        """Whether an update of its CLI broke the running session."""
        ...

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

    async def kill_harness(self, agent: UUID) -> None:
        """End the harness process of `agent` at once, whatever it does."""
        ...


@dataclass(slots=True)
class LiveTurn:
    turn: TurnStarted
    selection: str
    started: datetime
    session_id: str
    keys: set[str] = field(default_factory=set)
    members: dict[int, HostInboundFact] = field(default_factory=dict)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    # Set once the user stops the turn; done when a crash can no longer resume it.
    stop_saved: asyncio.Future[bool] | None = None
    view: TurnView | None = None

    @property
    def cancelled(self) -> bool:
        return self.stop_saved is not None

    @property
    def provider_turn_id(self) -> str:
        return self.turn.provider_turn_id or self.turn.turn_id

    @property
    def provider_turn(self) -> ProviderTurn:
        return ProviderTurn(self.session_id, self.provider_turn_id)

    def open_turn(self, session: HarnessSession, at: str, stop: TurnStop | None) -> OpenTurn:
        return OpenTurn(
            projected_harness(session.harness),
            self.session_id,
            self.provider_turn_id,
            at,
            at,
            # A turn the user stopped is not resumed.
            () if self.cancelled else tuple(sorted(self.members)),
            stop,
        )


# The longest wait between two looks at work that cannot be done yet. One look can start a CLI to
# ask whether the user is signed in, so it is not cheap enough to repeat every second for long.
MAX_RETRY_S = 60.0


@dataclass(frozen=True, slots=True)
class Compact:
    operation: str
    through: int


@dataclass(slots=True)
class SessionStop:
    """Why the Host ends what the session does, from the moment it decides so. The first cause
    stands until the session is closed and settled."""

    stop: TurnStop
    # The inputs the session had then. It gets no more, but it can still read one of these.
    held: frozenset[int]
    # The inputs whose outcome its record did not tell when one of its last turns ended, and those
    # it did not decide about.
    uncertain: frozenset[int] = frozenset()
    undecided: frozenset[int] = frozenset()


@dataclass(slots=True)
class SessionClose:
    """A close of the session that has begun.

    It stays on the lane until all of it is done. When a step fails, the lane begins again at the
    first one that is not done."""

    reason: str
    failed: bool
    # How many tries failed, and whether the timeline says so.
    failures: int = 0
    told: bool = False
    # The background work that ends with the session, until the Agent is told.
    lost: tuple[str, ...] | None = None
    # The harness is gone and its record was read for the last time. Neither can be done twice.
    recorded: bool = False
    # The inputs whose outcome that record does not tell, and those it does not decide about.
    uncertain: frozenset[int] = frozenset()
    undecided: frozenset[int] = frozenset()
    # The batches that no session read in all their tries.
    unread: tuple[str, ...] = ()


@dataclass(slots=True)
class AgentLane:
    # What the Agent list shows of a lane is `active` and `session`: a write of either counts.
    changed: Callable[[], None] = field(default=lambda: None)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    # The lane ends: the Host stops, or the Agent moves to another one.
    leaving: asyncio.Event = field(default_factory=asyncio.Event)
    # Held for what the lane does itself and an end of the lane must not cut in two: a close, or a
    # switch of the harness.
    uncut: asyncio.Lock = field(default_factory=asyncio.Lock)
    # When a stopping Host kills the harness, on the clock of the event loop.
    kill_at: float | None = None
    tasks: asyncio.TaskGroup | None = None
    pending: dict[int, HostInboundFact] = field(default_factory=dict)
    offered: dict[str, HarnessTurn] = field(default_factory=dict)
    # Handed to a session whose record could not be read. They wait until it says whether the
    # session read them. The database keeps them unsettled, so the next Host decides as well.
    undecided: set[int] = field(default_factory=set)
    # The `epoch` in which the record was last read for them.
    decided_in: int = 0
    # How many tries in a row ended before a session read each input.
    unread: dict[int, int] = field(default_factory=dict)
    # The newest input when the last try failed; only a newer one starts new tries.
    held_through: int = 0
    controls: deque[Compact] = field(default_factory=deque)
    active: LiveTurn | None = None
    # The turn the Host is ending for its own cause. The harness can report its end, and start
    # another turn, before the Agent is told to resume it; until then the user can still stop it,
    # also after a close that failed.
    ending: LiveTurn | None = None
    session: HarnessSession | None = None
    reader: asyncio.Task[None] | None = None
    projection: asyncio.Task[None] | None = None
    # Shows what the timeline lacks while no turn runs. `unshown` says that there may be something:
    # turns or inputs were settled since the last look.
    catch_up: asyncio.Task[None] | None = None
    unshown: bool = False
    terminals: deque[Terminal] = field(default_factory=deque)
    lost: set[str] = field(default_factory=set)
    tail_dirty: bool = False
    cursor: int = 0
    # Which reading of the inbox `cursor` belongs to; closing a session starts another.
    epoch: int = 0
    # How many looks in a row left work undone; the next one waits longer.
    retries: int = 0
    opening: str | None = None
    interrupt: asyncio.Task[None] | None = None
    interrupt_target: str | None = None
    flush: bool = False
    exited: bool = False
    compacting: bool = False
    stop: SessionStop | None = None
    # Until it is done the session gets nothing, and no other session opens.
    close: SessionClose | None = None
    # What the previous Host left is settled. Nothing is offered or switched before that.
    settled: bool = False
    handoff: HostInboundFact | None = None
    handoff_wake: bool = False
    last_used: float = 0.0
    close_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @override
    def __setattr__(self, name: str, value: object) -> None:
        object.__setattr__(self, name, value)  # `slots` replaces the class `super()` names
        if name in ("active", "session"):
            self.changed()

    @property
    def task_group(self) -> asyncio.TaskGroup:
        if self.tasks is None:
            raise RuntimeError("The agent delivery lane has no owning task group")
        return self.tasks

    @property
    def busy(self) -> bool:
        return self.active is not None or self.opening is not None or self.compacting

    @property
    def publishing(self) -> bool:
        """Whether an open row on the timeline can still grow: its turn runs, or has ended and its
        record is not projected yet. An open row without this was left over."""
        projecting = self.projection is not None and not self.projection.done()
        return self.active is not None or bool(self.terminals) or projecting

    @property
    def record_read_due(self) -> bool:
        """Whether a live read of the record has something to look for. Once the session is being
        closed, only the end of a turn does: the close reads the whole record itself."""
        return bool(self.terminals) or (self.tail_dirty and self.close is None)

    def turn_to_stop(self, selection: str | None) -> StoppedTurn | None:
        """What a stop of `selection` stops; None when that turn is over."""
        for turn in (self.ending, self.active):
            if turn is not None and turn.selection == selection:
                return StoppedTurn(
                    turn.selection,
                    tuple(turn.members),
                    turn.provider_turn_id,
                    closing=self.close is not None or turn is self.ending,
                )
        return None

    def keep_terminal(self, event: TurnCompleted | TurnFaulted, active: LiveTurn | None) -> None:
        """Keep how a turn ended, with the inputs it took, until its record is projected."""
        if active is None:
            opening = () if self.opening is None else (self.opening,)
            terminal = Terminal(event, None, frozenset(opening))
        else:
            # The standing context a turn got after a compaction is no inbox input: the record
            # names none for it, so it cannot tell which record turn this is.
            keys = frozenset(
                key for key in active.keys if not key.startswith(CONTEXT_WINDOW_KEY_PREFIX)
            )
            terminal = Terminal(
                event, active.turn, keys, active.cancelled, active.started, active.view
            )
        self.terminals.append(terminal)

    def pending_handoff(self) -> HostInboundFact | None:
        handoff = self.handoff
        return None if handoff is None or handoff.receipt.inbox_id in self.undecided else handoff

    def eligible(self) -> tuple[HostInboundFact, ...]:
        """The inputs the next turn may take, in the order it takes them."""
        through = self.controls[0].through if self.controls else None
        handoff = self.pending_handoff()
        if (
            self.active is None
            and self.handoff_wake
            and handoff is not None
            and (through is None or handoff.receipt.inbox_id <= through)
        ):
            return (handoff,)
        facts = (
            self.pending[inbox_id]
            for inbox_id in sorted(self.pending)
            if inbox_id not in self.undecided and (through is None or inbox_id <= through)
        )
        # What a stop interrupted comes before the messages that arrived during it.
        return tuple(sorted(facts, key=lambda fact: not is_stop_note(fact)))

    def waking(self) -> tuple[HostInboundFact, ...]:
        """The inputs that open a turn of their own: every eligible input when any of them does.

        A quiet notice opens none; it is shown at once and waits for the next turn the lane
        starts for other input, which then takes it in the same batch."""
        facts = self.eligible()
        if any(not is_quiet_notice(fact.kind, fact.payload_json) for fact in facts):
            return facts
        return ()

    @property
    def can_compact(self) -> bool:
        if not self.controls or self.active is not None:
            return False
        through = self.controls[0].through
        return not any(
            fact.receipt.inbox_id <= through
            for batch in self.offered.values()
            for fact in batch.members
        )

    def stage(self, fact: HostInboundFact, active_handoff: tuple[int | None, bool]) -> None:
        """Queue an input that the inbox holds; of the handoffs, only the active one."""
        inbox_id = fact.receipt.inbox_id
        if fact.kind is InboxKind.HARNESS_HANDOFF:
            if active_handoff[0] == inbox_id:
                self.handoff, self.handoff_wake = fact, active_handoff[1]
        elif fact.kind in DELIVERABLE_INBOX_KINDS:
            self.pending[inbox_id] = fact
            if fact.delivery is InboxDelivery.STEER:
                self.flush = True

    def offer(self, batch: HarnessTurn, *, opens: bool) -> None:
        """Take a batch out of the queue for the session; `release` puts it back."""
        ids = {fact.receipt.inbox_id for fact in batch.members}
        for inbox_id in ids:
            _ = self.pending.pop(inbox_id, None)
        if self.handoff is not None and self.handoff.receipt.inbox_id in ids:
            self.handoff_wake = False
        self.offered[batch.key] = batch
        if opens:
            self.opening = batch.key

    def reread_inbox(self) -> None:
        self.cursor = 0
        self.epoch += 1

    def begin_to_decide(self) -> bool:
        """Whether to read the record again for the undecided inputs: once after each session, and
        before a newer input opens the next one. A session that is open writes to its record, so
        the reading waits for its end; a quiet notice opens no turn, so it is no newer input."""
        if not self.undecided or self.session is not None:
            return False
        if self.decided_in == self.epoch and not self.waking():
            return False
        self.decided_in = self.epoch
        return True

    def recheck_after(self, *, blocked: bool, change: bool, idle_left: float) -> float | None:
        """Seconds until the lane looks again although nothing woke it; None to only wait.

        Everything that can change what a lane does wakes it, except time and what happens outside
        this process: a refused start that would now work, a CLI the user signed in to."""
        if self.busy:
            self.retries = 0
        if self.busy or self.close is not None or blocked:
            return None
        if self.controls or change or (self.waking() and not self.held):
            return self.next_retry()
        self.retries = 0
        if self.session is None:
            return None
        # Background work, or the number of sessions its harness keeps open, holds an idle session
        # open past its time.
        return idle_left if idle_left > 0 else MAX_RETRY_S

    def next_retry(self) -> float:
        wait = min(2.0 ** min(self.retries, 6), MAX_RETRY_S)
        self.retries += 1
        return wait

    def release(self, key: str) -> None:
        batch = self.offered.pop(key, None)
        if self.opening == key:
            self.opening = None
        if batch is not None:
            for fact in batch.members:
                if fact.kind is not InboxKind.HARNESS_HANDOFF:
                    self.pending[fact.receipt.inbox_id] = fact
                elif fact is self.handoff:
                    self.handoff_wake = batch.inbound is fact

    @property
    def held(self) -> bool:
        return self.cursor <= self.held_through

    def count_unsent(self, facts: tuple[HostInboundFact, ...]) -> bool:
        """Count a failed try for inputs that no session was offered. After the last try they wait
        for a newer input."""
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

    def count_unread(self, uncertain: frozenset[int]) -> tuple[str, ...]:
        """Count a failed session for each input it never read; the batches that used all tries.

        It may have read the `uncertain` ones."""
        spent: list[str] = []
        for key, batch in self.offered.items():
            ids = {fact.receipt.inbox_id for fact in batch.members} - uncertain
            for inbox_id in ids:
                self.unread[inbox_id] = self.unread.get(inbox_id, 0) + 1
            if any(self.unread[inbox_id] > MAX_STOP_NOTES_IN_A_ROW for inbox_id in ids):
                spent.append(key)
        return tuple(spent)

    def session_closed(self) -> None:
        """Forget what belonged to a session that is closed and settled."""
        self.session = self.reader = self.projection = None
        self.pending.clear()
        self.offered.clear()
        self.terminals.clear()
        self.lost.clear()
        self.handoff, self.handoff_wake = None, False
        self.opening = None
        self.reread_inbox()
        self.exited = self.tail_dirty = False
        self.close = self.stop = self.ending = None

    def end_by(self, kill_at: float) -> None:
        """The Host stops, and kills the harness at `kill_at`."""
        self.kill_at = kill_at
        self.leaving.set()

    def begin_stop(self, stop: TurnStop) -> SessionStop:
        if self.stop is None:
            self.stop = SessionStop(stop, self.members_of(self.offered))
        return self.stop

    def members_of(self, keys: Iterable[str]) -> frozenset[int]:
        """The inputs of the batches of `keys` that the session still holds."""
        return frozenset(
            fact.receipt.inbox_id
            for key in keys
            if (batch := self.offered.get(key)) is not None
            for fact in batch.members
        )

    def drop_settled(self, settled: frozenset[int]) -> None:
        if self.handoff is not None and self.handoff.receipt.inbox_id in settled:
            self.handoff, self.handoff_wake = None, False
        for inbox_id in settled:
            _ = self.pending.pop(inbox_id, None)
            _ = self.unread.pop(inbox_id, None)
            self.undecided.discard(inbox_id)
        for key, batch in tuple(self.offered.items()):
            if all(fact.receipt.inbox_id in settled for fact in batch.members):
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
