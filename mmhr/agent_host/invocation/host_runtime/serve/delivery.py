"""Host-owned input ordering and one event consumer per resident harness session."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext, suppress
from dataclasses import replace
from datetime import UTC
from uuid import UUID

from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline.timeline_v4 import TimelineItemV4
from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock import Clock
from base.lm.harness.base_session import BaseHarnessSession
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session import BackgroundItem, InputsNotWrittenError
from base.lm.harness.session.failure import HarnessConfigurationError, HarnessStillRunningError
from base.log import logger
from mmhr.agent_host.invocation.completion import to_its_end
from mmhr.agent_host.invocation.external.resident_policy import (
    ResidentPolicy,
    ResidentState,
    evictions,
)
from mmhr.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalWrites,
    PreviousTurn,
    SenderLookup,
)
from mmhr.agent_host.invocation.hosted_memory import HostedMemory
from mmhr.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
)
from mmhr.agent_host.invocation.settlement.open_turn import (
    StopCause,
    TurnStop,
)
from mmhr.agent_host.invocation.settlement.stop_note import (
    MAX_STOP_NOTES_IN_A_ROW,
)
from mmhr.domain.inbox.host_write import InboundRequest
from mmhr.domain.inbox.sqlite_store import HostInboundFact

from .delivery_loop.delivery_events import SessionEvents
from .delivery_loop.delivery_session import (
    AgentLane,
    Compact,
    LiveTurn,
    SessionClose,
    SessionDriver,
    SessionStop,
)
from .host_stop import HARNESS_KILL_S, run_until_stopped

_PAGE = 128
_DEFAULT_POLICY = ResidentPolicy()


class DeliveryService(SessionEvents):
    def __init__(
        self,
        writes: HostLocalWrites,
        clock: Clock,
        driver: SessionDriver,
        *,
        mint_selection: Callable[[], str],
        sender_lookup: Callable[[UUID], SenderLookup | None] | None = None,
        hosted_context: Callable[[UUID], HostedMemory | None] | None = None,
        active_handoff: Callable[[UUID], tuple[int | None, bool]] | None = None,
        opening_notes: Callable[[HarnessTurn], tuple[object, ...]] | None = None,
        turn_start: Callable[[UUID], None] | None = None,
        previous_turn: Callable[[UUID], Awaitable[PreviousTurn | None]] | None = None,
        publish_item: Callable[[UUID, TimelineItemV4], None] | None = None,
        publish_delta: Callable[[UUID, str, str, str], None] | None = None,
        timeline_changed: Callable[[UUID], None] | None = None,
        enrich_item: Callable[[UUID, TimelineItemV4], TimelineItemV4] | None = None,
        admit: Callable[[UUID], Awaitable[bool]] | None = None,
        pending_change: Callable[[UUID], bool] | None = None,
        holds_turn: Callable[[UUID], bool] | None = None,
        hands_over: Callable[[UUID], bool] | None = None,
        block_new_claims: Callable[[], bool] | None = None,
        on_turn_finished: Callable[[], None] | None = None,
        deploying: Callable[[], bool] | None = None,
        agent_lock: Callable[[UUID], asyncio.Lock] | None = None,
        policy: ResidentPolicy = _DEFAULT_POLICY,
        kill_after_s: float = HARNESS_KILL_S,
    ) -> None:
        super().__init__(
            writes,
            clock,
            driver,
            mint_selection=mint_selection,
            publish_item=publish_item,
            publish_delta=publish_delta,
            timeline_changed=timeline_changed,
            on_turn_finished=on_turn_finished,
            enrich_item=enrich_item,
        )
        self._writes = writes
        self._sender_lookup, self._hosted_context = sender_lookup, hosted_context
        self._active_handoff, self._opening_notes = active_handoff, opening_notes
        self._turn_start = turn_start
        self._previous_turn = previous_turn
        # `pending_change`: admission has something to do. `holds_turn`: no turn may start before it.
        self._admit, self._pending_change = admit, pending_change
        self._holds_turn, self._hands_over = holds_turn, hands_over
        self._block_new_claims = block_new_claims
        self._agent_lock, self._policy = agent_lock, policy
        self._deploying, self._kill_after_s = deploying, kill_after_s
        kept = ", ".join(f"{harness} {number}" for harness, number in policy.keep_open.items())
        logger.info("Idle harness sessions kept open: {}", kept or "none")

    @property
    def writes(self) -> HostLocalWrites:
        return self._writes

    @property
    def running_count(self) -> int:
        return sum(state.busy for state in self._agents.values())

    def busy(self, agent: UUID) -> bool:
        return self._lane(agent).busy

    def publishing(self, agent: UUID) -> bool:
        return self._lane(agent).publishing

    def running_inbox(self, agent: UUID) -> int | None:
        active = self._active(agent)
        return None if active is None else min(active.members, default=None)

    def running_inputs(self, agent: UUID) -> tuple[int, ...]:
        active = self._active(agent)
        return () if active is None else tuple(active.members)

    async def _settle_previous_host(self, agent: UUID, state: AgentLane) -> None:
        """The first step of a lane, under the Agent's lock. A failure leaves the lane unsettled:
        it offers nothing, and its next wake tries again."""
        if state.settled:
            return
        try:
            state.undecided.update(await self._driver.startup(agent))
        except HarnessStillRunningError as error:
            if state.retries == MAX_STOP_NOTES_IN_A_ROW:
                await self._note_refusal(agent, error)
            raise
        await self.close_left_open(agent)
        state.settled = state.unshown = True

    def _blocked(self) -> bool:
        return self._block_new_claims is not None and self._block_new_claims()

    async def _drain(self, agent: UUID, state: AgentLane) -> None:
        epoch = state.epoch
        new = await self._records.new_inputs(agent, state.cursor)
        if state.epoch != epoch:
            # The session closed meanwhile: its record may have taken these inputs. Closing it
            # wakes the lane, which reads them again.
            return
        state.cursor = new.cursor
        for fact in new.open:
            handoff = (None, False)
            if fact.kind is InboxKind.HARNESS_HANDOFF and self._active_handoff is not None:
                handoff = self._active_handoff(agent)
            state.stage(fact, handoff)

    async def _batch(
        self, agent: UUID, state: AgentLane, facts: tuple[HostInboundFact, ...]
    ) -> HarnessTurn:
        previous = None
        handoff = state.pending_handoff() if state.session is None else None
        if handoff is not None and handoff not in facts:
            # Settle the note with the input that carries it, keeping that input first.
            facts = (*facts, handoff)
        if state.session is None and self._previous_turn is not None:
            previous = await self._previous_turn(agent)
        batch = HarnessTurn(
            combined_input_key(agent, tuple(fact.receipt.inbox_id for fact in facts)),
            facts,
            previous=previous,
            sender_lookup=None if self._sender_lookup is None else self._sender_lookup(agent),
            handoff=handoff,
            hosted_context=None if self._hosted_context is None else self._hosted_context(agent),
        )
        if state.session is None and self._opening_notes is not None:
            return replace(batch, opening_notes=self._opening_notes(batch))
        return batch

    async def _open(
        self, agent: UUID, state: AgentLane, batch: HarnessTurn | None
    ) -> HarnessSession:
        session = await self._driver.open_session(agent, batch)
        if isinstance(session, BaseHarnessSession):
            session.on_change = self._writes.changes.mark
        state.session = session
        state.last_used = self._clock.monotonic()
        state.reader = state.task_group.create_task(self._read(agent, state, session))
        # One more session of the harness is open, so an older one may have to close now.
        for expired in self._expired_sessions():
            self._agents[expired].wake.set()
        return session

    async def _send(
        self, agent: UUID, state: AgentLane, facts: tuple[HostInboundFact, ...]
    ) -> None:
        try:
            await self._send_facts(agent, state, facts)
        except Exception as error:
            if isinstance(error, HarnessConfigurationError) or state.count_unsent(facts):
                await self._note_refusal(agent, error)
            raise

    async def _send_facts(
        self, agent: UUID, state: AgentLane, facts: tuple[HostInboundFact, ...]
    ) -> None:
        target = state.active
        batch = await self._batch(agent, state, facts)
        session = state.session or await self._open(agent, state, batch)
        entry = await self._driver.prepare_input(agent, session, batch)
        taken = await self._hand_over(agent, state, session, target, batch, entry)
        if not taken and state.session is session:
            self._driver.withdraw_input(session, entry.key)

    async def _hand_over(
        self,
        agent: UUID,
        state: AgentLane,
        session: HarnessSession,
        target: LiveTurn | None,
        batch: HarnessTurn,
        entry: HarnessInput,
    ) -> bool:
        """Give a prepared input to the session; False when the session never took it."""

        # A change that was saved since the lane was admitted goes first: the turn is not claimed, and
        # the lane, which the change wakes, applies it before it offers these inputs again.
        def takes_input() -> bool:
            return (
                state.session is session
                and state.active is target
                and not (state.interrupt_target or state.close or state.exited)
                and not (target is None and self._holds_turn and self._holds_turn(agent))
            )

        if not takes_input() or self._blocked():
            return False
        state.offer(batch, opens=target is None)
        try:
            offered = await self._records.offer(agent, batch)
        except BaseException:
            state.release(batch.key)
            raise
        if not offered or not takes_input():
            state.release(batch.key)
            return False
        state.flush = False
        state.last_used = self._clock.monotonic()
        try:
            if target is None:
                await session.deliver((entry,))
            elif not await session.steer(
                SteerCommand(entry, target.turn.turn_id, target.turn.generation)
            ):
                state.release(batch.key)
                return False
        except InputsNotWrittenError as error:
            if batch.key in error.keys:
                state.release(batch.key)
            raise
        return True

    async def _compact(self, agent: UUID, state: AgentLane) -> None:
        state.compacting = True
        try:
            session = state.session or await self._open(agent, state, None)
            await session.compact()
        except (RuntimeError, ValueError, OSError) as error:
            message = f"Context compaction failed. {error}"
        else:
            message = "Context compaction completed."
        finally:
            state.compacting = False
            _ = state.controls.popleft()
            state.last_used = self._clock.monotonic()
            if self._on_turn_finished is not None:
                self._on_turn_finished()
        key = f"host-compact:{self._mint_selection()}"
        await self._records.publish_inline(agent, key, message)
        self.notify_timeline(agent)

    async def queue_compact(self, agent: UUID, operation_key: str) -> None:
        state = self._lane(agent)
        through = await self._records.newest_input(agent)
        if any(control.operation == operation_key for control in state.controls):
            return
        state.controls.append(Compact(operation_key, through))
        state.wake.set()

    def _begin_stop(
        self, agent: UUID, selection: str, saved: asyncio.Future[bool] | None = None
    ) -> asyncio.Future[bool] | None:
        """Stop this turn; None when it does not run. Asking again changes nothing.

        `saved` is the write that took the stop, when there is one already. A second write would
        add the inputs that the turn has read since. The result is done once a crash can no longer
        resume the turn, or fails with the write."""
        state = self._lane(agent)
        active, session = state.active, state.session
        turn = state.turn_to_stop(selection)
        if active is None or session is None or turn is None or turn.closing:
            return None
        if state.interrupt_target != selection:
            state.interrupt_target = selection
            if saved is None:
                saved = asyncio.ensure_future(self._records.cancel_turn(agent, turn))
            active.stop_saved = saved
            state.interrupt = state.task_group.create_task(
                self._stop_turn(agent, state, session, active, saved)
            )
        return active.stop_saved

    async def _stop_turn(
        self,
        agent: UUID,
        state: AgentLane,
        session: HarnessSession,
        active: LiveTurn,
        saved: asyncio.Future[bool],
    ) -> None:
        try:
            _ = await asyncio.shield(saved)
        except Exception:
            # Whoever asked hears of it too. The turn stops all the same.
            logger.opt(exception=True).warning("Could not record a stop for agent {}", agent)
        await self._interrupt(agent, state, session, active)

    async def _interrupt(
        self,
        agent: UUID,
        state: AgentLane,
        session: HarnessSession,
        active: LiveTurn,
        *,
        shutdown: bool = False,
    ) -> None:
        seconds = self._policy.interrupt_seconds
        if state.kill_at is not None:
            seconds = min(seconds, state.kill_at - asyncio.get_running_loop().time())
        try:
            if state.active is active:
                async with asyncio.timeout(seconds):
                    turn_id = active.turn.turn_id
                    if shutdown:
                        wait_for_turn = await self._driver.shutdown_session(
                            session, turn_id=turn_id
                        )
                    else:
                        _ = await session.interrupt(turn_id=turn_id)
                        wait_for_turn = True
                    if wait_for_turn:
                        _ = await active.finished.wait()
        except (TimeoutError, RuntimeError, OSError):
            if state.session is session and state.active is active:
                await self._close_or_leave(agent, state, reason="interrupt drain timed out")
        finally:
            if state.interrupt_target == active.selection:
                state.interrupt_target = None
            state.wake.set()

    async def request_cancel(self, agent: UUID, *, turn_id: str) -> bool:
        await self._records.check_host_runner(agent)
        turn = self._lane(agent).turn_to_stop(turn_id)
        if turn is not None and turn.closing:
            stopped = await self._records.cancel_turn(agent, turn)
        elif (saved := self._begin_stop(agent, turn_id)) is not None:
            stopped = True
            _ = await asyncio.shield(saved)
        else:
            return False
        self.notify_timeline(agent)
        return stopped

    async def interrupt_with_reason(
        self, request: InboundRequest, *, selected: str | None
    ) -> tuple[bool, int | None]:
        agent = request.agent
        state = self._lane(agent)

        async def accept() -> tuple[str | None, int | None]:
            stopped, member = await self._records.accept_interrupt(
                request, lambda: state.turn_to_stop(selected)
            )
            if stopped is not None:
                saved: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
                saved.set_result(True)
                _ = self._begin_stop(agent, stopped, saved)
            self.notify_timeline(agent)
            return stopped, member

        # Not left to the lane: it may be waiting for the very session that has to stop.
        stopped, member = await to_its_end(accept())
        return stopped is not None or member is not None, member

    def schedule_work(self, agent: UUID) -> tuple[BackgroundItem, ...]:
        state = self._agents.get(agent)
        if state is None or state.session is None:
            return ()
        return state.session.background_work().pending_at(self.now().timestamp()).items

    def schedule_work_batch(
        self, agents: Sequence[UUID], *, now: float | None = None
    ) -> dict[UUID, tuple[BackgroundItem, ...]]:
        """Non-empty pending background work for those of `agents` with a resident session."""
        if not agents or not self._agents:
            return {}
        timestamp = self.now().timestamp() if now is None else now
        found: dict[UUID, tuple[BackgroundItem, ...]] = {}
        for agent in agents:
            state = self._agents.get(agent)
            if state is None or state.session is None:
                continue
            items = state.session.background_work().pending_at(timestamp).items
            if items:
                found[agent] = items
        return found

    async def _close(
        self,
        agent: UUID,
        state: AgentLane,
        *,
        reason: str,
        cause: StopCause = StopCause.SESSION,
        failed: bool = False,
    ) -> None:
        async with state.close_lock:
            session = state.session
            if session is None:
                return
            close = state.close
            if close is None:
                close = state.close = SessionClose(reason, failed)
            try:
                await self._carry_out(agent, state, session, close, cause)
                # While the session is still there: a turn left active without one is never ended.
                await self._finished(agent, state)
            except Exception as error:
                await self._count_failed_close(agent, state, close, error)
                raise
            state.session_closed()
            logger.info(
                "Closed the harness session of agent {}: {}",
                agent,
                close.reason,
                event="harness_session_closed",
                agent_id=str(agent),
            )
            state.unshown = True
            try:
                await self.close_left_open(agent)
            finally:
                state.wake.set()

    async def _carry_out(
        self,
        agent: UUID,
        state: AgentLane,
        session: HarnessSession,
        close: SessionClose,
        cause: StopCause,
    ) -> None:
        """The steps of a close that can fail. Each is done once, however often this is called."""
        ended = await self._mark_stopped(agent, state, cause)
        if not close.recorded:
            await self._end_session(agent, state, session, close)
        await self._records.settle_stop(
            agent,
            ended.stop,
            uncertain=close.uncertain | ended.uncertain,
            undecided=close.undecided | ended.undecided,
            held=ended.held,
            lost=close.lost or (),
        )
        state.undecided |= close.undecided
        # Told once, also when the next step fails.
        close.lost, ended.held = (), frozenset()
        await self._driver.record_unread(agent, session, close.unread)

    async def _count_failed_close(
        self, agent: UUID, state: AgentLane, close: SessionClose, error: Exception
    ) -> None:
        """Say once on the timeline that the session does not close. The lane goes on trying."""
        close.failures += 1
        if state.stop is None or close.told or close.failures <= MAX_STOP_NOTES_IN_A_ROW:
            return
        try:
            close.told = await self._records.note_unfinished_close(agent, error, state.stop.stop.at)
        except Exception:
            # The next try that fails says it.
            logger.opt(exception=True).warning("Could not report the open session of {}", agent)
            return
        self.notify_timeline(agent)

    async def _end_session(
        self, agent: UUID, state: AgentLane, session: HarnessSession, close: SessionClose
    ) -> None:
        """End the harness and read its record for the last time."""
        if close.lost is None:
            # The agent is told of what it started itself, not of what its sub-agents did.
            close.lost = tuple(
                item.description for item in self.schedule_work(agent) if item.parent_id is None
            )
        if state.projection is not None:
            # It could read the error of a turn that the close cuts off, before `state.reader` knows
            # of the turn. The Host would take that for a failure of the turn's own.
            await state.projection
        await self._driver.close_session(agent, session, reason=close.reason)
        if state.reader is not None:
            await state.reader
        if state.active is not None and state.active.view is not None:
            await self._timeline.finish(agent, state.active.view)
        if state.projection is not None:
            await state.projection
        record = await self._driver.project(
            agent,
            session,
            writer_alive=False,
            terminal=None,
            submitted=tuple(state.offered.values()),
        )
        close.recorded = True
        close.uncertain, close.undecided = record.uncertain, record.undecided
        state.drop_settled(record.consumed)
        if close.failed:
            close.unread = state.count_unread(close.uncertain | close.undecided)

    async def _close_or_leave(
        self,
        agent: UUID,
        state: AgentLane,
        *,
        reason: str,
        cause: StopCause = StopCause.SESSION,
        failed: bool = False,
    ) -> None:
        """Close the session for a caller that cannot try again: the lane does, or the next Host."""
        try:
            await self._close(agent, state, reason=reason, cause=cause, failed=failed)
        except Exception:
            logger.opt(exception=True).warning("Could not close the session of agent {}", agent)

    async def _mark_stopped(self, agent: UUID, state: AgentLane, cause: StopCause) -> SessionStop:
        """The Host ends what the session does. The first turn and the first cause stand."""
        ended = state.begin_stop(TurnStop(cause, self.now().astimezone(UTC).isoformat()))
        if state.active is not None:
            state.ending = state.ending or state.active
            await self._records.mark_stopped(agent, ended.stop)
        return ended

    async def quiesce(self, agent: UUID) -> None:
        state = self._lane(agent)
        # A switch reads the records of the harness it leaves for the last time here.
        await self._settle_previous_host(agent, state)
        try:
            await self._close(agent, state, reason="host quiesce")
        except Exception:
            # The caller may be outside the lane, which then has to finish the close.
            state.wake.set()
            raise
        # A queued handoff may already be behind the cursor when the new pin activates it.
        state.handoff, state.handoff_wake = None, False
        state.reread_inbox()

    def wake_all(self) -> None:
        for state in self._agents.values():
            state.wake.set()

    async def _ready(self, agent: UUID, state: AgentLane) -> bool:
        if state.close_lock.locked():
            # Whoever closes the session wakes the lane at the end.
            return False
        if state.exited or state.close is not None:
            async with state.uncut:
                await self._close(agent, state, reason="harness exited", failed=True)
            return False
        if self._blocked():
            if state.session is not None and not state.busy:
                async with state.uncut:
                    await self.quiesce(agent)
            return False
        return True

    def _expired_sessions(self) -> tuple[UUID, ...]:
        """The Agents whose sessions the idle limit closes now, judged over all lanes together."""
        timestamp = self.now().timestamp()
        residents = [
            ResidentState(
                agent,
                Harness(state.session.harness),
                state.last_used,
                # A lane with something to do does not retire its session, so it must not take the
                # place of one that can be.
                in_turn=state.busy
                or bool(state.controls or state.waking())
                or self._change_waits(agent),
                holds_work=bool(state.session.background_work().pending_at(timestamp)),
            )
            for agent, state in self._agents.items()
            # A session that is closing already makes room.
            if state.session is not None and state.close is None and not state.exited
        ]
        return evictions(residents, self._policy, now=self._clock.monotonic())

    async def _retire_expired_session(self, agent: UUID, state: AgentLane) -> None:
        if state.session is not None and agent in self._expired_sessions():
            async with state.uncut:
                await self._close(agent, state, reason="idle session")

    async def _admitted(self, agent: UUID, state: AgentLane, *, change: bool) -> bool:
        async with state.uncut if change else nullcontext():
            if self._admit is not None and not await self._admit(agent):
                return False
        session = state.session
        if session is not None and await self._driver.broken_by_update(session) and not state.busy:
            async with state.uncut:
                await self._close(agent, state, reason="harness CLI replaced")
        # Admission may switch the runtime and stage its handoff before the next offer.
        await self._drain(agent, state)
        # A Host stop may have begun meanwhile; no session opens after that.
        return not (state.exited or state.close or self._blocked())

    async def _advance_idle(self, agent: UUID, state: AgentLane, *, change: bool) -> bool:
        if change and state.projection is not None and not state.projection.done():
            return False
        if not change and not state.waking() and not state.controls:
            await self._retire_expired_session(agent, state)
            return False
        if not await self._admitted(agent, state, change=change):
            return False
        facts = state.waking()
        if facts and state.active is None and not state.held:
            await self._send_turn(agent, state)
        elif not facts and state.can_compact:
            await self._compact(agent, state)
            return True
        return False

    # meiva:note
    # Offer the lane its turn when some input opens one. The inheritance service is told of the
    # turn start before the turn goes out; what it asks for in the background arrives later as an
    # inbox notice, so a Host that does not answer never holds up this turn.
    async def _send_turn(self, agent: UUID, state: AgentLane) -> None:
        facts = state.waking()
        if not facts:
            return
        if self._turn_start is not None:
            self._turn_start(agent)
        await self._send(agent, state, facts)

    async def _decide(self, agent: UUID, state: AgentLane) -> None:
        """Read the record again for the inputs it could not decide about. Whatever goes wrong
        delays only these inputs."""
        if not state.begin_to_decide():
            return
        try:
            record = await self._driver.decide(agent, frozenset(state.undecided))
        except Exception:
            logger.opt(exception=True).warning("Could not read the record of agent {}", agent)
            return
        state.undecided &= record.undecided
        state.drop_settled(record.consumed)
        state.unshown = True
        self.notify_timeline(agent)

    async def _advance(self, agent: UUID, state: AgentLane) -> bool:
        if not await self._ready(agent, state):
            return False
        await self._drain(agent, state)
        if state.exited or state.close is not None:
            return False
        if state.interrupt_target is not None or state.opening is not None:
            return False
        await self._decide(agent, state)
        facts = state.eligible()
        if state.active is None:
            change = self._change_waits(agent)
            return await self._advance_idle(agent, state, change=change)
        if facts and state.flush and not (self._hands_over and self._hands_over(agent)):
            await self._send(agent, state, facts)
        return False

    async def _advance_locked(self, agent: UUID, state: AgentLane) -> bool:
        async with nullcontext() if self._agent_lock is None else self._agent_lock(agent):
            await self._settle_previous_host(agent, state)
            more = await self._advance(agent, state)
        if not more:
            self._start_catch_up(agent, state)
        return more

    # meiva:note
    # The timeline catches up beside the lane, in the time between two turns: no settlement, turn,
    # switch or close waits for it. A turn that begins meanwhile ends it, and the projection of that
    # turn asks for it again.
    def _start_catch_up(self, agent: UUID, state: AgentLane) -> None:
        running = state.catch_up is not None and not state.catch_up.done()
        idle = not state.busy and not state.publishing
        if state.unshown and not running and idle and not self._blocked():
            state.unshown = False
            state.catch_up = state.task_group.create_task(self._catch_up(agent, state))

    async def _catch_up(self, agent: UUID, state: AgentLane) -> None:
        lacked = False
        try:
            lacked = await self._driver.catch_up(agent, lambda: state.publishing)
        except Exception:
            logger.opt(exception=True).error("The timeline of agent {} did not catch up", agent)
        if lacked:
            self.notify_timeline(agent)
        if lacked or state.unshown:
            # It may have staged an input, or not have seen what was settled since it began.
            state.wake.set()

    async def run_inbox(self, agent: UUID, wake: asyncio.Event, stop: asyncio.Event) -> None:
        state = self._lane(agent)
        state.wake = wake
        wake.set()
        live = self._live(agent, state)
        await run_until_stopped(
            agent, live, stop, self._kill_after_s, end=state.end_by, kill=self._kill
        )

    async def _live(self, agent: UUID, state: AgentLane) -> None:
        """The lane until it is told to leave, and its end."""
        async with asyncio.TaskGroup() as tasks:
            state.tasks = tasks
            work = tasks.create_task(self._run_lane(agent, state))
            try:
                _ = await state.leaving.wait()
            finally:
                # The end of a lane does not wait for a harness that is slow to answer. An input cut
                # off on its way is settled like any other that the session holds: by its record.
                async with state.uncut:
                    _ = work.cancel()
                if state.catch_up is not None:
                    _ = state.catch_up.cancel()
                await self._stop_lane(agent, state)
                state.tasks = None

    async def _kill(self, agent: UUID) -> None:
        try:
            await self._driver.kill_harness(agent)
        except Exception:
            logger.opt(exception=True).warning("Could not kill the harness of agent {}", agent)

    def leave(self, agent: UUID) -> None:
        """End this Agent's lane as a Host stop would; its `run_inbox` then returns."""
        self._lane(agent).leaving.set()

    def forget(self, agent: UUID) -> bool:
        """Drop an ended lane; False if the session of its CLI could not be closed."""
        state = self._agents.pop(agent, None)
        return state is None or state.session is None

    def _change_waits(self, agent: UUID) -> bool:
        return self._pending_change is not None and self._pending_change(agent)

    def _recheck_after(self, agent: UUID, state: AgentLane) -> float | None:
        change = self._change_waits(agent)
        idle_until = state.last_used + self._policy.idle_ttl_seconds
        return state.recheck_after(
            blocked=self._blocked(), change=change, idle_left=idle_until - self._clock.monotonic()
        )

    async def _run_lane(self, agent: UUID, state: AgentLane) -> None:
        wake = state.wake
        recheck: float | None = None
        while True:
            with suppress(TimeoutError):
                async with asyncio.timeout(recheck):
                    _ = await wake.wait()
            wake.clear()
            try:
                while await self._advance_locked(agent, state):
                    pass
                recheck = self._recheck_after(agent, state)
            except Exception:
                recheck = state.next_retry()
                logger.opt(exception=True).warning("Harness command failed for agent {}", agent)
                if state.session is not None and state.close is None:
                    async with state.uncut:
                        await self._close_or_leave(
                            agent, state, reason="harness command failed", failed=True
                        )

    async def _stop_lane(self, agent: UUID, state: AgentLane) -> None:
        deploying = self._deploying is not None and self._deploying()
        cause = StopCause.DEPLOY if deploying else StopCause.RESTART
        if state.close is None:
            await self._end_turn_first(agent, state, cause)
        await self._close_or_leave(agent, state, reason="host shutdown", cause=cause)
        if state.session is not None:
            # The next Host settles this session as one whose Host was killed. Raising here would
            # cut off the other lanes, which are still closing theirs.
            await self._kill(agent)
            for task in (state.reader, state.projection):
                if task is not None:
                    _ = task.cancel()

    async def _end_turn_first(self, agent: UUID, state: AgentLane, cause: StopCause) -> None:
        # Before the interrupt: the turn reports its end while the session still closes.
        try:
            _ = await self._mark_stopped(agent, state, cause)
        except Exception:
            logger.opt(exception=True).warning("Could not record a stop for agent {}", agent)
            return
        interrupt = state.interrupt
        if interrupt is not None and not interrupt.done():
            _ = await asyncio.wait({interrupt})
        elif state.session is not None and state.active is not None:
            await self._interrupt(agent, state, state.session, state.active, shutdown=True)
