"""The one event consumer of a resident harness session: turns, steps and record projection."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import TimelineItemStatus, TimelineItemV4
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    ContextCompacted,
    InputInContext,
    InputLost,
    InputRejected,
    SessionClosed,
    SessionFailed,
    SessionStarted,
    StreamEndReason,
    TurnCompleted,
    TurnFaulted,
    TurnStarted,
)
from base.api_contracts.harness.values import TimelineItem, work_item_id
from base.clock import Clock
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session.failure import HarnessConfigurationError
from base.log import logger
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.provider.reply_stream import ProviderReplyDrafts
from meiva_meta_harness.agent_host.invocation.provider.work_steps import (
    ProviderWorkSteps,
    appended_text,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
)

from .delivery_session import (
    AgentLane,
    LiveTurn,
    SessionDriver,
)
from .lane_records import LaneRecords


class SessionEvents:
    """What a lane's harness session reports, and what the lane records and publishes of it."""

    def __init__(
        self,
        writes: HostLocalWrites,
        clock: Clock,
        driver: SessionDriver,
        *,
        mint_selection: Callable[[], str],
        publish_item: Callable[[UUID, TimelineItemV4], None] | None,
        publish_delta: Callable[[UUID, str, str, str], None] | None,
        timeline_changed: Callable[[UUID], None] | None,
        on_turn_finished: Callable[[], None] | None,
    ) -> None:
        self._clock, self._driver = clock, driver
        self._records = LaneRecords(writes, clock.now)
        self._lane_changed = writes.changes.mark
        self._mint_selection = mint_selection
        self._publish_item, self._publish_delta = publish_item, publish_delta
        self._timeline_changed = timeline_changed
        self._on_turn_finished = on_turn_finished
        self._agents: dict[UUID, AgentLane] = {}

    def now(self) -> datetime:
        return self._clock.now()

    def _lane(self, agent: UUID) -> AgentLane:
        state = self._agents.get(agent)
        if state is None:
            state = self._agents[agent] = AgentLane(changed=self._lane_changed)
        return state

    def _active(self, agent: UUID) -> LiveTurn | None:
        state = self._agents.get(agent)
        return None if state is None else state.active

    def notify_timeline(self, agent: UUID) -> None:
        if self._timeline_changed is not None:
            self._timeline_changed(agent)

    async def close_left_open(self, agent: UUID) -> None:
        """Close the steps of a turn that ended, or was killed, before they did.

        Only the running turn has open steps. A record read later can still complete them."""
        active = self._active(agent)
        closed = await self._records.close_steps(
            agent, None if active is None else active.selection
        )
        if self._publish_item is not None:
            for item in closed:
                self._publish_item(agent, item)

    async def _mark_inboxes_delivered(self, agent: UUID, inbox_ids: Sequence[int]) -> None:
        updated = await self._records.mark_delivered(agent, inbox_ids)
        if updated and self._publish_item is None:
            self.notify_timeline(agent)
        elif self._publish_item is not None:
            for item in updated:
                self._publish_item(agent, item)

    def _open_turn(self, state: AgentLane, active: LiveTurn) -> OpenTurn:
        return active.open_turn(state.session, self.now().astimezone(UTC).isoformat())

    async def _started(self, agent: UUID, state: AgentLane, event: TurnStarted) -> None:
        active = LiveTurn(event, self._mint_selection(), self.now())
        state.active = active
        state.opening = None
        for key in event.keys:
            state.attribute(key, active)

        session = state.session
        harness_enum = Harness(session.harness) if session is not None else None

        async def publish(item: TimelineItem) -> None:
            await self._publish_step(agent, state, active, item, harness_enum)

        active.steps = ProviderWorkSteps(publish, clock=self.now)
        if session is not None:

            async def draft(block: str, text: str) -> None:
                if not text or self._publish_delta is None or state.active is not active:
                    return
                item_id = work_item_id("assistant_message", block)
                rev = active.stream_revs.get(item_id)
                if rev is None and self._publish_item is not None:
                    stored = await self._records.open_reply(
                        agent, item_id, turn_id=active.selection, harness=harness_enum
                    )
                    if stored is None:
                        return
                    rev = stored.rev
                    active.stream_revs[item_id] = rev
                    self._publish_item(agent, stored)
                if rev is not None:
                    self._publish_delta(agent, item_id, rev, text)

            active.drafts = ProviderReplyDrafts(Harness(session.harness), draft)
        await self._records.open_turn(agent, self._open_turn(state, active))
        self.notify_timeline(agent)

    async def _publish_step(
        self,
        agent: UUID,
        state: AgentLane,
        active: LiveTurn,
        item: TimelineItem,
        harness: Harness | None,
    ) -> None:
        previous, active.work[item.item_id] = active.work.get(item.item_id), item
        if self._publish_item is None:
            self.notify_timeline(agent)
            return
        appended = appended_text(previous, item)
        rev = active.stream_revs.get(item.item_id)
        if appended is not None and rev is not None:
            if self._publish_delta is not None:
                self._publish_delta(agent, item.item_id, rev, appended)
            return
        stored = await self._records.save_step(
            agent,
            item,
            turn_id=active.selection,
            harness=harness,
            open_turn=self._open_turn(state, active) if state.active is active else None,
        )
        if stored is None:
            return
        if stored.status is TimelineItemStatus.STREAMING:
            active.stream_revs[stored.item_id] = stored.rev
        else:
            _ = active.stream_revs.pop(stored.item_id, None)
        self._publish_item(agent, stored)

    async def _finished(self, agent: UUID, state: AgentLane) -> None:
        active, state.active = state.active, None
        state.last_used = self._clock.monotonic()
        state.flush = False
        if active is not None:
            active.finished.set()
            await self._records.end_turn(agent, active.provider_turn_id)
        if self._on_turn_finished is not None:
            self._on_turn_finished()
        self.notify_timeline(agent)

    async def _observe_identity(
        self, agent: UUID, state: AgentLane, event: ArpEvent
    ) -> LiveTurn | None:
        if isinstance(event, TurnStarted):
            if state.active is not None:
                await self._finished(agent, state)
            await self._started(agent, state, event)
        active = state.active
        if active is None or getattr(event, "turn_id", None) != active.turn.turn_id:
            return None
        if isinstance(event, InputInContext):
            state.attribute(event.key, active)
            await self._records.open_turn(agent, self._open_turn(state, active))
            if (offered := state.offered.get(event.key)) is not None:
                await self._mark_inboxes_delivered(
                    agent, tuple(fact.receipt.inbox_id for fact in offered.members)
                )
            self.notify_timeline(agent)
        return active

    async def _observe_turn_end(
        self,
        agent: UUID,
        state: AgentLane,
        event: TurnCompleted | TurnFaulted,
        active: LiveTurn | None,
    ) -> None:
        if isinstance(event, TurnFaulted):
            if state.exited or state.close is not None:
                # The session ended under the turn. Closing it settles the turn as a stop.
                return
            state.exited = state.opening is not None
        state.keep_terminal(event, active)
        if active is not None:
            await self._finished(agent, state)

    async def _observe_boundary(
        self, agent: UUID, state: AgentLane, event: ArpEvent, active: LiveTurn | None
    ) -> None:
        match event:
            case InputRejected(key=key):
                state.release(key)
            case InputLost(key=key):
                state.lost.add(key)
                state.tail_dirty = True
            case TurnCompleted() | TurnFaulted():
                await self._observe_turn_end(agent, state, event, active)
            case ContextCompacted() | SessionStarted():
                state.tail_dirty = True
            case SessionFailed(error=error, stream_end=end):
                logger.warning("Harness session failed for agent {}: {}", agent, error)
                if end is not None and end.reason is StreamEndReason.CONFIGURATION_ERROR:
                    await self._note_refusal(agent, HarnessConfigurationError(error))
                state.exited = True
            case SessionClosed():
                state.exited = True
            case _:
                pass

    async def _settle_ending_turn(self, state: AgentLane, event: ArpEvent) -> None:
        # Open text lives only in memory. Save it before the turn closes and its record is projected.
        active = state.active
        if active is None or active.steps is None:
            return
        if isinstance(event, TurnStarted) or (
            isinstance(event, (TurnCompleted, TurnFaulted)) and event.turn_id == active.turn.turn_id
        ):
            await active.steps.finish()

    async def _observe(
        self, agent: UUID, state: AgentLane, session: HarnessSession, event: ArpEvent
    ) -> None:
        await self._settle_ending_turn(state, event)
        active = await self._observe_identity(agent, state, event)
        if await self._driver.observe_event(agent, session, event):
            state.exited = True
        await self._observe_boundary(agent, state, event, active)
        if state.terminals or state.tail_dirty:
            self._schedule_projection(agent, state, session)
        if active is not None and active.steps is not None:
            drafts = active.drafts
            if drafts is not None:
                await drafts.observe(event, active.turn.turn_id, admitted=True)
            await active.steps.observe(
                event,
                (active.turn.turn_id, active.turn.generation),
                admitted=True,
                input_keys=active.keys,
                reply_proven=drafts is not None and drafts.proves_reply(event),
            )
        state.wake.set()

    async def _read(self, agent: UUID, state: AgentLane, session: HarnessSession) -> None:
        try:
            async for event in session.events():
                if state.session is not session:
                    return
                await self._observe(agent, state, session, event)
        except Exception:
            logger.opt(exception=True).warning("Harness event stream failed for agent {}", agent)
        finally:
            state.exited = True
            state.wake.set()

    def _schedule_projection(self, agent: UUID, state: AgentLane, session: HarnessSession) -> None:
        if state.projection is None or state.projection.done():
            state.projection = state.task_group.create_task(
                self._project_live(agent, state, session)
            )

    async def _project_live(self, agent: UUID, state: AgentLane, session: HarnessSession) -> None:
        try:
            while state.terminals or state.tail_dirty:
                terminal = state.terminals.popleft() if state.terminals else None
                state.tail_dirty = False
                lost, state.lost = state.lost, set()
                record = await self._driver.project(
                    agent,
                    session,
                    writer_alive=True,
                    terminal=terminal,
                    submitted=tuple(state.offered.values()),
                )
                state.drop_settled(record.consumed)
                if terminal is not None:
                    await self.close_left_open(agent)
                # The session may still be working on the other inputs it holds.
                over = lost if terminal is None else lost | terminal.keys
                uncertain = record.uncertain & state.members_of(over)
                undecided = record.undecided & state.members_of(over)
                state.undecided |= undecided
                if state.stop is not None:
                    # Settled with the stop, which tells the Agent of them.
                    state.stop.uncertain |= uncertain
                    state.stop.undecided |= undecided
                elif uncertain or undecided:
                    await self._records.settle_uncertain(agent, uncertain, undecided=undecided)
                for key in over:
                    if key in lost or undecided & state.members_of((key,)):
                        state.release(key)
                # A failed turn owns its lost inputs; they are not offered again.
                state.drop_settled(record.consumed | uncertain)
                state.wake.set()
                self.notify_timeline(agent)
        except Exception:
            logger.opt(exception=True).warning(
                "Harness record projection failed for agent {}", agent
            )
            state.exited = True
            state.wake.set()

    async def _note_refusal(self, agent: UUID, error: Exception) -> None:
        await self._records.note_refusal(agent, error)
        self.notify_timeline(agent)
