"""Host-owned input ordering and one event consumer per resident harness session."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import DELIVERABLE_INBOX_KINDS, InboxKind
from base.api_contracts.conversation.timeline_v4 import (
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
    TimelineItemV4,
)
from base.api_contracts.harness.arp.commands import SteerCommand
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
from base.host.boundary.untyped import object_of
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session import BackgroundItem, InputsNotWrittenError
from base.lm.harness.session.failure import HarnessConfigurationError
from base.log import logger
from meiva_meta_harness.agent_host.invocation.external.resident_policy import ResidentPolicy
from meiva_meta_harness.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalWrites,
    HostScopeCheck,
    PreviousTurn,
    SenderLookup,
    client_owned_home,
    require_managed,
)
from meiva_meta_harness.agent_host.invocation.hosted_memory import HostedMemory
from meiva_meta_harness.agent_host.invocation.provider.reply_stream import ProviderReplyDrafts
from meiva_meta_harness.agent_host.invocation.provider.work_steps import ProviderWorkSteps
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    read_delivery_interrupt,
    record_delivery_batch,
    record_delivery_interrupt,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    StopCause,
    TurnStop,
    clear_open_turn,
    record_open_turn,
    stop_open_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    has_final_row,
    read_projected_turn_for_inbox,
)
from meiva_meta_harness.agent_host.invocation.settlement.refusal_note import (
    record_session_refusal,
)
from meiva_meta_harness.agent_host.invocation.settlement.stop_note import (
    is_stop_note,
    settle_stop,
)
from meiva_meta_harness.domain.inbox.host_write import InboundRequest
from meiva_meta_harness.domain.inbox.sqlite_store import HostInboundFact, read_inbound_facts
from meiva_meta_harness.domain.timeline.mapping import (
    normalize_utc_iso,
    timeline_item_write_from_item,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import append_inline_publication

from .delivery_session import AgentLane, Compact, LiveTurn, SessionDriver

_PAGE = 128
_DEFAULT_POLICY = ResidentPolicy()


def _appended_text(previous: TimelineItem | None, item: TimelineItem) -> str | None:
    """The text `item` adds to a row that is still open, or None when the row must be saved."""
    if (
        previous is None
        or not item.activity_pending
        or not item.payload.startswith(previous.payload)
        or item.model_copy(update={"payload": previous.payload}) != previous
    ):
        return None
    return item.payload[len(previous.payload) :]


class DeliveryService:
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
        previous_turn: Callable[[UUID], Awaitable[PreviousTurn | None]] | None = None,
        publish_item: Callable[[UUID, TimelineItemV4], None] | None = None,
        publish_delta: Callable[[UUID, str, str, str], None] | None = None,
        timeline_changed: Callable[[UUID], None] | None = None,
        admit: Callable[[UUID], Awaitable[bool]] | None = None,
        pending_restart: Callable[[UUID], bool] | None = None,
        frozen: Callable[[UUID], bool] | None = None,
        block_new_claims: Callable[[], bool] | None = None,
        on_turn_finished: Callable[[], None] | None = None,
        deploying: Callable[[], bool] | None = None,
        agent_lock: Callable[[UUID], asyncio.Lock] | None = None,
        policy: ResidentPolicy = _DEFAULT_POLICY,
    ) -> None:
        self._writes, self._clock, self._driver = writes, clock, driver
        self._mint_selection = mint_selection
        self._sender_lookup, self._hosted_context = sender_lookup, hosted_context
        self._active_handoff, self._opening_notes = active_handoff, opening_notes
        self._previous_turn = previous_turn
        self._publish_item, self._publish_delta = publish_item, publish_delta
        self._timeline_changed = timeline_changed
        self._admit, self._pending_restart, self._frozen = admit, pending_restart, frozen
        self._block_new_claims, self._on_turn_finished = block_new_claims, on_turn_finished
        self._agent_lock, self._policy = agent_lock, policy
        self._deploying = deploying
        self._agents: dict[UUID, AgentLane] = {}

    @property
    def writes(self) -> HostLocalWrites:
        return self._writes

    def now(self) -> datetime:
        return self._clock.now()

    def _lane(self, agent: UUID) -> AgentLane:
        state = self._agents.get(agent)
        if state is None:
            state = self._agents[agent] = AgentLane()
        return state

    @property
    def running_count(self) -> int:
        return sum(state.busy for state in self._agents.values())

    def busy(self, agent: UUID) -> bool:
        return self._lane(agent).busy

    def _active(self, agent: UUID) -> LiveTurn | None:
        state = self._agents.get(agent)
        return None if state is None else state.active

    def running_turn_id(self, agent: UUID) -> str | None:
        active = self._active(agent)
        return None if active is None else active.selection

    def running_inbox(self, agent: UUID) -> int | None:
        active = self._active(agent)
        return None if active is None else min(active.members, default=None)

    def running_inputs(self, agent: UUID) -> tuple[int, ...]:
        active = self._active(agent)
        return () if active is None else tuple(active.members)

    def running_work(self, agent: UUID) -> dict[int, tuple[TimelineItem, ...]]:
        active = self._active(agent)
        if active is None or not active.work:
            return {}
        return dict.fromkeys(active.members, tuple(active.work.values()))

    def running_timing(self, agent: UUID) -> dict[int, tuple[str, str | None]]:
        active = self._active(agent)
        if active is None:
            return {}
        return dict.fromkeys(active.members, (active.started.astimezone(UTC).isoformat(), None))

    def notify_timeline(self, agent: UUID) -> None:
        if self._timeline_changed is not None:
            self._timeline_changed(agent)

    def park(self, agent: UUID, inbox_ids: Sequence[int]) -> None:
        self._lane(agent).parked.update(inbox_ids)

    def close_left_open(self, agent: UUID) -> None:
        """Close the steps of a turn that ended, or was killed, before they did.

        Only the running turn has open steps. A record read later can still complete them."""
        active = self._active(agent)
        with self._writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if not authority.writable or client_owned_home(conn):
                return
            closed = TimelineStoreV4().interrupt_streaming(
                conn, running_turn=None if active is None else active.selection
            )
        if self._publish_item is not None:
            for item in closed:
                self._publish_item(agent, item)

    def _blocked(self, agent: UUID) -> bool:
        return bool(
            (self._block_new_claims is not None and self._block_new_claims())
            or self._is_frozen(agent)
        )

    def _is_frozen(self, agent: UUID) -> bool:
        return self._frozen is not None and self._frozen(agent)

    def _drain(self, agent: UUID, state: AgentLane) -> None:
        with self._writes.local_turn_transaction(agent, write=False) as (conn, authority):
            if not authority.writable or client_owned_home(conn):
                return
            while rows := read_inbound_facts(conn, agent, after_id=state.cursor, limit=_PAGE):
                state.cursor = rows[-1].receipt.inbox_id
                for fact in rows:
                    self._stage_row(agent, state, conn, fact)

    def _stage_row(
        self, agent: UUID, state: AgentLane, conn: Connection, fact: HostInboundFact
    ) -> None:
        inbox_id = fact.receipt.inbox_id
        if inbox_id in state.parked or read_projected_turn_for_inbox(conn, inbox_id) is not None:
            return
        if fact.kind is InboxKind.HARNESS_HANDOFF:
            handoff = (None, False) if self._active_handoff is None else self._active_handoff(agent)
            if handoff[0] == inbox_id:
                state.handoff, state.handoff_wake = fact, handoff[1]
        elif fact.kind in DELIVERABLE_INBOX_KINDS:
            state.pending[inbox_id] = fact
            if fact.delivery is InboxDelivery.STEER:
                state.flush = True

    def _eligible(self, state: AgentLane) -> tuple[HostInboundFact, ...]:
        through = state.controls[0].through if state.controls else None
        if (
            state.active is None
            and state.handoff_wake
            and state.handoff is not None
            and (through is None or state.handoff.receipt.inbox_id <= through)
        ):
            return (state.handoff,)
        facts = (
            state.pending[inbox_id]
            for inbox_id in sorted(state.pending)
            if inbox_id not in state.parked and (through is None or inbox_id <= through)
        )
        # What a stop interrupted comes before the messages that arrived during it.
        return tuple(sorted(facts, key=lambda fact: not is_stop_note(fact)))

    async def _batch(
        self, agent: UUID, state: AgentLane, facts: tuple[HostInboundFact, ...]
    ) -> HarnessTurn:
        previous = None
        if state.session is None and self._previous_turn is not None:
            previous = await self._previous_turn(agent)
        batch = HarnessTurn(
            combined_input_key(agent, tuple(fact.receipt.inbox_id for fact in facts)),
            facts,
            previous=previous,
            sender_lookup=None if self._sender_lookup is None else self._sender_lookup(agent),
            handoff=state.handoff if state.session is None else None,
            hosted_context=None if self._hosted_context is None else self._hosted_context(agent),
        )
        if state.session is None and self._opening_notes is not None:
            return replace(batch, opening_notes=self._opening_notes(batch))
        return batch

    def _offer(self, agent: UUID, state: AgentLane, batch: HarnessTurn) -> bool:
        ids = tuple(fact.receipt.inbox_id for fact in batch.members)
        with self._writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if not authority.writable or client_owned_home(conn):
                return False
            record_delivery_batch(
                conn, batch.key, ids, agent=agent, created_at=self.now().isoformat()
            )
        for inbox_id in ids:
            _ = state.pending.pop(inbox_id, None)
        if state.handoff is not None and state.handoff.receipt.inbox_id in ids:
            state.handoff_wake = False
        state.offered[batch.key] = batch
        return True

    def _mark_inboxes_delivered(self, agent: UUID, inbox_ids: Sequence[int]) -> None:
        unique_ids = tuple(dict.fromkeys(inbox_ids))
        if not unique_ids:
            return
        store = TimelineStoreV4()
        ended_at = normalize_utc_iso(self.now().isoformat())
        updated: list[TimelineItemV4] = []
        with self._writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if not authority.writable or client_owned_home(conn):
                return
            for inbox_id in unique_ids:
                item = store.mark_inbox_completed(
                    conn, inbox_id, ended_at=ended_at, promote_to_tail=True
                )
                if item is not None:
                    updated.append(item)
        if not updated:
            return
        if self._publish_item is None:
            self.notify_timeline(agent)
            return
        for item in updated:
            self._publish_item(agent, item)

    async def _open(
        self, agent: UUID, state: AgentLane, batch: HarnessTurn | None
    ) -> HarnessSession:
        session = await self._driver.open_session(agent, batch)
        state.session = session
        state.last_used = self._clock.monotonic()
        state.reader = state.task_group.create_task(self._read(agent, state, session))
        return session

    async def _send(
        self, agent: UUID, state: AgentLane, facts: tuple[HostInboundFact, ...]
    ) -> None:
        try:
            await self._send_facts(agent, state, facts)
        except Exception as error:
            if isinstance(error, HarnessConfigurationError) or state.count_unsent(facts):
                self._note_refusal(agent, error)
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
        if state.session is not session or state.active is not target or state.interrupt_target:
            return False
        if self._blocked(agent) or state.closing or state.exited:
            return False
        if not self._offer(agent, state, batch):
            return False
        state.flush = False
        state.last_used = self._clock.monotonic()
        try:
            if target is None:
                state.opening = batch.key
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

    def _write_open_turn(self, conn: Connection, state: AgentLane, active: LiveTurn) -> None:
        at = self.now().astimezone(UTC).isoformat()
        record_open_turn(conn, active.open_turn(state.session, at))

    def _record_open_turn(self, agent: UUID, state: AgentLane, active: LiveTurn) -> None:
        with self._writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if authority.writable:
                self._write_open_turn(conn, state, active)

    def _started(self, agent: UUID, state: AgentLane, event: TurnStarted) -> None:
        active = LiveTurn(event, self._mint_selection(), self.now())
        state.active = active
        state.opening = None
        for key in event.keys:
            state.attribute(key, active)

        session = state.session
        harness_enum = Harness(session.harness) if session is not None else None

        self._record_open_turn(agent, state, active)

        def persist(item: TimelineItem) -> TimelineItemV4 | None:
            status = (
                TimelineItemStatus.STREAMING
                if item.activity_pending
                else TimelineItemStatus.COMPLETED
            )
            store = TimelineStoreV4()
            with self._writes.local_turn_transaction(agent, write=True) as (conn, authority):
                if not authority.writable:
                    return None
                if state.active is active:
                    self._write_open_turn(conn, state, active)
                if has_final_row(conn, item.item_id):
                    return None
                return store.upsert_item(
                    conn,
                    timeline_item_write_from_item(
                        item,
                        item_id=item.item_id,
                        turn_id=active.selection,
                        parent_item_id=None,
                        status=status,
                        harness=harness_enum,
                    ),
                )

        async def publish(item: TimelineItem) -> None:
            await self._publish_step(agent, active, item, persist)

        active.steps = ProviderWorkSteps(publish, clock=self.now)
        if session is not None:

            def draft(block: str, text: str) -> None:
                if not text or self._publish_delta is None or state.active is not active:
                    return
                item_id = work_item_id("assistant_message", block)
                rev = active.stream_revs.get(item_id)
                if rev is None and self._publish_item is not None:
                    store = TimelineStoreV4()
                    meta = (
                        TimelineItemMeta(harness=harness_enum, reply_mode="naive")
                        if harness_enum is not None
                        else TimelineItemMeta(reply_mode="naive")
                    )
                    with self._writes.local_turn_transaction(agent, write=True) as (
                        conn,
                        authority,
                    ):
                        if not authority.writable or has_final_row(conn, item_id):
                            return
                        stored = store.upsert_item(
                            conn,
                            TimelineItemWrite(
                                item_id=item_id,
                                turn_id=active.selection,
                                kind=TimelineItemKind.ASSISTANT_MESSAGE,
                                status=TimelineItemStatus.STREAMING,
                                show_timestamp=True,
                                payload="",
                                created_at=self.now().astimezone(UTC).isoformat(),
                                meta=meta,
                            ),
                        )
                    rev = stored.rev
                    active.stream_revs[item_id] = rev
                    self._publish_item(agent, stored)
                if rev is not None:
                    self._publish_delta(agent, item_id, rev, text)

            active.drafts = ProviderReplyDrafts(Harness(session.harness), draft)
        self.notify_timeline(agent)

    async def _publish_step(
        self,
        agent: UUID,
        active: LiveTurn,
        item: TimelineItem,
        persist: Callable[[TimelineItem], TimelineItemV4 | None],
    ) -> None:
        previous, active.work[item.item_id] = active.work.get(item.item_id), item
        if self._publish_item is None:
            self.notify_timeline(agent)
            return
        appended = _appended_text(previous, item)
        rev = active.stream_revs.get(item.item_id)
        if appended is not None and rev is not None:
            if self._publish_delta is not None:
                self._publish_delta(agent, item.item_id, rev, appended)
            return
        stored = await asyncio.to_thread(persist, item)
        if stored is None:
            return
        if stored.status is TimelineItemStatus.STREAMING:
            active.stream_revs[stored.item_id] = stored.rev
        else:
            _ = active.stream_revs.pop(stored.item_id, None)
        self._publish_item(agent, stored)

    def _finished(self, agent: UUID, state: AgentLane) -> None:
        active, state.active = state.active, None
        state.last_used = self._clock.monotonic()
        state.flush = False
        if active is not None:
            active.finished.set()
            turn_id = active.turn.provider_turn_id or active.turn.turn_id
            with self._writes.local_turn_transaction(agent, write=True) as (conn, authority):
                if authority.writable:
                    clear_open_turn(conn, turn_id)
        if self._on_turn_finished is not None:
            self._on_turn_finished()
        self.notify_timeline(agent)

    def _observe_identity(self, agent: UUID, state: AgentLane, event: ArpEvent) -> LiveTurn | None:
        if isinstance(event, TurnStarted):
            if state.active is not None:
                self._finished(agent, state)
            self._started(agent, state, event)
        active = state.active
        if active is None or getattr(event, "turn_id", None) != active.turn.turn_id:
            return None
        if isinstance(event, InputInContext):
            state.attribute(event.key, active)
            self._record_open_turn(agent, state, active)
            if (offered := state.offered.get(event.key)) is not None:
                self._mark_inboxes_delivered(
                    agent, tuple(fact.receipt.inbox_id for fact in offered.members)
                )
            self.notify_timeline(agent)
        return active

    def _observe_turn_end(
        self,
        agent: UUID,
        state: AgentLane,
        event: TurnCompleted | TurnFaulted,
        active: LiveTurn | None,
    ) -> None:
        if isinstance(event, TurnFaulted):
            if state.exited or state.closing:
                # The session ended under the turn. Closing it settles the turn as a stop.
                return
            state.exited = state.opening is not None
        state.keep_terminal(event, active)
        if active is not None:
            self._finished(agent, state)

    def _observe_boundary(
        self, agent: UUID, state: AgentLane, event: ArpEvent, active: LiveTurn | None
    ) -> None:
        match event:
            case InputRejected(key=key):
                state.release(key)
            case InputLost(key=key):
                state.lost.add(key)
                state.tail_dirty = True
            case TurnCompleted() | TurnFaulted():
                self._observe_turn_end(agent, state, event, active)
            case ContextCompacted() | SessionStarted():
                state.tail_dirty = True
            case SessionFailed(error=error, stream_end=end):
                logger.warning("Harness session failed for agent {}: {}", agent, error)
                if end is not None and end.reason is StreamEndReason.CONFIGURATION_ERROR:
                    self._note_refusal(agent, HarnessConfigurationError(error))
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
        active = self._observe_identity(agent, state, event)
        if await self._driver.observe_event(agent, session, event):
            state.exited = True
        self._observe_boundary(agent, state, event, active)
        if state.terminals or state.tail_dirty:
            self._schedule_projection(agent, state, session)
        if active is not None and active.steps is not None:
            drafts = active.drafts
            if drafts is not None:
                drafts.observe(event, active.turn.turn_id, admitted=True)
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
                state.apply_record(record)
                if terminal is not None:
                    self.close_left_open(agent)
                if record.ambiguous:
                    affected = set(lost)
                    if terminal is not None:
                        affected.update(terminal.keys)
                    for key in affected:
                        if (batch := state.offered.get(key)) is not None:
                            state.parked.update(fact.receipt.inbox_id for fact in batch.members)
                else:
                    for key in lost:
                        state.release(key)
                    # A failed turn owns its lost inputs; they are not offered again.
                    state.apply_record(record)
                state.wake.set()
                self.notify_timeline(agent)
        except Exception:
            logger.opt(exception=True).warning(
                "Harness record projection failed for agent {}", agent
            )
            state.exited = True
            state.wake.set()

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
        with self._writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if authority.writable and not client_owned_home(conn):
                _ = append_inline_publication(
                    conn, f"host-compact:{self._mint_selection()}", message, created_at=self.now()
                )
        self.notify_timeline(agent)

    def queue_compact(self, agent: UUID, operation_key: str) -> None:
        state = self._lane(agent)
        if any(control.operation == operation_key for control in state.controls):
            return
        with self._writes.local_turn_transaction(agent, write=False) as (conn, _):
            require_managed(conn)
            row = object_of(conn.execute("SELECT COALESCE(MAX(id), 0) FROM host_inbox").fetchone)
            match row:
                case (int() as through,):
                    state.controls.append(Compact(operation_key, through))
                case _:
                    raise ValueError("Invalid inbox high-water mark")
        state.wake.set()

    def _queue_interrupt(self, agent: UUID, selection: str) -> bool:
        state = self._lane(agent)
        active = state.active
        session = state.session
        if active is None or session is None or active.selection != selection or state.closing:
            return False
        if state.interrupt_target == selection:
            return True
        state.interrupt_target = selection
        active.cancelled = True
        self._record_open_turn(agent, state, active)
        state.interrupt = state.task_group.create_task(
            self._interrupt(agent, state, session, active)
        )
        return True

    async def _interrupt(
        self, agent: UUID, state: AgentLane, session: HarnessSession, active: LiveTurn
    ) -> None:
        try:
            if state.active is active:
                async with asyncio.timeout(self._policy.interrupt_seconds):
                    _ = await session.interrupt(turn_id=active.turn.turn_id)
                    _ = await active.finished.wait()
        except (TimeoutError, RuntimeError, OSError):
            if state.session is session and state.active is active:
                await self._close(agent, state, reason="interrupt drain timed out")
        finally:
            if state.interrupt_target == active.selection:
                state.interrupt_target = None
            state.wake.set()

    def request_cancel(
        self, agent: UUID, *, turn_id: str, authorize: HostScopeCheck | None = None
    ) -> bool:
        with self._writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            require_managed(conn)
        return self._queue_interrupt(agent, turn_id)

    def interrupt_with_reason(
        self, request: InboundRequest, *, selected: str | None, authorize: HostScopeCheck
    ) -> tuple[bool, int | None]:
        agent = request.agent
        with self._writes.local_turn_transaction(agent, write=True, authorize=authorize) as (
            conn,
            _,
        ):
            require_managed(conn)
            accepted = self._writes.stage_inbound(conn, request, target=agent)
            inbox_id = accepted.receipt.inbox_id
            if not accepted.inserted:
                _, stopped, member = read_delivery_interrupt(conn, inbox_id)
                return stopped is not None or member is not None, member
            stopped = selected if selected == self.running_turn_id(agent) else None
            member = self.running_inbox(agent) if stopped is not None else None
            record_delivery_interrupt(conn, inbox_id, stopped, member)
        if stopped is not None:
            _ = self._queue_interrupt(agent, stopped)
        self.notify_timeline(agent)
        self._writes.waker.wake(agent)
        return stopped is not None, member

    def schedule_work(self, agent: UUID) -> tuple[BackgroundItem, ...]:
        state = self._agents.get(agent)
        if state is None or state.session is None:
            return ()
        return state.session.background_work().pending_at(self.now().timestamp()).items

    def _stop(self, cause: StopCause) -> TurnStop:
        return TurnStop(cause, self.now().astimezone(UTC).isoformat())

    def _mark_stopped(self, agent: UUID, stop: TurnStop) -> None:
        with self._writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if authority.writable:
                stop_open_turn(conn, stop)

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
            state.closing = True
            stop = self._stop(cause)
            if state.active is not None:
                self._mark_stopped(agent, stop)
            lost = tuple(item.description for item in self.schedule_work(agent))
            try:
                await self._driver.close_session(agent, session, reason=reason)
                if state.reader is not None:
                    await state.reader
                if state.active is not None and state.active.steps is not None:
                    await state.active.steps.finish()
                if state.projection is not None:
                    await state.projection
                record = await self._driver.project(
                    agent,
                    session,
                    writer_alive=False,
                    terminal=None,
                    submitted=tuple(state.offered.values()),
                )
                state.apply_record(record)
                if record.ambiguous:
                    state.parked.update(
                        fact.receipt.inbox_id
                        for batch in state.offered.values()
                        for fact in batch.members
                    )
                self._settle_stop(agent, state, stop, lost)
                await self._driver.record_unread(
                    agent, session, state.count_unread() if failed else ()
                )
            except Exception:
                state.unreaped = True
                raise
            else:
                state.session = state.reader = state.projection = None
                state.pending.clear()
                state.offered.clear()
                state.terminals.clear()
                state.lost.clear()
                state.handoff, state.handoff_wake = None, False
                state.opening = None
                state.cursor = 0
                state.exited = state.tail_dirty = False
                state.unreaped = False
                self._finished(agent, state)
                self.close_left_open(agent)
            finally:
                state.closing = False
                state.wake.set()

    def _note_refusal(self, agent: UUID, error: Exception) -> None:
        with self._writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if authority.writable:
                record_session_refusal(conn, error, self.now())
        self.notify_timeline(agent)

    def _settle_stop(
        self, agent: UUID, state: AgentLane, stop: TurnStop, lost: tuple[str, ...]
    ) -> None:
        with self._writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if authority.writable:
                settle_stop(conn, agent, stop, parked=state.parked, lost=lost)

    async def quiesce(self, agent: UUID) -> None:
        state = self._agents.get(agent)
        if state is not None:
            await self._close(agent, state, reason="host quiesce")
            # A queued handoff may already be behind the cursor when the new pin activates it.
            state.handoff, state.handoff_wake = None, False
            state.cursor = 0

    def cancel_for_shutdown(self) -> None:
        for state in self._agents.values():
            state.wake.set()

    async def _ready(self, agent: UUID, state: AgentLane) -> bool:
        if state.unreaped or state.closing:
            return False
        if state.exited:
            await self._close(agent, state, reason="harness exited", failed=True)
            return False
        if self._blocked(agent):
            if state.session is not None and (not state.busy or self._is_frozen(agent)):
                await self.quiesce(agent)
            return False
        return True

    def _can_compact(self, state: AgentLane) -> bool:
        if not state.controls or state.active is not None:
            return False
        through = state.controls[0].through
        return not any(
            fact.receipt.inbox_id <= through and fact.receipt.inbox_id not in state.parked
            for batch in state.offered.values()
            for fact in batch.members
        )

    async def _retire_expired_session(self, agent: UUID, state: AgentLane) -> None:
        idle_for = self._clock.monotonic() - state.last_used
        if (
            state.session is not None
            and idle_for >= self._policy.idle_ttl_seconds
            and not self.schedule_work(agent)
        ):
            await self._close(agent, state, reason="idle session")

    async def _advance_idle(
        self,
        agent: UUID,
        state: AgentLane,
        facts: tuple[HostInboundFact, ...],
        *,
        restart: bool,
    ) -> bool:
        if restart and state.projection is not None and not state.projection.done():
            return False
        if not restart and not facts and not state.controls:
            await self._retire_expired_session(agent, state)
            return False
        if self._admit is not None and not await self._admit(agent):
            return False
        # Admission may switch the runtime and stage its handoff before the next offer.
        self._drain(agent, state)
        facts = self._eligible(state)
        if facts and state.active is None and not state.held:
            await self._send(agent, state, facts)
        elif not facts and self._can_compact(state):
            await self._compact(agent, state)
            return True
        return False

    async def _advance(self, agent: UUID, state: AgentLane) -> bool:
        if not await self._ready(agent, state):
            return False
        self._drain(agent, state)
        if state.interrupt_target is not None or state.opening is not None:
            return False
        facts = self._eligible(state)
        restart = self._pending_restart is not None and self._pending_restart(agent)
        if state.active is None:
            return await self._advance_idle(agent, state, facts, restart=restart)
        if facts and state.flush and not restart:
            await self._send(agent, state, facts)
        return False

    async def _advance_locked(self, agent: UUID, state: AgentLane) -> bool:
        if self._agent_lock is None:
            return await self._advance(agent, state)
        async with self._agent_lock(agent):
            return await self._advance(agent, state)

    async def run_inbox(self, agent: UUID, wake: asyncio.Event, stop: asyncio.Event) -> None:
        state = self._lane(agent)
        state.wake = wake
        wake.set()
        async with asyncio.TaskGroup() as tasks:
            state.tasks = tasks
            try:
                await self._run_lane(agent, state, stop)
            finally:
                await self._stop_lane(agent, state)
                state.tasks = None

    async def _run_lane(self, agent: UUID, state: AgentLane, stop: asyncio.Event) -> None:
        wake = state.wake
        while not stop.is_set():
            _ = await wake.wait()
            wake.clear()
            if stop.is_set():
                break
            try:
                while await self._advance_locked(agent, state):
                    if stop.is_set():
                        break
            except Exception:
                logger.opt(exception=True).warning("Harness command failed for agent {}", agent)
                if state.session is not None and not state.unreaped:
                    try:
                        await self._close(
                            agent, state, reason="harness command failed", failed=True
                        )
                    except Exception:
                        logger.opt(exception=True).warning(
                            "Harness close failed after command failure for agent {}", agent
                        )

    async def _stop_lane(self, agent: UUID, state: AgentLane) -> None:
        if state.unreaped:
            return
        deploying = self._deploying is not None and self._deploying()
        cause = StopCause.DEPLOY if deploying else StopCause.RESTART
        if state.active is not None:
            # Before the interrupt: the turn reports its end while the session still closes.
            self._mark_stopped(agent, self._stop(cause))
        interrupt = state.interrupt
        if interrupt is not None and not interrupt.done():
            with suppress(asyncio.CancelledError):
                await interrupt
        elif state.session is not None and state.active is not None:
            session = state.session
            if session.harness != Harness.MEIVA.value:
                await self._interrupt(agent, state, session, state.active)
        if not state.unreaped:
            await self._close(agent, state, reason="host shutdown", cause=cause)
