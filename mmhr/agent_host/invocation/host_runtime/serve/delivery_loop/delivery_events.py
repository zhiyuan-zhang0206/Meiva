"""The one event consumer of a resident harness session: turns, steps and record projection."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from base.api_contracts.conversation.timeline.timeline_v4 import TimelineItemV4
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    AssistantText,
    ContextCompacted,
    InputInContext,
    InputLost,
    InputRejected,
    ReasoningText,
    SessionClosed,
    SessionFailed,
    SessionStarted,
    StreamEndReason,
    TextBlockCompleted,
    TimelineItemAdded,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnFaulted,
    TurnStarted,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock import Clock
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session.failure import HarnessConfigurationError
from base.log import logger
from mmhr.agent_host.invocation.host_local import (
    HostLocalWrites,
)
from mmhr.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
)

from .delivery_session import (
    AgentLane,
    LiveTurn,
    SessionDriver,
)
from .lane_records import LaneRecords
from .live_timeline import LiveTimeline

# What shows that a turn still works. The open turn keeps the time of the last one.
_PROGRESS = (
    InputInContext,
    ToolUse,
    ToolResult,
    AssistantText,
    ReasoningText,
    TextBlockCompleted,
    TimelineItemAdded,
)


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
        enrich_item: Callable[[UUID, TimelineItemV4], TimelineItemV4] | None = None,
    ) -> None:
        self._clock, self._driver = clock, driver
        self._records = LaneRecords(writes, clock.now)
        self._timeline = LiveTimeline(
            self._records,
            clock.now,
            publish_item,
            publish_delta,
            timeline_changed,
            enrich_item=enrich_item,
        )
        self._lane_changed = writes.changes.mark
        self._mint_selection = mint_selection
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
        self._timeline.changed(agent)

    async def close_left_open(self, agent: UUID) -> None:
        await self._timeline.close_left_open(agent, self.running_turn_id(agent))

    def running_turn_id(self, agent: UUID) -> str | None:
        active = self._active(agent)
        return None if active is None else active.selection

    def _open_turn(self, state: AgentLane, session: HarnessSession, active: LiveTurn) -> OpenTurn:
        at = self.now().astimezone(UTC).isoformat()
        stop = None if state.stop is None else state.stop.stop
        return active.open_turn(session, at, stop)

    async def _started(
        self, agent: UUID, state: AgentLane, session: HarnessSession, event: TurnStarted
    ) -> None:
        identity = self._driver.session_identity(session)
        active = LiveTurn(event, self._mint_selection(), self.now(), identity)
        state.active = active
        state.opening = None
        for key in event.keys:
            state.attribute(key, active)

        active.view = self._timeline.begin(
            agent, event, active.selection, active.provider_turn, Harness(session.harness)
        )
        await self._records.open_turn(agent, self._open_turn(state, session, active))
        self.notify_timeline(agent)

    async def _finished(self, agent: UUID, state: AgentLane) -> None:
        active = state.active
        state.last_used = self._clock.monotonic()
        state.flush = False
        if active is not None:
            active.finished.set()
            # Active until that is saved: if it fails, the close of the session ends the turn.
            await self._records.end_turn(agent, active.provider_turn)
            state.active = None
        if self._on_turn_finished is not None:
            self._on_turn_finished()
        self.notify_timeline(agent)

    async def _observe_identity(
        self, agent: UUID, state: AgentLane, session: HarnessSession, event: ArpEvent
    ) -> LiveTurn | None:
        if isinstance(event, TurnStarted):
            if state.active is not None:
                await self._finished(agent, state)
            await self._started(agent, state, session, event)
        active = state.active
        if active is None or getattr(event, "turn_id", None) != active.turn.turn_id:
            return None
        if isinstance(event, InputInContext):
            state.attribute(event.key, active)
        if isinstance(event, _PROGRESS):
            await self._records.open_turn(agent, self._open_turn(state, session, active))
        if isinstance(event, InputInContext):
            if (offered := state.offered.get(event.key)) is not None:
                await self._timeline.mark_delivered(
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

    async def _settle_ending_turn(self, agent: UUID, state: AgentLane, event: ArpEvent) -> None:
        active = state.active
        if active is None or active.view is None:
            return
        if isinstance(event, TurnStarted) or (
            isinstance(event, (TurnCompleted, TurnFaulted)) and event.turn_id == active.turn.turn_id
        ):
            await self._timeline.finish(agent, active.view)

    async def _observe(
        self, agent: UUID, state: AgentLane, session: HarnessSession, event: ArpEvent
    ) -> None:
        await self._settle_ending_turn(agent, state, event)
        active = await self._observe_identity(agent, state, session, event)
        if await self._driver.observe_event(agent, session, event):
            state.exited = True
        await self._observe_boundary(agent, state, event, active)
        if state.record_read_due:
            self._schedule_projection(agent, state, session)
        if active is not None and active.view is not None:
            await self._timeline.observe(agent, active.view, event, active.keys)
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
            while state.record_read_due:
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
                # Losing the live receipt does not prove the writer missed the input.
                undecided = (
                    record.undecided & state.members_of(over)
                    | state.members_of(lost) - record.consumed - uncertain
                )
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
                state.unshown = True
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
