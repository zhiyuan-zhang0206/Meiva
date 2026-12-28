# meiva:note
# What MMHR says in front of an input, for every harness it drives: the standing context a new window
# needs, the handoff, Recall's notes and the Agent's steps. An adapter owns only how the text reaches
# its harness, so an Agent reads the same context whichever harness runs it.
# meiva:link docs/decisions/agents/context/recall/2026-12-22-mmh-owns-standing-context-and-recall.md
from __future__ import annotations

import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.agents.messages.timestamp_policy import TimestampPolicy, TimestampSource
from base.agents.prompt.compose import note
from base.agents.to_user.steps.model import EMPTY_STEPS, AgentSteps
from base.agents.to_user.steps.render import STEPS_COMPACT_REMINDER, steps_context_text
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    InputInContext,
    InputLost,
    InputRejected,
)
from base.api_contracts.harness.values import NoteTag
from base.clock import Clock
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.domain.to_user.steps.host_store import read_agent_steps

from ..host_local import HarnessTurn, HostLocalWrites
from ..provider.context_window import ContextWindow, ReadCompaction, Steer
from ..provider.prompt_settings import AgentProfile
from .recall import InputRecall
from .recall_breaker import RecallBreaker
from .recall_record import NOTHING_OFFERED, RecallOffer, RecallRecords
from .standing import window_note


@dataclass(slots=True)
class SessionContext:
    """What one harness session has been given."""

    window: ContextWindow
    # Recall offers of inputs the harness has not accepted yet, by input key.
    offers: dict[str, RecallOffer] = field(default_factory=dict[str, RecallOffer])


@dataclass(frozen=True, slots=True)
class _EarlyRecall:
    """Recall for the input `key`, asked before the window that takes it was known."""

    key: str
    seen: RecallOffer
    answer: asyncio.Task[RecallOffer]


class InputContext:
    def __init__(
        self,
        writes: HostLocalWrites,
        clock: Clock,
        recall: InputRecall,
        *,
        timestamps: TimestampSource | None = None,
    ) -> None:
        self._writes = writes
        self._clock = clock
        self._timestamps = timestamps
        self._recall = recall
        self._breaker = RecallBreaker(clock.timers)
        self._records = RecallRecords()
        self._early: dict[UUID, _EarlyRecall] = {}

    # meiva:note
    # Opening a session and Recall each take a second or more and need nothing from each other but
    # what the window has been offered, which only the opened session can confirm. So Recall starts
    # from the Agent's record, and `lead` keeps its answer when the window turns out to match.
    @contextmanager
    def recalling(self, first: HarnessTurn, profile: AgentProfile) -> Generator[None]:
        """Run Recall for `first` while the session that will take it opens."""
        seen = self._records.seen(first.agent)
        answer = asyncio.create_task(self._ask(first, profile, seen))
        self._early[first.agent] = _EarlyRecall(first.key, seen, answer)
        try:
            yield
        except BaseException:
            del self._early[first.agent]
            _ = answer.cancel()
            raise

    async def _ask(
        self, turn: HarnessTurn, profile: AgentProfile, seen: RecallOffer
    ) -> RecallOffer:
        return await self._recall.offer(
            turn,
            profile,
            seen,
            now=self._clock.now(),
            inputs=self._inputs(),
            breaker=self._breaker,
        )

    async def _offer(
        self, turn: HarnessTurn, profile: AgentProfile, seen: RecallOffer
    ) -> RecallOffer:
        early = self._early.pop(turn.agent, None)
        if early is not None:
            if (early.key, early.seen) == (turn.key, seen):
                return await early.answer
            _ = early.answer.cancel()
        return await self._ask(turn, profile, seen)

    def _inputs(self) -> TimestampPolicy:
        return TimestampPolicy.off() if self._timestamps is None else self._timestamps.policy()

    async def lead(
        self,
        session: SessionContext,
        turn: HarnessTurn,
        profile: AgentProfile,
        read_compaction: ReadCompaction,
    ) -> str:
        """The text that goes in front of `turn`, recorded as offered under its key."""
        inputs = self._inputs()

        async def render(revision: int) -> str:
            return await window_note(
                turn,
                profile,
                revision,
                node=self._writes.node.local_node,
                now=self._clock.now(),
                inputs=inputs,
            )

        window = session.window
        boundary = await window.check(read_compaction)
        offer = await self._offer(turn, profile, self._seen(turn.agent, session))
        notes = [*(item.text for item in turn.opening_notes), *offer.notes]
        if window.fresh and not turn.opening_notes and profile.reports_steps:
            steps = steps_context_text(await asyncio.to_thread(self._steps, turn.agent))
            if steps:
                text = f"{steps}\n\n{STEPS_COMPACT_REMINDER}"
                notes.append(note(text, NoteTag.CONTEXT, now=self._clock.now(), inputs=inputs).text)
        standing = await window.offer(
            turn.key, render, boundary=boundary, read_compaction=read_compaction
        )
        session.offers[turn.key] = offer
        return "\n\n".join(notes if standing is None else (standing, *notes))

    def withdraw(self, session: SessionContext, key: str) -> None:
        """Forget what an input the harness never took would have given."""
        session.window.withdraw(key)
        _ = session.offers.pop(key, None)

    async def observe(
        self, agent: UUID, session: SessionContext, event: ArpEvent, steer: Steer
    ) -> None:
        delivered = session.window.delivered
        await session.window.observe(event, steer)
        if session.window.delivered != delivered:
            self._records.clear(agent)
        if isinstance(event, InputInContext | InputLost | InputRejected):
            offer = session.offers.pop(event.key, None)
            if offer is not None and isinstance(event, InputInContext):
                self._records.add(agent, offer)

    def _seen(self, agent: UUID, session: SessionContext) -> RecallOffer:
        """What Recall must leave out: nothing for an input that opens a new window."""
        if session.window.due:
            return NOTHING_OFFERED
        seen = self._records.seen(agent)
        for offer in session.offers.values():
            seen |= offer
        return seen

    def _steps(self, agent: UUID) -> AgentSteps:
        try:
            with self._writes.local_turn_transaction(agent, write=False) as (conn, _):
                return read_agent_steps(conn)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return EMPTY_STEPS
