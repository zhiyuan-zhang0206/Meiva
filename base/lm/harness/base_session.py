from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import TracebackType
from typing import ClassVar, Self

from base.lm.harness.delivery import (
    DeliveryLedger,
    HarnessInput,
    InputBlock,
    InputPreparation,
    LedgerStep,
    Reconciliation,
    ReconciliationUnavailableError,
    TextBlock,
)
from base.lm.harness.events import (
    AckSignal,
    BridgeEvent,
    SessionBound,
    SessionClosed,
    SessionFailed,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
    UnsolicitedOutput,
    UnsolicitedSink,
    is_droppable,
)
from base.lm.harness.process import ChildProbe, ExitStatus, PsutilChildProbe
from base.lm.harness.registry import SessionRecord, SessionRegistry
from base.lm.harness.session import (
    EVENT_STREAM_END,
    BackgroundItem,
    BackgroundKind,
    BackgroundWork,
    SessionClock,
    SessionConfig,
    SessionTotals,
)
from base.lm.harness.session.evidence.fork import (
    CloneEvidence,
    CloneIntent,
    CloneJournal,
    CloneUnknownError,
    PinnedFork,
    read_clone_epoch,
    read_clone_evidence,
    verify_effect_floor,
    write_effect_floor,
)

# meiva:note
# Shared turn-engine state machine for every external harness session adapter:
# ordered inbound turn promotion, key-based idempotency replay, bounded outbound
# delta dropping, background task-group lifecycle,
# and `SessionRegistry` binding/resumption.
# meiva:link base/lm/harness/docs/harness.md


class ForkSourceUnavailableError(RuntimeError):
    pass


# meiva:note
# The turn an input of ours started in an idle session, as far as the session needs to know it: its local
# id, the provider's name for it once known, whether an interrupt is under way and whether one can be sent yet.
# It carries no outcome and no queue: a turn is reported only by the events it produces, and what to
# deliver next is the caller's decision.
# meiva:link base/lm/harness/docs/harness.md
class ActiveTurn:
    def __init__(
        self,
        *,
        turn_id: str,
        key: str,
        blocks: tuple[InputBlock, ...],
        prepare: InputPreparation | None = None,
        accepted_input_watermark: int = 0,
    ) -> None:
        self.turn_id = turn_id
        self.input_key = key
        self.blocks = blocks
        self.accepted_input_watermark = accepted_input_watermark
        self._prepare = prepare
        self.started_at: float | None = None
        self.provider_turn_id: str | None = None
        self.interrupt_requested = False
        self.interrupt_ready = asyncio.Event()
        self.parts: list[str] = []
        self.thoughts: list[str] = []
        self.denials: list[str] = []

    def prepare_input(self) -> HarnessInput:
        entry = HarnessInput(self.input_key, self.blocks, self.accepted_input_watermark)
        return self._prepare(entry) if self._prepare is not None else entry

    @property
    def text(self) -> str:
        return "\n\n".join(b.text for b in self.blocks if isinstance(b, TextBlock)).strip()


# meiva:note
# What one session is bound to: the agent it serves, the registry that maps that agent to its
# external session id, and the sink that turns provider output the agent has not read into
# something delivered. All three are absent for a session no agent owns (a demo, a unit test).
# The sink rides here rather than as another constructor parameter because it answers the same
# question the other two do — where this session's output goes — and because every adapter
# builds one binding already, so an adapter that starts mapping unowned output needs no
# signature change (#5663).
# meiva:link base/lm/harness/docs/harness.md
@dataclass(frozen=True)
class SessionAuthority:
    is_blocked: Callable[[str], Awaitable[bool]]
    record_creation: Callable[[str, int | None], Awaitable[None]]
    epoch: int | None = None


@dataclass(frozen=True)
class SessionBinding:
    agent_id: int | None = None
    registry: SessionRegistry | None = None
    unsolicited: UnsolicitedSink | None = None
    fork_source_agent_id: int | None = None
    pinned_fork: PinnedFork | None = None
    machine: str | None = None
    authority: SessionAuthority | None = None


class BaseHarnessSession[ConfigT: SessionConfig](ExitStatus):
    # meiva:note
    # The harness this adapter drives: the registry keeps one record per (agent, harness), and
    # the adapter reads and writes only its own.
    # meiva:link base/lm/harness/docs/session-identity.md
    harness: ClassVar[str]

    def __init__(
        self,
        config: ConfigT,
        *,
        binding: SessionBinding,
        probe: ChildProbe | None = None,
        totals: SessionTotals | None = None,
        clock: SessionClock,
    ) -> None:
        self.config: ConfigT = config
        self.agent_id: int | None = binding.agent_id
        self._probe: ChildProbe = probe or PsutilChildProbe()
        self._registry: SessionRegistry | None = binding.registry
        self._authority = binding.authority
        self._resume_refused = False
        self._clock: SessionClock = clock
        self._events: asyncio.Queue[BridgeEvent | object] = asyncio.Queue()
        self._active: ActiveTurn | None = None
        self._reader: asyncio.Task[None] | None = None
        self._tasks = asyncio.TaskGroup()
        self._children: set[asyncio.Task[None]] = set()
        self._tasks_entered = False
        self._totals: SessionTotals = totals if totals is not None else SessionTotals()
        self._session_id: str | None = None
        self._model: str | None = config.model
        self._baseline: dict[int, str] = {}
        self._closed = False
        self._close_isolated: bool | None = None
        self._dropped_deltas = 0
        self._resumed_existing = False
        self._record: SessionRecord | None = None
        self._turn_seq = 0
        self._unsolicited_sink = binding.unsolicited
        self._fork_source_agent_id = (
            binding.pinned_fork.source_id
            if binding.pinned_fork is not None
            else binding.fork_source_agent_id
        )
        self._pinned_fork = binding.pinned_fork
        self._machine = binding.machine
        self._dispatch_held = False
        self._release_timer: asyncio.Task[None] | None = None
        self._unconsumed_events = 0
        self._ledger = DeliveryLedger()
        self._observed: set[str] = set()
        self._lost_background: tuple[BackgroundItem, ...] = ()
        self._live_background: tuple[BackgroundItem, ...] = ()
        self._context_digests: dict[str, str] = {}

    async def start(self, *, resume: str | None = None) -> None:
        raise NotImplementedError

    async def close(self, *, reason: str = "closed") -> None:
        raise NotImplementedError

    @property
    def close_isolated(self) -> bool | None:
        return self._close_isolated

    async def interrupt(self, *, turn_id: str | None = None) -> object:
        raise NotImplementedError

    # meiva:note
    # The one delivery operation: hand a batch of inputs to the foreground, in order. It returns when
    # the batch has been handed over, not when it was accepted: every result comes back as an event
    # (`InputReceived`, `InputInContext`, `InputRejected`, `InputLost`). Whether an input joins the
    # running turn or begins a new one is the adapter's decision, not the caller's.
    # meiva:link base/lm/harness/docs/delivery.md
    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        raise NotImplementedError

    async def steer(self, entry: HarnessInput, turn_id: str, generation: int) -> bool:
        if accepted := self.active_turn_id == turn_id and self.generation == generation:
            await self.deliver((entry,))
        return accepted

    @property
    def generation(self) -> int:
        return self._ledger.generation

    # meiva:note
    # What the harness's own durable record says about each input, for inputs handed to an earlier
    # process of this session. The record is the one the registry names for this session, so it
    # needs no running CLI. A session with no record, or a record file that is gone, raises
    # `ReconciliationUnavailableError` rather than answering NOT_FOUND for everything: only a record
    # that exists and lacks the key may let an input be delivered again.
    # meiva:link base/lm/harness/docs/delivery.md
    async def reconcile(self, keys: Sequence[str]) -> dict[str, Reconciliation]:
        record = self._record
        session_id = record.session_id if record is not None else self._session_id
        if not session_id:
            raise ReconciliationUnavailableError(
                f"agent {self.agent_id} has no {self.harness} session record to reconcile against"
            )
        return await asyncio.to_thread(self._reconcile_keys, session_id, tuple(keys))

    def _reconcile_keys(self, session_id: str, keys: tuple[str, ...]) -> dict[str, Reconciliation]:
        answers = self._read_records(session_id, keys)
        if answers is None:
            raise ReconciliationUnavailableError(
                f"{self.harness} has no durable record of session {session_id}"
            )
        return answers

    def _read_records(
        self, session_id: str, keys: Sequence[str]
    ) -> dict[str, Reconciliation] | None:
        raise NotImplementedError

    # meiva:note
    # Inputs a previous process handed to the harness that its durable record shows the harness
    # will deliver by itself (`PERSISTED_UNDELIVERED`). They are not sent again: this process only
    # learns of them, so the facts that follow (in the context, lost) settle them like any input.
    # meiva:link base/lm/harness/docs/delivery.md
    def adopt(self, keys: Sequence[str]) -> None:
        for key in keys:
            if self._ledger.phase(key) is None:
                self._ledger = self._ledger.sent(key)
                self._apply(self._ledger.received(key, AckSignal.WEAK))

    def _mint_turn_id(self) -> str:
        self._turn_seq += 1
        return f"turn-{self._turn_seq}"

    @property
    def latest_turn_id(self) -> str | None:
        return f"turn-{self._turn_seq}" if self._turn_seq else None

    # meiva:note
    # A process starts one generation above the last one this session's record names, so the count
    # keeps growing across sessions and across restarts of the host, not only across respawns of one
    # object. The new number is written to an existing record at once: a session that dies before
    # it binds still leaves the next one a higher number to start from.
    # meiva:link base/lm/harness/docs/delivery.md
    def _begin_generation(self) -> int:
        stored = self._stored_generation()
        ledger = self._ledger
        if stored > ledger.generation:
            ledger = replace(ledger, generation=stored)
        self._ledger = ledger.next_generation()
        self._persist_generation()
        return self._ledger.generation

    def _stored_generation(self) -> int:
        if self._registry is None or self.agent_id is None:
            return 0
        record = self._registry.load(self.agent_id, harness=self.harness)
        return 0 if record is None else record.generation

    def _persist_generation(self) -> None:
        if self._registry is None or self.agent_id is None:
            return
        record = self._registry.load(self.agent_id, harness=self.harness)
        if record is not None:
            self._registry.save(replace(record, generation=self._ledger.generation))
        if self._record is not None:
            self._record = replace(self._record, generation=self._ledger.generation)

    def _apply(self, step: LedgerStep) -> None:
        self._ledger = step.ledger
        for event in step.events:
            self._emit(event)

    # meiva:note
    # Startup and completion can both race a cancel. Wait on the captured ticket
    # for the adapter to finish addressing the prompt, then recheck ownership.
    async def _interrupt_target(self, turn_id: str | None) -> ActiveTurn | None:
        turn = self._active
        if turn is None or (turn_id is not None and turn.turn_id != turn_id):
            return None
        await turn.interrupt_ready.wait()
        if self._active is not turn or turn.interrupt_requested:
            return None
        turn.interrupt_requested = True
        return turn

    async def _begin(self, ticket: ActiveTurn) -> None:
        raise NotImplementedError

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        await self.close(reason="context exit")
        return False

    # meiva:note
    # An input delivered to an idle session starts a turn of ours: the turn record is created, what nobody
    # consumed while the session was idle is dropped (a turn that began from a queue the idle period filled
    # would otherwise read an event that belonged to no turn as its own, #5663), and the adapter's `_begin`
    # addresses the prompt to the CLI. This is the only place a turn of ours starts.
    # meiva:link base/lm/harness/docs/harness.md
    def _start_input_turn(
        self, entry: HarnessInput, *, prepare: InputPreparation | None = None
    ) -> ActiveTurn:
        turn = ActiveTurn(
            turn_id=self._mint_turn_id(),
            key=entry.key,
            blocks=entry.blocks,
            prepare=prepare,
            accepted_input_watermark=entry.accepted_input_watermark,
        )
        self._discard_unconsumed_events()
        self._active = turn
        _ = self._spawn(self._begin(turn))
        return turn

    # meiva:note
    # The one place a session decides which of its turns an incoming provider
    # message belongs to, so no adapter has to invent an owner. `origin_id` is the
    # provider's own name for the turn the message reports on, or None when the
    # provider does not name turns. Only a message that names the running turn's
    # own name — or names nothing at all — can be attributed to it: a name from a
    # turn this session never started, or already finished, has no owner, and the
    # caller routes it to `_unsolicited` instead. That is what keeps a provider's
    # own turn from being read as our turn's boundary (#5663).
    # meiva:link base/lm/harness/docs/harness.md
    def _claim(self, origin_id: str | None = None) -> ActiveTurn | None:
        ticket = self._active
        if ticket is None or (origin_id is not None and origin_id != ticket.provider_turn_id):
            return None
        return ticket

    # meiva:note
    # Output that belongs to no turn is inbound content, not a failure and not a
    # boundary: it is recorded in the event stream and handed to the sink, which
    # delivers it the way any other inbound reaches the agent. A session without a
    # sink (a demo, a unit test) still records it.
    # meiva:link base/lm/harness/docs/harness.md
    def _unsolicited(self, event: UnsolicitedOutput) -> None:
        self._emit(event)
        sink = self._unsolicited_sink
        if sink is not None:
            sink(event)

    def route_unsolicited(self, sink: UnsolicitedSink | None) -> None:
        """Hand output that belongs to no turn to `sink` from now on; None only records it."""
        self._unsolicited_sink = sink

    @property
    def active_turn_id(self) -> str | None:
        return self._active.turn_id if self._active is not None else None

    @property
    def active_provider_turn_id(self) -> str | None:
        return self._active.provider_turn_id if self._active is not None else None

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def model(self) -> str | None:
        return self._model

    @property
    def record(self) -> SessionRecord | None:
        return self._record

    @property
    def resumed(self) -> bool:
        return self._resumed_existing

    @property
    def totals(self) -> SessionTotals:
        return self._totals

    @property
    def dropped_deltas(self) -> int:
        return self._dropped_deltas

    @property
    def dropped_events(self) -> int:
        return self._dropped_deltas

    # meiva:note
    # Events dropped because no turn was running when they arrived: the counter a
    # session's owner reads to see whether an idle provider said something nobody took.
    # meiva:link base/lm/harness/docs/attribution.md
    @property
    def unconsumed_events(self) -> int:
        return self._unconsumed_events

    async def events(self) -> AsyncIterator[BridgeEvent]:
        while True:
            event = await self._events.get()
            if event is EVENT_STREAM_END or not isinstance(event, BridgeEvent):
                return
            yield event

    def _now_iso(self) -> str:
        now = self._clock.now()
        return now.isoformat(timespec="seconds")

    def _monotonic(self) -> float:
        return self._clock.monotonic()

    async def _resolve_resume(self, resume: str | None) -> str | None:
        record = (
            self._registry.load(self.agent_id, harness=self.harness)
            if (self._registry is not None and self.agent_id is not None)
            else None
        )
        resolved = resume or (record.session_id if record else None)
        if resolved is not None and await self._resume_blocked(resolved):
            self._resume_refused = True
            return None
        if resolved is not None:
            self._resumed_existing = True
        if resume is None and record is not None:
            self._record = record
            self._lost_background = record.background
            self._context_digests = dict(record.context_digests)
        return resolved

    async def _resume_blocked(self, session_id: str) -> bool:
        return self._authority is not None and await self._authority.is_blocked(session_id)

    async def _record_creation(self, session_id: str, epoch: int | None = None) -> None:
        if self._authority is not None:
            await self._authority.record_creation(session_id, epoch)

    # meiva:note
    # A fork's first start. When this agent was born as a fork, has no session of its own on this
    # harness, and the caller named no session to resume, the session to clone is the source agent's
    # registered one on this harness and machine. The host passes a source only while it runs on the
    # child's harness, so an older record the source kept on another harness is never cloned. A
    # source with no record here (it never started a session, or it runs on another machine) is a
    # refusal, never a quiet fresh session: a fork that silently lost its inherited conversation is
    # the wrong agent. Cloning counts as resuming, so the handoff document is not co-delivered: the
    # inherited conversation already holds it.
    # meiva:link base/lm/harness/docs/fork.md
    def _fork_origin(self, resolved: str | None) -> SessionRecord | None:
        if (
            resolved
            or self._fork_source_agent_id is None
            or self._registry is None
            or self._resume_refused
        ):
            return None
        if self._pinned_fork is not None and self._machine != self._pinned_fork.source_machine:
            raise ForkSourceUnavailableError("an unbound fork must start on its source machine")
        source = self._registry.load(self._fork_source_agent_id, harness=self.harness)
        if source is None:
            raise ForkSourceUnavailableError(
                f"agent {self.agent_id} is a fork of agent {self._fork_source_agent_id}, but "
                f"this machine holds no CLI session for that agent to clone (it never started "
                f"one, or it runs on another machine); a fork cannot start without its source's "
                f"conversation"
            )
        if self._pinned_fork is not None and source.session_id != self._pinned_fork.locator:
            raise ForkSourceUnavailableError(
                f"fork source session {self._pinned_fork.locator} is no longer in the registry"
            )
        self._resumed_existing = True
        return source

    def _clone_path(self) -> Path:
        if self._registry is None or self.agent_id is None:
            raise CloneUnknownError("a fork needs a local session registry")
        operation = str(self._pinned_fork.operation) if self._pinned_fork is not None else "legacy"
        return self._registry.path(self.agent_id, self.harness).with_suffix(f".clone-{operation}")

    def _clone_journal(self, origin: SessionRecord) -> CloneJournal:
        path = self._clone_path()
        if self.agent_id is None:
            raise CloneUnknownError("a fork needs an owning agent")
        operation = str(self._pinned_fork.operation) if self._pinned_fork is not None else "legacy"
        return CloneJournal(
            path,
            CloneIntent(operation, origin.session_id, self.agent_id, str(self.config.cwd)),
            self._authority.epoch if self._authority is not None else None,
        )

    async def _known_clone(self, resume: str | None) -> CloneEvidence | None:
        if self._fork_source_agent_id is None or self._registry is None or self._resume_refused:
            return None
        evidence = await asyncio.to_thread(read_clone_evidence, self._clone_path())
        if evidence is not None and await self._resume_blocked(evidence.context.child_session_id):
            self._resume_refused = True
            return None
        if (
            evidence is not None
            and resume is not None
            and evidence.context.child_session_id != resume
        ):
            raise CloneUnknownError("clone_unknown: registry and clone evidence disagree")
        if evidence is not None and resume is not None:
            await self._record_clone_creation(evidence)
        return evidence

    async def _record_clone_creation(self, evidence: CloneEvidence) -> None:
        if self._authority is not None:
            epoch = await asyncio.to_thread(read_clone_epoch, self._clone_path())
            if epoch is not None:
                await self._record_creation(evidence.context.child_session_id, epoch)

    async def _bind_clone(self, evidence: CloneEvidence) -> str:
        if self._registry is None or self.agent_id is None:
            raise CloneUnknownError("a fork needs a local session registry")
        await asyncio.to_thread(verify_effect_floor, evidence.effect_floor)
        await self._record_clone_creation(evidence)
        await asyncio.to_thread(
            write_effect_floor,
            self._registry.path(self.agent_id, self.harness).with_suffix(".floor"),
            evidence,
        )
        self._session_id = evidence.context.child_session_id
        self._resumed_existing = True
        await self._bind()
        return self._session_id

    async def _bind(self) -> None:
        if self._registry is None or self.agent_id is None or not self._session_id:
            return
        previous = self._registry.load(self.agent_id, harness=self.harness)
        if previous is not None and previous.session_id != self._session_id:
            previous = None
        if previous is None and not self._resumed_existing:
            await self._record_creation(self._session_id)
        now = self._now_iso()
        self._record = SessionRecord(
            agent_id=self.agent_id,
            session_id=self._session_id,
            cwd=str(self.config.cwd),
            model=self._model or self.config.model or "",
            created_at=previous.created_at if previous is not None else now,
            updated_at=now,
            resumes=(previous.resumes if previous is not None else 0)
            + (1 if self._resumed_existing else 0),
            harness=self.harness,
            generation=self._ledger.generation,
            background=(*self._lost_background, *self._live_background),
            context_digests=dict(self._context_digests),
        )
        self._registry.save(self._record)
        self._emit(
            SessionBound(
                agent_id=self.agent_id, session_id=self._session_id, resumed=self._resumed_existing
            )
        )

    def _touch(self) -> None:
        if self._registry is None or self._record is None:
            return
        self._record = replace(self._record, updated_at=self._now_iso())
        self._registry.save(self._record)

    # meiva:note
    # The background work this session's CLI holds, written to the record every time the set
    # changes. What a restart loses has to survive the process that held it, and a host that dies
    # cannot write at the moment it dies, so the record is kept current instead. `lost` is what a
    # previous process left behind and nobody has told the agent about yet; it stays in the
    # record until `take_lost_background` hands it over.
    # meiva:link base/lm/harness/docs/background-work.md
    def _persist_background(self, live: tuple[BackgroundItem, ...]) -> None:
        if live == self._live_background:
            return
        self._live_background = live
        self._write_background()

    def _write_background(self) -> None:
        if self._registry is None or self._record is None:
            return
        self._record = replace(
            self._record, background=(*self._lost_background, *self._live_background)
        )
        self._registry.save(self._record)

    # meiva:note
    # A process the session itself replaced (Antigravity respawns `agy` after an interrupt) took
    # its background work with it: it joins what the previous process left, for the next turn's
    # note, and the live set starts empty. Work known lost at retirement stays reportable after
    # its former deadline so a slow reopen or retry cannot erase that notice.
    def _lose_background(self, items: tuple[BackgroundItem, ...]) -> None:
        if not items:
            return
        self._lost_background = (
            *self._lost_background,
            *(replace(item, until=None) for item in items),
        )
        self._live_background = ()
        self._write_background()

    # meiva:note
    # The read-only question the bridge and the host ask: what is this session's CLI holding that
    # a close would drop. The base answers nothing; an adapter that can see its CLI's background
    # work overrides it. A turn the CLI began on its own and is still running counts: closing the
    # CLI then would cut the turn, and a session that is mid-turn is not idle.
    # meiva:link base/lm/harness/docs/background-work.md
    def background_work(self) -> BackgroundWork:
        return BackgroundWork(self._observed_turn_items())

    def _observed_turn_items(self) -> tuple[BackgroundItem, ...]:
        if self._closed or not self._observed:
            return ()
        return (BackgroundItem(BackgroundKind.TURN, "a turn the CLI started by itself is running"),)

    # meiva:note
    # The contributed context this conversation has been given (see `SessionRecord.context_digests`).
    # A resumed session starts from its record; a fresh or forked one starts empty. Recording merges
    # into the record at once when the session is bound, and `_bind` carries it otherwise.
    # meiva:link base/lm/harness/docs/harness.md
    @property
    def context_digests(self) -> Mapping[str, str]:
        return dict(self._context_digests)

    def record_context_digests(self, digests: Mapping[str, str]) -> None:
        merged = {**self._context_digests, **digests}
        if merged == self._context_digests:
            return
        self._context_digests = merged
        if self._registry is None or self._record is None:
            return
        self._record = replace(self._record, context_digests=dict(merged))
        self._registry.save(self._record)

    def take_lost_background(self) -> tuple[BackgroundItem, ...]:
        lost, self._lost_background = self._lost_background, ()
        if lost:
            self._write_background()
        return lost

    def _complete(self, turn: ActiveTurn) -> None:
        turn.interrupt_ready.set()
        if self._active is turn:
            self._active = None
        self._touch()

    # meiva:note
    # Idle means nothing of ours or the harness's is running: no ticket, no turn the harness began on
    # its own (`_observed`), and no hold. A turn we start while the harness runs one of its own would
    # land in the middle of it, so the adapter hands it to the running turn or refuses it.
    def _idle(self) -> bool:
        return self._active is None and not self._observed and not self._dispatch_held

    # meiva:note
    # A provider can run a turn of its own — the CLI answers a background-task
    # notification it injected without us — and while it does, its messages belong to
    # that turn. Holding dispatch keeps `_active` empty for its duration, so its text
    # takes the same path as any other idle message instead of being collected into a
    # turn of ours and committed as our reply. The bound exists because a provider
    # that never reports the end of its turn must cost one wait, not a wedged agent.
    # meiva:link base/lm/harness/docs/harness.md
    def _hold_dispatch(self, seconds: float) -> None:
        if seconds <= 0:
            raise ValueError(f"a dispatch hold must expire, got {seconds}s")
        self._dispatch_held = True
        if self._release_timer is not None:
            self._release_timer.cancel()
        self._release_timer = self._spawn(self._release_after(seconds))

    async def _release_after(self, seconds: float) -> None:
        await self._clock.asleep(seconds)
        self._release_dispatch()

    def _release_dispatch(self) -> None:
        if not self._dispatch_held:
            return
        self._dispatch_held = False
        timer, self._release_timer = self._release_timer, None
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()

    # meiva:note
    # A turn sees only what happened during it. Whatever nobody consumed while the
    # session was idle is dropped here, at the one instant that is atomic with the
    # ticket becoming active. Left in the queue, an event that belonged to no turn —
    # a provider's report about its own turn, a leftover completion — is read by the
    # next turn as its own outcome, which is how an idle session poisoned a turn it
    # had nothing to do with (#5663). Provider-started turns carry their own identity and must reach
    # the event pump even when new input is dispatched before it drains the queue.
    # meiva:link base/lm/harness/docs/harness.md
    def _discard_unconsumed_events(self) -> None:
        keep: list[object] = []
        observed: set[str] = set()
        while True:
            try:
                event = self._events.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not isinstance(event, BridgeEvent):
                keep.append(event)
                break
            if isinstance(event, TurnStarted) and event.origin is TurnOrigin.HARNESS:
                observed.add(event.turn_id)
            if getattr(event, "turn_id", None) in observed:
                keep.append(event)
            else:
                self._unconsumed_events += 1
        for event in keep:
            self._events.put_nowait(event)

    def _fail_turn(self, turn: ActiveTurn, exc: BaseException) -> None:
        turn.interrupt_ready.set()
        self._emit(TurnFaulted(turn_id=turn.turn_id, error=f"turn failed: {exc}"))
        if self._active is turn:
            self._active = None

    def _fail_active(self, exc: BaseException) -> None:
        turn = self._active
        if turn is not None:
            self._fail_turn(turn, exc)

    def _emit(self, event: BridgeEvent) -> None:
        if is_droppable(event) and self._events.qsize() >= self.config.max_buffered_events:
            self._dropped_deltas += 1
            return
        self._events.put_nowait(event)

    async def _enter_tasks(self) -> None:
        if not self._tasks_entered:
            await self._tasks.__aenter__()
            self._tasks_entered = True

    def _spawn(self, coro: Coroutine[object, object, None]) -> asyncio.Task[None]:
        task = self._tasks.create_task(coro)
        self._children.add(task)
        task.add_done_callback(self._on_task_done)
        return task

    def _on_task_done(self, task: asyncio.Task[None]) -> None:
        self._children.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self._emit(SessionFailed(error=f"background task failed: {error}"))

    async def _cancel_children(self) -> None:
        children = [task for task in self._children if not task.done()]
        for task in children:
            task.cancel()
        if children:
            await asyncio.gather(*children, return_exceptions=True)

    async def _close_tasks(self) -> None:
        self._reader = None
        await self._cancel_children()
        if self._tasks_entered:
            self._tasks_entered = False
            try:
                await self._tasks.__aexit__(None, None, None)
            except ExceptionGroup as group:
                self._emit(SessionFailed(error=f"session tasks failed: {group!r}"))

    def _finish_close(self, reason: str) -> None:
        self._emit(SessionClosed(turn_id=None, reason=reason))
        self._events.put_nowait(EVENT_STREAM_END)
