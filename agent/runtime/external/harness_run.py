from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import replace
from functools import partial

from psycopg_pool import PoolTimeout

from agent.db import ClaimedInbound
from agent.preparation.external import record_external_assistant_reply
from agent.runtime.control import (
    ModelInterruptedError,
)
from agent.runtime.external.continuations import (
    ContinuationWork,
    dispatch_continuation,
    record_continuation_receipt,
)
from agent.runtime.external.harness_activity import stage_fault_usage, stage_turn_usage
from agent.runtime.external.harness_foreground import (
    Commit,
    Foreground,
    HaltedSettlement,
    Handed,
    Requeue,
    Settlement,
    TurnProtocol,
    WakePlan,
    event_generation,
    pop_committed_for_halt,
)
from agent.runtime.external.harness_inbox import (
    accepted_watermark,
    commit_handed,
    defer_reconciliation,
    harness_reply_correction,
    mark_input_group,
    recovery_notes_first,
    requeue_handed,
    reserve_head_batch,
    settle_halted_turn,
)
from agent.runtime.external.harness_interrupt import (
    TimelineNotifications,
    current_stall_proof,
    probe_foreground_idle,
    probe_foreground_stall,
)
from agent.runtime.external.harness_prompt import compaction_note, prepare_prompt, render_wake
from agent.runtime.external.recovery import DeliveryRecovery, HaltedAttempt, RecoveryEvidence
from agent.runtime.external.reply_watermarks import ReplyWatermarks
from agent.runtime.external.turn_input import ForegroundInput
from agent.runtime.turn_stamp import persist_last_active
from base.agents.context import MeivaContext
from base.agents.messages.harness_input_key import row_input_key
from base.api_contracts.agent_contract import ResumeState, SubmissionBatch
from base.events.live.projection import LLMDone
from base.events.live.publisher import AgentEventPublisher
from base.lm.harness import (
    AssistantText,
    BackgroundWaitReporting,
    BridgeEvent,
    EventSubscription,
    HarnessClosedError,
    HarnessInput,
    HarnessNotDeliveredError,
    HarnessSetupError,
    InputInContext,
    InputLost,
    SessionFailed,
    TurnCompleted,
    TurnStarted,
    completed_turn,
    fault_of_event,
)
from base.lm.harness.engine import RuntimeSession, TurnEngine
from base.lm.harness.session.evidence.model import (
    OutputEvidence,
)
from base.log import logger
from base.telemetry.tracing import link_inbox_input

# meiva:note
# Delivery is woken by the host's inbound wake, so the queue is not polled while a turn runs. The
# fallback only bounds the cost of a lost wake. After a refusal (Antigravity refuses an input for a
# conversation that is just starting or just ending) the same input is not sent again by this run.
# The run waits for the foreground and a short backoff, then the next invocation owns the retry.
# meiva:link agent/graph/docs/harness-turn.md
DELIVERY_FALLBACK_SECONDS = 15.0
REDELIVER_BACKOFF_SECONDS = 2.0
POOL_RETRY_SECONDS = 1.0


# meiva:note
# One invocation's foreground: deliver the inbox, settle what the harness reports.
#
# Two tasks share it, both on one event loop and both yielding only at awaits: the event reader folds
# each event into the pure `Foreground` and writes its settlements, and the delivery loop hands the head
# of the inbox over when it can and decides when the invocation may end.
class ForegroundRun:
    def __init__(
        self,
        ctx: MeivaContext,
        agent_id: int,
        bridge: TurnEngine,
        projector: TimelineNotifications,
        state: ForegroundInput,
        publisher: AgentEventPublisher,
        *,
        check_completed_record: Callable[[], Awaitable[HarnessSetupError | None]],
        stall_seconds: float,
        keys_with_recorded_output: Callable[[Sequence[str]], Awaitable[frozenset[str]]]
        | None = None,
        output_evidence: Callable[[Sequence[str]], Awaitable[dict[str, OutputEvidence]]]
        | None = None,
    ) -> None:
        if stall_seconds <= 0:
            raise ValueError(f"stall_seconds must be positive, got {stall_seconds!r}")
        self._ctx = ctx
        self._agent_id = agent_id
        self._bridge = bridge
        self._projector = projector
        self._check_completed_record = check_completed_record
        self._recovery = DeliveryRecovery(
            ctx,
            agent_id,
            bridge,
            self._inbound_committed,
            state.direct,
            RecoveryEvidence(output_evidence, keys_with_recorded_output),
            continuation_timeout_seconds=stall_seconds,
        )
        self._continuation: tuple[Handed, str] | None = None
        self._continuation_work: ContinuationWork | None = None
        self.protocol = TurnProtocol(
            explicit_visibility=ctx.require_agent().prompt.user_delivery_mode == "prefix",
            non_human_wake=state.non_human_wake,
        )
        self._publisher = publisher
        self._baseline = state.user_delivery_baseline
        self._direct = state.direct
        self._recorded_assistant_reply = False
        self.fg = Foreground()
        self._synthetic: list[tuple[Handed, str]] = []
        self._prompts: dict[str, str] = {}
        self._folded: dict[str, tuple[tuple[Handed, str], ...]] = {}
        for raw in state.harness_inputs:
            key, prompt = str(raw["key"]), str(raw["prompt"])
            if not prompt.strip():
                raise ValueError(f"synthetic input {key!r} has no text")
            self._synthetic.append((Handed(key, None), prompt))
        self.last_key = f"inbound-turn-{agent_id}"
        self.interrupted = False
        self._terminal_turns: dict[str, bool] = {}
        self._stop_requested = False
        self._correcting = False
        self._turn_ended = False
        self._streamed: dict[str, list[str]] = {}
        self._turn_inputs: dict[str, list[str]] = {}
        self._committed_by_turn: dict[str, list[Handed]] = {}
        self._taken_back_for_abort: tuple[Handed, ...] = ()
        self._changed = asyncio.Event()
        self._backoff_until = 0.0
        self._handoff_after_requeue = False
        self._failure: Exception | None = None
        # meiva:note
        # Inputs the harness has settled whose settlement is not yet written. They are no longer in `fg`, but
        # they are still unsettled as far as the database goes: the invocation must not end (nor a cancelled
        # write be forgotten) while one is in flight.
        # meiva:link agent/graph/docs/harness-foreground.md
        self._settling: list[Handed] = []
        self._kept: set[str] = set()
        self._resumed = False
        self._subscription: EventSubscription | None = None
        self._reading = False
        self._clock = ctx.require_clock()
        self._stall_seconds = stall_seconds
        self._last_heard = 0.0
        self._accepted_watermark = 0
        self._reply_watermarks = ReplyWatermarks()
        self._background_probe: asyncio.Task[None] | None = None

    @property
    def hosted(self) -> bool:
        return self._direct

    def _unsettled(self) -> tuple[Handed, ...]:
        return (*self.fg.handed, *self._settling)

    @property
    def awaiting_reply(self) -> bool:
        return self.fg.awaiting_reply or bool(self._settling)

    def settled_for_background_exit(self, parked_turn_id: str | None) -> bool:
        return (
            not self._synthetic
            and not self._unsettled()
            and (
                (
                    parked_turn_id is not None
                    and self.fg.can_wait_on_background
                    and self.fg.turns == frozenset((parked_turn_id,))
                )
                or (not self.fg.turns and self._turn_ended)
            )
        )

    @property
    def _answered_watermark(self) -> int:
        return self._reply_watermarks.answered

    def stop_foreground(self) -> str | None:
        self._stop_requested = True
        self._changed.set()
        return next(iter(self.fg.turns)) if len(self.fg.turns) == 1 else None

    def terminal_turn(self, turn_id: str) -> bool | None:
        return self._terminal_turns.get(turn_id)

    def pending_inputs(self) -> list[dict[str, str]]:
        return [{"key": handed.key, "prompt": prompt} for handed, prompt in self._synthetic]

    async def settle_halted_turn(
        self,
        *,
        turn_id: str | None,
        reason: str,
        record_breaker: bool = True,
        keep_session: bool = False,
    ) -> HaltedSettlement:
        committed = pop_committed_for_halt(self._committed_by_turn, turn_id)
        taken_back, self._taken_back_for_abort = self._taken_back_for_abort, ()
        attempt = HaltedAttempt(
            tuple(committed), taken_back, self._unsettled(), reason, record_breaker, keep_session
        )
        return await self._recovery.halt(attempt)

    async def record_halt(self, *, reason: str) -> None:
        _ = await settle_halted_turn(self._ctx, self._agent_id, (), reason=reason)

    async def retire_unconfirmed(self) -> list[int]:
        return await self._recovery.retire_unconfirmed(self._unsettled())

    def _inbound_committed(self, *, human_input: bool = False) -> None:
        if human_input:
            self.protocol.non_human_wake = False
        self._projector.post(
            partial(self._projector.sink.inbound_committed, human_input=human_input)
        )

    async def _adopt_claimed(self) -> None:
        adoption = await self._recovery.adopt_claimed()
        if adoption.stdin_continuation:
            self._continuation = adoption.resume
            self._continuation_work = adoption.continuation
        elif adoption.resume is not None and not self._synthetic:
            self._synthetic.append(adoption.resume)
        if adoption.keep:
            self.fg = self.fg.hand(adoption.keep)
            self._kept = {item.key for item in adoption.keep}
            self._bridge.adopt(list(self._kept))

    async def _recheck_kept(self) -> None:
        work = self._continuation_work
        keys = self._kept | ({work.key} if work else set())
        if work is None:
            await self._recovery.recheck(tuple(item for item in self.fg.handed if item.key in keys))
        else:
            await self._recovery.finish_continuation(work)
            self._continuation_work = None
        self._kept = set()
        self.fg = self.fg.withdraw(frozenset(keys))

    async def execute(self) -> None:
        if self._direct:
            self._accepted_watermark = await accepted_watermark(self._ctx, self._agent_id)
        bridge = self._bridge
        subscription = (
            await bridge.updates(ResumeState(self._accepted_watermark))
            if self._direct and isinstance(bridge, RuntimeSession)
            else await bridge.subscribe()
        )
        self._subscription = subscription
        self._last_heard = self._clock.monotonic()
        self.fg = replace(self.fg, generation=self._bridge.generation)
        outcome: BaseException | None = None
        try:
            async with asyncio.TaskGroup() as tasks:
                reader = tasks.create_task(
                    self._read(subscription), name=f"harness-read-{self._agent_id}"
                )
                waker = tasks.create_task(self._wake(), name=f"harness-wake-{self._agent_id}")
                try:
                    await self._adopt_claimed()
                    await self._deliver_until_quiet(tasks)
                except BaseException as error:
                    outcome = error
                finally:
                    _ = reader.cancel()
                    _ = waker.cancel()
                    if self._background_probe is not None:
                        _ = self._background_probe.cancel()
        finally:
            subscription.close()
        if (failure := outcome or self._failure) is not None:
            if self._continuation_work is not None and isinstance(failure, HarnessClosedError):
                await self._recheck_kept()
            raise failure

    async def _read(self, subscription: EventSubscription) -> None:
        try:
            while (event := await subscription.get()) is not None:
                self._last_heard = self._clock.monotonic()
                self._reading = True
                try:
                    await self._on_event(event)
                finally:
                    self._reading = False
            self._failure = HarnessClosedError(
                "harness event stream ended while inputs were in flight"
            )
        except Exception as exc:
            self._failure = exc
        self._changed.set()

    async def _wake(self) -> None:
        while True:
            await self._bridge.wait_inbound(DELIVERY_FALLBACK_SECONDS)
            self._changed.set()

    def _advance_foreground(self, event: BridgeEvent) -> tuple[Settlement, ...]:
        reply_current = True
        if self._direct and isinstance(event, AssistantText):
            reply_current = self._apply_reply_watermark(event)
        self.fg, settlements = self.fg.on_event(event, reply_current=reply_current)
        self._settling.extend(s.handed for s in settlements)
        if not self._direct and isinstance(event, AssistantText) and event.text.strip():
            _ = self._committed_by_turn.pop(event.turn_id, None)
        return settlements

    def _apply_reply_watermark(self, reply: AssistantText) -> bool:
        if not reply.text.strip() or self._unsettled() or reply.turn_id not in self.fg.turns:
            return False
        return self._reply_watermarks.apply(
            reply,
            self._turn_inputs.get(reply.turn_id, ()),
            process_generation=self.fg.generation,
            accepted=self._accepted_watermark,
        )

    async def _on_event(self, event: BridgeEvent) -> None:
        wrong_end_generation = (
            isinstance(event, SessionFailed)
            and event.stream_end is not None
            and event.stream_end.generation > 0
            and event.stream_end.generation != self._bridge.generation
        )
        if wrong_end_generation or self.fg.is_stale(event):
            logger.info(
                "dropped a frame of an earlier harness process",
                event="harness_event_stale",
                agent_id=self._agent_id,
                event_kind=type(event).__name__,
                event_generation=event_generation(event),
                generation=self.fg.generation,
            )
            return
        if (fault := fault_of_event(self._ctx.harness, event)) is not None:
            await stage_fault_usage(self._ctx, self._agent_id, self._bridge.model, fault)
            raise fault
        settlements = self._advance_foreground(event)
        if self.protocol.observe(event):
            self._projector.post(partial(self._projector.sink.on_event, event))
        match event:
            case TurnStarted(turn_id=turn_id, keys=keys):
                self._reply_watermarks.opening[turn_id] = frozenset(keys)
            case AssistantText(turn_id=turn_id, text=text):
                self._streamed.setdefault(turn_id, []).append(text)
                if text.strip():
                    if not self._direct and self.fg.can_wait_on_background and not self._settling:
                        self._reply_watermarks.answered = self._accepted_watermark
                    await self._record_assistant_reply()
                    await persist_last_active(self._ctx, self._agent_id, text)
            case InputInContext(key=key, turn_id=turn_id):
                self._turn_inputs.setdefault(turn_id, []).append(key)
            case TurnCompleted():
                await self._on_turn_completed(event)
            case _:
                pass
        for settlement in settlements:
            await self._settle(settlement, lost=isinstance(event, InputLost))
            self._settling.remove(settlement.handed)
        self._changed.set()

    async def _record_assistant_reply(self) -> None:
        if self._direct and not self._recorded_assistant_reply:
            await record_external_assistant_reply(self._ctx, self._agent_id)
            self._recorded_assistant_reply = True

    async def _on_turn_completed(self, event: TurnCompleted) -> None:
        _ = self._reply_watermarks.opening.pop(event.turn_id, None)
        turn = completed_turn(event, "".join(self._streamed.pop(event.turn_id, [])))
        self.protocol.completed(turn)
        if turn.text.strip() and not turn.is_error:
            await self._record_assistant_reply()
        try:
            await stage_turn_usage(self._ctx, self._agent_id, self._bridge.model, turn)
        finally:
            self._projector.post(
                partial(
                    self._projector.sink.finish,
                    (turn,),
                    interrupted=turn.interrupted,
                    input_keys=self._turn_inputs.pop(turn.turn_id, []),
                )
            )
            requires_record = not turn.interrupted and bool(self.protocol.has_activity or turn.text)
            if (
                requires_record
                and (record_error := await self._check_completed_record()) is not None
            ):
                raise record_error
            _ = self._committed_by_turn.pop(event.turn_id, None)
            if not turn.is_error:
                self.protocol.has_delivered_output = False
                self._taken_back_for_abort = ()
            self._turn_ended = True
            self._terminal_turns[turn.turn_id] = turn.interrupted
            if turn.interrupted:
                self.interrupted = True
            else:
                done = LLMDone(agent_id=self._agent_id).model_dump_json()
                self._projector.post_terminal(partial(self._publisher.emit, done))
                await persist_last_active(self._ctx, self._agent_id, turn.text)

    async def _settle(self, settlement: Settlement, *, lost: bool) -> None:
        work = self._continuation_work
        if work is not None and settlement.handed.key == work.key:
            await record_continuation_receipt(
                self._ctx,
                self._agent_id,
                work,
                turn=settlement.turn_id if isinstance(settlement, Commit) else None,
                generation=self.fg.generation,
            )
            return
        if self._direct and lost:
            await defer_reconciliation(self._ctx, self._agent_id, (settlement.handed,))
            return
        if self._direct and isinstance(settlement, Requeue) and settlement.handed.key in self._kept:
            return
        match settlement:
            case Commit(handed=handed, turn_id=turn_id):
                self._committed_by_turn.setdefault(turn_id, []).append(handed)
                await commit_handed(self._ctx, self._agent_id, [handed], direct=self._direct)
                self._inbound_committed(human_input=handed.human)
            case Requeue(handed=handed, reason=reason):
                logger.info(
                    "harness input returned to the queue",
                    event="harness_input_requeued",
                    agent_id=self._agent_id,
                    key=handed.key,
                    reason=reason,
                )
                self._backoff_until = asyncio.get_running_loop().time() + REDELIVER_BACKOFF_SECONDS
                self._handoff_after_requeue = True
                if handed.inbound_id is None:
                    self._synthetic.insert(0, (handed, self._prompts[handed.key]))
                else:
                    await requeue_handed(self._ctx, self._agent_id, [handed])
                self._restore_folded([handed])

    async def _deliver_until_quiet(self, tasks: asyncio.TaskGroup) -> None:
        while self._failure is None:
            self._changed.clear()
            if self._ready_to_recheck():
                await self._recheck_kept()
                continue
            if self._stop_requested and self._foreground_quiet():
                return
            if self._handoff_after_requeue:
                if await self._settle_before_handoff(tasks):
                    return
                continue
            try:
                delivered = await self._deliver_ready()
            except PoolTimeout as exc:
                # meiva:note
                # PoolTimeout comes from borrowing a connection, before any reservation SQL ran, so there
                # is nothing to undo: the same attempt is made after a short wait.
                # meiva:link agent/graph/docs/harness-foreground.md
                logger.warning(
                    "harness delivery could not borrow a database connection",
                    event="harness_delivery_pool_timeout",
                    agent_id=self._agent_id,
                    error=str(exc),
                    retry_after_seconds=POOL_RETRY_SECONDS,
                )
                self._backoff_until = asyncio.get_running_loop().time() + POOL_RETRY_SECONDS
                continue
            if delivered:
                self._resumed = (
                    self._resumed or bool(self._kept) or self._continuation_work is not None
                )
                continue
            backoff = self._backoff_until - asyncio.get_running_loop().time()
            if self._nothing_left() and backoff <= 0:
                if not await self._queue_correction():
                    return
                continue
            await self._wait_for_change(
                tasks, backoff if backoff > 0 else DELIVERY_FALLBACK_SECONDS
            )

    async def _settle_before_handoff(self, tasks: asyncio.TaskGroup) -> bool:
        if self._ready_to_recheck():
            await self._recheck_kept()
            return False
        backoff = self._backoff_until - asyncio.get_running_loop().time()
        if self._foreground_quiet() and backoff <= 0:
            _ = await self._queue_correction()
            return True
        await self._wait_for_change(tasks, backoff if backoff > 0 else DELIVERY_FALLBACK_SECONDS)
        return False

    async def _sample_background_wait(self) -> None:
        bridge = self._bridge
        if not isinstance(bridge, BackgroundWaitReporting):
            return
        try:
            _ = await bridge.waiting_on_background(self.fg.turns)
        except Exception:
            logger.opt(exception=True).warning(
                "agent {agent_id}: background work could not be confirmed for EOF settlement",
                agent_id=self._agent_id,
            )

    def _stall_silence(self) -> float:
        if self._failure is not None or self._foreground_quiet():
            return 0.0
        now = self._clock.monotonic()
        if self._reading or (self._subscription is not None and self._subscription.unread):
            self._last_heard = now
        heard = self._last_heard
        if not self.fg.can_wait_on_background and not self._unsettled():
            floor = self._bridge.silence_floor_monotonic(self.fg.turns)
            if floor is not None:
                heard = max(heard, floor)
        return now - heard

    async def _confirmed_stall_window(self, foreground: Foreground, accepted: int) -> float | None:
        if (
            not foreground.can_wait_on_background
            or self._settling
            or self._answered_watermark != accepted
        ):
            return None
        budget = max(0.0, self._stall_seconds - self._stall_silence())
        if self._direct:
            proof = await probe_foreground_stall(
                self._bridge,
                foreground.turns,
                self._changed,
                self._agent_id,
                accepted_input_watermark=accepted,
                timeout=budget,
            )
            now = self._clock.monotonic()
            if (
                proof is None
                or self.fg is not foreground
                or self._failure is not None
                or not current_stall_proof(
                    proof, self._bridge, foreground.turns, self._accepted_watermark, now=now
                )
            ):
                return None
            self._last_heard = max(self._last_heard, proof.observed_monotonic)
            return proof.expires_monotonic - now
        if (
            await probe_foreground_idle(
                self._bridge, foreground.turns, self._changed, self._agent_id, timeout=budget
            )
            and self.fg is foreground
            and self._failure is None
        ):
            return DELIVERY_FALLBACK_SECONDS
        return None

    async def _wait_for_change(self, tasks: asyncio.TaskGroup, timeout: float) -> None:
        foreground = self.fg
        accepted = self._accepted_watermark
        window = await self._confirmed_stall_window(foreground, accepted)
        if window is not None:
            timeout = min(timeout, window)
            if self._background_probe is None or self._background_probe.done():
                self._background_probe = tasks.create_task(self._sample_background_wait())
        else:
            timeout = self.fg.bound_stall_wait(
                timeout=timeout, silent=self._stall_silence(), stall_seconds=self._stall_seconds
            )
        with suppress(TimeoutError):
            _ = await asyncio.wait_for(self._changed.wait(), timeout)
        if window is not None and not self._direct and self.fg is foreground:
            self._last_heard = self._clock.monotonic()

    # meiva:note
    # The invocation may end only when nothing is in flight: no input handed over and unsettled, no turn
    # running, no event read but not yet written, and none still waiting to be read. A turn the CLI began
    # on its own while the agent was idle reaches the invocation as events already queued on its
    # subscription, so an empty `fg` alone does not mean there is nothing to present.
    # meiva:link agent/graph/docs/harness-foreground.md
    def _nothing_left(self) -> bool:
        return self._foreground_quiet() and not self._synthetic

    def _foreground_quiet(self) -> bool:
        waiting = self._subscription is not None and self._subscription.unread
        return self.fg.quiet and not self._settling and not self._reading and not waiting

    # meiva:note
    # Inputs known not to have reached the session go back to the queue and synthetic inputs
    # go back to the front of the pending ones, to be delivered when a session can.
    # meiva:link agent/graph/docs/harness-foreground.md
    async def _take_back(self, batch: Sequence[Handed], keys: frozenset[str] | None) -> None:
        work = self._continuation_work
        handed = [
            entry
            for entry in batch
            if (keys is None or entry.key in keys) and (work is None or entry.key != work.key)
        ]
        self._taken_back_for_abort = (*self._taken_back_for_abort, *handed)
        self.fg = self.fg.withdraw(frozenset(h.key for h in handed))
        await requeue_handed(self._ctx, self._agent_id, handed)
        self._synthetic[:0] = [(h, self._prompts[h.key]) for h in handed if h.inbound_id is None]
        self._restore_folded(handed)

    # meiva:note
    # A refused, lost or untaken wake input is handed over again with what rode in it: the synthetic
    # inputs go back in front of the pending ones and fold into the next wake input the same way.
    def _restore_folded(self, handed: Sequence[Handed]) -> None:
        for entry in reversed(handed):
            self._synthetic[:0] = self._folded.pop(entry.key, ())

    # meiva:note
    # Reserve the head of the inbox, unless a refusal is still backing off. A refusal can be folded in
    # while the reservation runs; what was just reserved is then handed back unsent, so the refused
    # inputs keep their place ahead of anything newer.
    # meiva:link agent/graph/docs/harness-turn.md
    async def _reserve(self) -> list[ClaimedInbound] | None:
        rows = await reserve_head_batch(self._ctx, self._agent_id, direct=self._direct)
        if self._stop_requested or asyncio.get_running_loop().time() < self._backoff_until:
            await self._give_back(rows)
            return None
        for item in rows:
            link_inbox_input(item.trace_context)
        return rows

    async def _give_back(self, rows: Sequence[ClaimedInbound]) -> None:
        await requeue_handed(
            self._ctx, self._agent_id, [Handed(row_input_key(r.id, r.payload), r.id) for r in rows]
        )

    def _begin_delivery(self, handed: Sequence[Handed]) -> None:
        if not self.awaiting_reply:
            self.protocol.has_delivered_output = False
        self.last_key = handed[-1].key
        self.fg = self.fg.hand(tuple(handed))
        self._last_heard = self._clock.monotonic()

    async def _submit(self, inputs: Sequence[HarnessInput], *, compaction_note: str = "") -> None:
        bridge = self._bridge
        if self._stop_requested:
            raise HarnessNotDeliveredError("a durable interrupt has stopped new submissions")
        if self._direct and isinstance(bridge, RuntimeSession):
            batch = SubmissionBatch(tuple(inputs), self._accepted_watermark)
            await bridge.submit(batch, compaction_note=compaction_note)
        else:
            await bridge.deliver(inputs, compaction_note=compaction_note)

    async def _deliver_ready(self) -> bool:
        if self._stop_requested or asyncio.get_running_loop().time() < self._backoff_until:
            return False
        if self._continuation is not None:
            entry, prompt = self._continuation
            self._continuation = None
            work = self._continuation_work
            if work is None:
                raise RuntimeError("continuation has no durable dispatch record")
            if not await dispatch_continuation(self._ctx, self._agent_id, work):
                await self._recheck_kept()
                return True
            self._prompts[entry.key] = prompt
            self._begin_delivery([entry])
            try:
                await self._submit([HarnessInput.of(entry.key, prompt)])
            except HarnessNotDeliveredError as exc:
                if exc.keys is None or entry.key in exc.keys:
                    await record_continuation_receipt(
                        self._ctx,
                        self._agent_id,
                        work,
                        turn=None,
                        generation=self.fg.generation,
                        not_written=True,
                    )
                    self.fg = self.fg.withdraw(frozenset((entry.key,)))
                    self._continuation_work = None
                raise
            return True
        reserved = await self._reserve()
        if reserved is None:
            return False
        rows = recovery_notes_first(reserved)
        synthetic, self._synthetic = self._synthetic, []
        try:
            plan = render_wake(self._ctx, rows, synthetic)
        except Exception:
            await self._give_back(rows)
            raise
        return await self._deliver_plan(rows, plan)

    async def _accept_plan(self, plan: WakePlan) -> None:
        if self._direct:
            for entry in plan.handed:
                watermark = await mark_input_group(
                    self._ctx, self._agent_id, entry.row_ids, entry.key, direct=True
                )
                self._reply_watermarks.submitted[entry.key] = watermark
                self._accepted_watermark = max(self._accepted_watermark, watermark)
        elif (group := plan.group) is not None:
            _ = await mark_input_group(self._ctx, self._agent_id, group.row_ids, group.key)

    async def _deliver_plan(self, rows: Sequence[ClaimedInbound], plan: WakePlan) -> bool:
        handed, inputs = plan.handed, list(plan.inputs)
        self._prompts.update(plan.prompts)
        if plan.folded:
            self._folded[handed[0].key] = plan.folded
        if not handed and not plan.settled_now:
            return False
        if plan.settled_now:
            await commit_handed(self._ctx, self._agent_id, plan.settled_now)
            self._inbound_committed()
        await requeue_handed(self._ctx, self._agent_id, plan.held)
        if not handed:
            return True
        compact = (
            await compaction_note(self._ctx, self._agent_id)
            if self._bridge.context_compacted
            else ""
        )
        if (
            self._direct
            and rows
            and handed[0].row_ids
            and not self._unsettled()
            and not self.fg.turns
        ):
            inputs[0] = await prepare_prompt(
                self._ctx, self._agent_id, rows, inputs[0], compacted=self._bridge.context_compacted
            )
        await self._accept_plan(plan)
        await self._deliver_inputs(handed, inputs, compaction_note=compact)
        return True

    async def _deliver_inputs(
        self, handed: Sequence[Handed], inputs: Sequence[HarnessInput], *, compaction_note: str
    ) -> None:
        self._begin_delivery(handed)
        self._projector.post(
            partial(self._projector.sink.note_input_keys, [item.key for item in inputs])
        )
        try:
            await self._submit(inputs, compaction_note=compaction_note)
        except HarnessNotDeliveredError as exc:
            await self._take_back(handed, exc.keys)
            raise
        except (HarnessClosedError, HarnessSetupError, ModelInterruptedError):
            raise
        except Exception as exc:
            raise HarnessSetupError(
                f"{self._ctx.harness.value} could not take the input: {exc}"
            ) from exc
        self._last_heard = self._clock.monotonic()

    # meiva:note
    # What the harness stored itself is waited for only while there is something that makes it deliver:
    # once the recovery turn is over and every other input is settled, what is still missing is asked
    # about once more instead of waited for.
    def _ready_to_recheck(self) -> bool:
        if (
            self._continuation_work is not None
            and self._continuation is None
            and self._clock.now() >= self._continuation_work.deadline
        ):
            return True
        return (
            bool(self._continuation_work or any(h.key in self._kept for h in self.fg.handed))
            and self._resumed
            and not self._synthetic
            and not self._settling
            and not self.fg.turns
            and (self._subscription is None or not self._subscription.unread)
            and all(h.key in self._kept for h in self.fg.handed)
        )

    async def _queue_correction(self) -> bool:
        if not self._turn_ended or self.interrupted:
            return False
        self._turn_ended = False
        invalid = self.protocol.take_invalid_reply()
        correction = await harness_reply_correction(
            self._ctx,
            self._agent_id,
            self._baseline,
            invalid=invalid,
            key=self.last_key,
            correcting=self._correcting,
        )
        if correction is None:
            return False
        self._correcting = True
        self._synthetic.append(correction)
        return True
