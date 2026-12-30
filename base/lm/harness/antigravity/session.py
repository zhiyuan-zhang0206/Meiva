from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path

from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import (
    AckSignal,
    ArpEvent,
    AssistantText,
    SessionFailed,
    SessionStarted,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.antigravity.background import (
    SCHEDULE_TOOL,
    BackgroundState,
    parent_schedule_tasks,
)
from base.lm.harness.antigravity.background.tracker import BackgroundTracker
from base.lm.harness.antigravity.config import AntigravityConfig
from base.lm.harness.antigravity.mapping import (
    OutputProjection,
    ToolUpdates,
)
from base.lm.harness.antigravity.reconciliation.opening import (
    AgyOpening,
    SessionCleanup,
)
from base.lm.harness.antigravity.session_ops import (
    CompactionWatcher,
    SessionOperations,
    fetch_descendants,
)
from base.lm.harness.antigravity.trajectory import RunStatus, Trajectory, live_step_status
from base.lm.harness.antigravity.transcript.input_store import (
    drop_input,
    log_prompt,
    received_keys,
)
from base.lm.harness.antigravity.transcript.snapshot import (
    PrefixReader,
    TranscriptSnapshot,
    agy_home,
)
from base.lm.harness.antigravity.transport import (
    AgyTransport,
    TransportClosedError,
)
from base.lm.harness.antigravity.turns.foreground import PromptTurn, unwritten
from base.lm.harness.antigravity.turns.subagent_files import IdleReplies, SubagentReader
from base.lm.harness.base_session import (
    EVENT_STREAM_END,
    ActiveTurn,
    SessionBinding,
    SessionClock,
)
from base.lm.harness.cancel import CancelReport, spawned_since, unobserved_cancel
from base.lm.harness.delivery import (
    HarnessInput,
    InputPhase,
    InputPreparation,
    validated_batch,
)
from base.lm.harness.process import ChildProbe
from base.lm.harness.session import (
    BackgroundWork,
    InputsNotWrittenError,
    SessionClosedError,
    SessionTotals,
)
from base.lm.harness.session.transcript.record_file import RecordPrefix
from base.log import logger

TRANSCRIPT_POLL_SECONDS = 0.5


def _trajectory_allows_schedule_detach(
    trajectory: Trajectory,
    *,
    expected_last_step: int,
    schedule_steps: frozenset[int],
) -> bool:
    if trajectory.status is not RunStatus.IDLE:
        return False
    steps = trajectory.steps
    if not steps or trajectory.num_steps != len(steps):
        return False
    live = [step for step in steps if live_step_status(step.status)]
    if not live:
        return False
    if any(
        step.kind != "CORTEX_STEP_TYPE_GENERIC" or step.index not in schedule_steps for step in live
    ):
        return False
    last = steps[-1]
    return (
        last.index == expected_last_step
        and last.kind == "CORTEX_STEP_TYPE_PLANNER_RESPONSE"
        and last.status == "CORTEX_STEP_STATUS_DONE"
    )


class AgySession(SessionOperations):
    harness = "antigravity"

    def __init__(
        self,
        config: AntigravityConfig,
        *,
        environ: Mapping[str, str] | None = None,
        binding: SessionBinding,
        probe: ChildProbe | None = None,
        transport_factory: Callable[[], AgyTransport],
        clock: SessionClock,
        home: Path | None = None,
        count_prefix: PrefixReader = TranscriptSnapshot.count_prefix,
        on_process: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(
            config, binding=binding, probe=probe, totals=SessionTotals(cost_usd=None), clock=clock
        )
        self._on_process = on_process
        self._environ = dict(environ) if environ else None
        has_home = home is not None or bool(environ and environ.get("HOME"))
        self._home = agy_home(home, environ) if has_home else None
        self._opening = AgyOpening(transport_factory, self._home, count_prefix)
        self._closing = SessionCleanup()
        self._transport: AgyTransport | None = None
        self._transport_failed = self._recycle_when_idle = self._resume_projection = False
        self._ended = False
        self._retirement: asyncio.Task[None] | None = None
        self._detach_task: asyncio.Task[None] | None = None
        self._detach_warned_turn: str | None = None
        # The transport whose processes may still run, until a close of it succeeds.
        self._unclosed: AgyTransport | None = None
        self._prompt_turn: PromptTurn | None = None
        self._projection: OutputProjection | None = None
        self._tools = ToolUpdates()
        self._idle_replies = IdleReplies(0, config.max_buffered_events)
        self._subagents = SubagentReader(self._home, watch_record=config.require_output_attribution)
        self._background = BackgroundTracker(
            BackgroundState.configured(
                max_timer_seconds=config.max_schedule_timer_seconds,
                reply_wait_seconds=config.background_reply_seconds,
                subagent_silence_seconds=config.subagent_silence_seconds,
                command_ttl_seconds=config.background_command_ttl_seconds,
                daemon_ttl_seconds=config.daemon_command_ttl_seconds,
            ),
            clock=clock,
            child_label=lambda cid: self._subagents.child_label(self._session_id, cid),
            spawn=self._spawn,
            fetch_descendants=lambda fresh: fetch_descendants(
                self._live_transport,
                max_age=config.subagent_descendant_refresh_seconds,
                force_fresh=fresh,
            ),
            descendant_refresh_interval=config.subagent_descendant_refresh_seconds,
            can_refresh=lambda: self._live_transport() is not None,
        )
        self._compactions = CompactionWatcher()
        self._compact = None

    def _emit(self, event: ArpEvent) -> None:
        if isinstance(event, AssistantText):
            event = replace(event, generation=self.generation)
            if self._prompt_turn is not None and event.turn_id == self._prompt_turn.ticket.turn_id:
                self._background.on_assistant_text(event.turn_id)
        super()._emit(event)
        drop_input(self._home, self._session_id, event)

    async def start(self, *, resume: str | None = None, fork_from: str | None = None) -> None:
        if self._session_id is not None or self._opening.active:
            raise RuntimeError("session already started")
        if self._closed:
            raise SessionClosedError("session is closed")
        if resume is not None and fork_from is not None:
            raise ValueError("cannot set both resume and fork_from")
        resolved_resume = None if fork_from is not None else await self._resolve_resume(resume)
        await self._enter_tasks()
        try:
            _ = await self._open_transport(resolved_resume, fork_from=fork_from)
        except BaseException:
            if not self._closed:
                await self._close_tasks()
            raise

    async def _open_transport(
        self, resume: str | None, *, fork_from: str | None = None
    ) -> AgyTransport:
        if self._closed:
            raise SessionClosedError("session is closed")
        generation = self._begin_generation()
        self._resume_projection = resume is not None or fork_from is not None
        return await self._opening.run(
            resume,
            agent_id=self.agent_id,
            current=lambda: not self._closed and generation == self.generation,
            install=partial(self._install_transport, generation),
            retire=partial(self._close_transport, broken=True),
            fork_from=fork_from,
        )

    async def _install_transport(
        self,
        generation: int,
        transport: AgyTransport,
        session_id: str,
        prefix: RecordPrefix | None,
    ) -> None:
        if self.config.require_output_attribution and self._resume_projection and prefix is None:
            raise RuntimeError("Antigravity cannot verify the resumed provider record prefix")
        if self._on_process is not None:
            if transport.pid is None:
                raise RuntimeError("Antigravity did not start an ACP process")
            await self._on_process(transport.pid)
        previous_session = self._session_id
        self._transport_failed, self._retirement, self._session_id = False, None, session_id
        if previous_session != session_id:
            self._compactions.reset()
            self._observe_compaction(self.transcript(), emit=False)
        self._idle_replies = IdleReplies(0, self.config.max_buffered_events, startup_prefix=prefix)
        self._model = self.config.model
        self._emit(SessionStarted(session_id, self.config.model, str(self.config.cwd)))
        await self._bind()
        self._transport = transport
        for frame in transport.acp.buffered_events():
            self._handle(transport, frame)
        self._reader = self._spawn(self._read_loop(transport, generation))
        _ = self._spawn(self._attend(transport, self._watch(transport, generation)))

    async def close(self, *, reason: str = "closed") -> None:
        self._closed = True
        await self._closing.run(partial(self._close, reason))

    async def _close(self, reason: str) -> None:
        self._background.cancel_refresh()
        self._subagents.reset_transcript()
        if self._prompt_turn is not None:
            self._prompt_turn.finished.set()
        if (ticket := self._active) is not None:
            if ticket.started_at is None:
                self._apply(self._ledger.rejected(ticket.input_key, reason))
            ticket.interrupt_ready.set()
        self._background.signal()
        self._fail_compact("Antigravity session closed during compaction")
        transport = self._transport
        self._active = self._prompt_turn = self._transport = None
        try:
            await self._opening.close()
            if transport is not None:
                await self._close_transport(transport)
            await self._await_retirement()
        finally:
            await self._close_tasks()
            if not self._ended:
                self._ended = True
                self._finish_close(reason)

    async def _close_transport(self, transport: AgyTransport, *, broken: bool = False) -> None:
        self._unclosed = transport
        try:
            await transport.close(broken=broken)
            self._unclosed = None
        finally:
            self._exit_code, self._close_isolated = transport.returncode, transport.close_isolated

    @property
    def cli_pid(self) -> int | None:
        return self._transport.pid if self._transport is not None else None

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        await self.deliver_with_opening(inputs)

    async def steer(self, command: SteerCommand) -> bool:
        turn, transport = self._prompt_turn, self._live_transport()
        if (
            turn is None
            or transport is None
            or self.generation != command.generation
            or turn.ticket.turn_id != command.turn_id
            or turn.ticket.interrupt_requested
        ):
            return False
        try:
            blocks = transport.prompt_input(command.input)
        except ValueError:
            return False
        self._ledger = self._ledger.sent(command.input.key)
        try:
            self._send_prompt(transport, turn, command.input, blocks)
        except (TransportClosedError, OSError) as exc:
            self._retire_transport(transport, exc)
        else:
            await self._flush_prompt(transport)
        return True

    async def deliver_with_opening(
        self, inputs: Sequence[HarnessInput], prepare: InputPreparation | None = None
    ) -> None:
        batch = validated_batch(inputs)
        for entry in batch:
            self._ledger = self._ledger.sent(entry.key)
        try:
            await self._deliver_batch(batch, prepare)
        except SessionClosedError as exc:
            unsent = frozenset(entry.key for entry in batch if unwritten(self._ledger, entry.key))
            if not unsent:
                raise
            for key in unsent:
                self._apply(self._ledger.rejected(key, str(exc)))
            raise InputsNotWrittenError(str(exc), unsent) from exc

    async def _deliver_batch(
        self, batch: Sequence[HarnessInput], prepare: InputPreparation | None
    ) -> None:
        for index, entry in enumerate(batch):
            transport = await self._dispatch(entry, prepare)
            if transport is not None:
                await self._flush_prompt(transport)
            if self._closed:
                raise SessionClosedError("session is closed")
            if self._transport_failed and (
                index + 1 < len(batch) or unwritten(self._ledger, entry.key)
            ):
                raise SessionClosedError("agy ACP delivery stopped")

    async def _dispatch(
        self, entry: HarnessInput, prepare: InputPreparation | None
    ) -> AgyTransport | None:
        await self._await_background_reply()
        ticket = self._active
        if ticket is None:
            ticket = self._start_input_turn(entry, prepare=prepare)
            _ = await ticket.interrupt_ready.wait()
            return self._transport if ticket.started_at is not None else None
        turn, transport = self._prompt_turn, self._transport
        if turn is None or transport is None or ticket.interrupt_requested:
            self._apply(self._ledger.rejected(entry.key, "agy is not accepting input"))
            return None
        try:
            prepared = prepare(entry) if prepare is not None else entry
            self._send_prompt(transport, turn, prepared, transport.prompt_input(prepared))
        except ValueError as exc:
            self._apply(self._ledger.rejected(entry.key, str(exc)))
            return None
        except (TransportClosedError, OSError) as exc:
            self._retire_transport(transport, exc)
        return transport

    async def _await_background_reply(self) -> None:
        while not self._closed and self._prompt_turn is None:
            self._background.clear_wait()
            if self._transport is not None:
                self._replay_idle()
            if self._background.reply_deadline() is None:
                break
            await self._background.wait()
            if self._transport_failed:
                raise SessionClosedError("agy ACP session failed during timer wait")
        if self._closed:
            raise SessionClosedError("session is closed")

    async def _flush_prompt(self, transport: AgyTransport) -> None:
        if self._transport is not transport or self._closed:
            return
        try:
            await transport.flush_prompt()
        except (TimeoutError, TransportClosedError, OSError) as exc:
            self._retire_transport(
                transport, RuntimeError(f"agy ACP prompt write failed: {exc or type(exc).__name__}")
            )

    async def _begin(self, ticket: ActiveTurn) -> None:
        transport = None
        try:
            transport = await self._prepare_prompt_transport()
            pid = transport.pid
            self._baseline = self._probe.tool_processes(pid) if pid is not None else {}
            transcript = await asyncio.to_thread(self.transcript)
            self._observe_idle_activity(transcript)
            # An input the CLI cannot take fails here, before the turn holds anything of it.
            entry = ticket.prepare_input()
            blocks = transport.prompt_input(entry)
            turn = PromptTurn(
                ticket,
                len(transcript.rows),
                record_input_links=self.config.require_output_attribution,
            )
            if self._projection is None:
                required = self._resume_projection or self._subagents.has_children(self._session_id)
                self._projection = OutputProjection(turn.transcript_offset, fences_replay=True)
                turn.requires_output_attribution = required or turn.record_input_links
            elif self._resume_projection:
                self._projection.fences_replay = True
            self._resume_projection = False
            self._prompt_turn = turn
            ticket.started_at = self._monotonic()
            self._send_prompt(transport, turn, entry, blocks, starts_turn=True)
        except Exception as exc:
            if self._active is ticket:
                if transport is not None and self._prompt_turn is not None:
                    self._retire_transport(transport, exc)
                else:
                    msg = f"agy ACP turn could not start: {exc}"
                    self._apply(self._ledger.rejected(ticket.input_key, msg))
                    self._fail_turn(ticket, exc)
        finally:
            ticket.interrupt_ready.set()

    async def _prepare_prompt_transport(self) -> AgyTransport:
        await self._await_background_reply()
        if (
            self._transport is not None
            and self._projection is not None
            and self._projection.has_undrained_native
            and not self._background.has_pending_schedules()
        ):
            self._retire_transport(self._transport)
        if self._transport is not None:
            return self._transport
        await self._await_retirement()
        return await self._open_transport(self._session_id)

    def _send_prompt(
        self,
        transport: AgyTransport,
        turn: PromptTurn,
        entry: HarnessInput,
        blocks: list[dict[str, object]],
        *,
        starts_turn: bool = False,
    ) -> None:
        if not starts_turn:
            self._background.release_silence_floor(turn.ticket.turn_id)
        request = transport.acp.next_request_id()
        turn.prior_timers[entry.key] = self._background.timer_ids
        turn.register_request(
            request, entry.key, accepted_input_watermark=entry.accepted_input_watermark
        )
        if self._projection is not None:
            self._projection.keys.append(entry.key)

        def writing() -> None:
            log_prompt(self._home, self._session_id, entry.key, blocks)
            self._ledger = self._ledger.scoped(entry.key, turn.ticket.turn_id)

        transport.acp.prompt(request, blocks, before_write=writing)
        if starts_turn:
            self._emit(
                TurnStarted(turn.ticket.turn_id, TurnOrigin.INPUT, (entry.key,), self.generation)
            )
        self._apply(self._ledger.received(entry.key, AckSignal.WEAK))

    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        ticket = await self._interrupt_target(turn_id)
        transport, turn = self._transport, self._prompt_turn
        pid = transport.pid if transport is not None else None
        if ticket is None or turn is None or transport is None or pid is None:
            cli_alive = transport.alive if transport else None
            return unobserved_cancel(turn_id=turn_id, cli_pid=pid, cli_alive=cli_alive)
        observed = self._probe.tool_processes(pid)
        spawned = spawned_since(observed, self._baseline)
        started = self._monotonic()
        try:
            transport.cancel()
            async with asyncio.timeout(self.config.cancel_settle_seconds):
                _ = await turn.finished.wait()
        except (TimeoutError, OSError, TransportClosedError) as exc:
            self._retire_transport(
                transport, RuntimeError(f"agy ACP cancel unconfirmed: {exc or type(exc).__name__}")
            )
        interrupt_ms = (self._monotonic() - started) * 1000
        if not turn.interrupted:
            await self._await_retirement()
            return unobserved_cancel(
                turn_id=ticket.turn_id,
                cli_pid=pid,
                cli_alive=transport.alive,
                interrupt_ms=interrupt_ms,
            )
        return await transport.report_cancel(
            self._probe,
            observed,
            spawned,
            turn_id=ticket.turn_id,
            interrupt_ms=interrupt_ms,
            pid=pid,
        )

    async def _read_loop(self, transport: AgyTransport, generation: int) -> None:
        try:
            async for payload in transport.events():
                if self._transport is transport and self._ledger.accepts(generation):
                    self._handle(transport, payload)
            error: BaseException = await transport.stream_end()
        except Exception as exc:
            error = exc
        self._retire_transport(transport, error)

    def _retire_transport(
        self, transport: AgyTransport, error: BaseException | None = None
    ) -> None:
        if self._transport is not transport or self._closed:
            return
        failure = None if error is None else transport.stream_error(error)
        self._fail_compact(
            f"agy ACP transport exited during compaction: {failure or 'stream ended'}"
        )
        self._transport = None
        self._transport_failed, self._recycle_when_idle = error is not None, False
        self.on_change()
        self._background.retire()
        self._tools.clear()
        self._subagents.defer_replies(self._projection if error is None else None, self._session_id)
        self._projection = None
        self._subagents.reset_transcript()
        self._idle_replies = IdleReplies(0, self.config.max_buffered_events)
        self._retirement = self._spawn(self._close_retired(transport, broken=error is not None))
        if failure is not None:
            self._emit(transport.stream_failure(failure, generation=self.generation))
            self._fail_prompt_turn(failure)

    async def _close_retired(self, transport: AgyTransport, *, broken: bool) -> None:
        try:
            await self._close_transport(transport, broken=broken)
        except (RuntimeError, OSError, TimeoutError) as exc:
            if broken:
                self._emit(SessionFailed(error=str(exc)))

    async def _await_retirement(self) -> None:
        """Return once no process of an earlier transport is left; close it again if that failed."""
        if self._retirement is not None:
            _ = await asyncio.wait((self._retirement,))
        if self._unclosed is not None:
            await self._close_transport(self._unclosed, broken=True)

    def transcript(self) -> TranscriptSnapshot:
        return self._subagents.read_transcript(self._session_id)

    async def _watch(self, transport: AgyTransport, generation: int) -> None:
        while self._transport is transport and self._ledger.accepts(generation):
            await self._clock.asleep(TRANSCRIPT_POLL_SECONDS)
            if self._transport is not transport or not await transport.acp.watch_stdout():
                return
            transport.observe_children()
            latest_transcript: TranscriptSnapshot | None = None
            if self._session_id is not None:
                latest_transcript = await asyncio.to_thread(
                    self._subagents.read_transcript, self._session_id
                )
                if self._transport is not transport or not self._ledger.accepts(generation):
                    return
                self._observe_compaction(latest_transcript)
            if self._prompt_turn is None:
                self._observe_idle_transcript(latest_transcript)
            self._watch_output()
            self._watch_parent_tick(transport, latest_transcript)

    def _observe_idle_transcript(self, latest_transcript: TranscriptSnapshot | None) -> None:
        if latest_transcript is not None and not (
            self._idle_replies.activity_offset is not None
            and latest_transcript.file_id == self._idle_replies._activity_file_id
            and len(latest_transcript.rows) < self._idle_replies.activity_offset
        ):
            self._observe_idle_activity(latest_transcript)

    def _watch_parent_tick(
        self, transport: AgyTransport, latest_transcript: TranscriptSnapshot | None
    ) -> None:
        turn = self._prompt_turn
        if turn is None:
            return
        unacked = any(self._ledger.phase(key) is InputPhase.RECEIVED for key in turn.keys)
        changed = self._subagents.changed_parent(
            self._session_id,
            turn,
            retry=unacked or self._background.has_unbound_timer,
        )
        if changed is not None:
            self._release_record(turn, changed)
        self._observe_parent_activity(turn, changed.rows if changed else None)
        self._maybe_detach_schedule_turn(transport, turn, changed or latest_transcript)

    # meiva:note
    # On agy 1.6.4, an armed `schedule(DurationSeconds=...)` step stays RUNNING and keeps
    # `session/prompt` open even after the planner reply completes and `GetCascadeTrajectory`
    # reports CASCADE_RUN_STATUS_IDLE. Verify both transcript and live trajectory before
    # releasing the foreground turn into `BackgroundKind.SCHEDULE` without sending
    # `session/cancel` (which kills the timer on agy 1.6.4).
    # meiva:link base/lm/harness/antigravity/docs/antigravity.md
    def _turn_ready_to_detach(self, turn: PromptTurn) -> bool:
        return (
            self._prompt_turn is turn
            and turn.stop_reason is None
            and not turn.ticket.interrupt_requested
            and bool(turn.requests)
            and bool(turn.keys)
            and not self._closed
            and not self._background.has_unbound_timer
        )

    def _only_bound_schedule_tools_open(self) -> frozenset[str] | None:
        timer_tool_ids = self._background.open_timer_tool_ids
        timer_task_ids = self._background.open_timer_task_ids
        open_calls = self._tools.calls
        if not timer_tool_ids or not timer_task_ids or not open_calls:
            return None
        if any(
            call.use.name != SCHEDULE_TOOL or tool_id not in timer_tool_ids
            for tool_id, call in open_calls.items()
        ):
            return None
        return timer_task_ids

    @staticmethod
    def _transcript_ends_answered(turn: PromptTurn, transcript: TranscriptSnapshot) -> bool:
        rows = transcript.rows
        if (
            not rows
            or rows[-1].get("type") != "PLANNER_RESPONSE"
            or rows[-1].get("status") != "DONE"
            or rows[-1].get("tool_calls")
        ):
            return False
        return (
            turn.keys[-1] in received_keys(rows[turn.transcript_offset :], turn.keys)
            and turn.unanswered_from(transcript) is None
        )

    def _schedule_detach_candidate(
        self, turn: PromptTurn, transcript: TranscriptSnapshot
    ) -> tuple[int, frozenset[int]] | None:
        if not self._turn_ready_to_detach(turn):
            return None
        timer_task_ids = self._only_bound_schedule_tools_open()
        if timer_task_ids is None or not self._transcript_ends_answered(turn, transcript):
            return None
        rows = transcript.rows
        last_step = rows[-1].get("step_index")
        if type(last_step) is not int:
            return None
        schedule_steps = frozenset(
            step_index
            for task_id, step_index, _, _ in parent_schedule_tasks(rows)
            if task_id in timer_task_ids
        )
        return (last_step, schedule_steps) if schedule_steps else None

    def _maybe_detach_schedule_turn(
        self,
        transport: AgyTransport,
        turn: PromptTurn,
        transcript: TranscriptSnapshot | None,
    ) -> None:
        if (
            (self._detach_task is not None and not self._detach_task.done())
            or not self._background.has_open_timer
            or self._background.has_unbound_timer
            or not self._turn_ready_to_detach(turn)
            or self._only_bound_schedule_tools_open() is None
            or transcript is None
        ):
            return
        candidate = self._schedule_detach_candidate(turn, transcript)
        if candidate is None:
            return
        expected_last_step, schedule_steps = candidate
        request = turn.latest
        check = self._check_schedule_detach(
            transport, turn, request, expected_last_step, schedule_steps
        )
        self._detach_task = self._spawn(self._attend(transport, check))

    async def _check_schedule_detach(
        self,
        transport: AgyTransport,
        turn: PromptTurn,
        request: int,
        expected_last_step: int,
        schedule_steps: frozenset[int],
    ) -> None:
        try:
            trajectory = await transport.trajectory()
        except (OSError, RuntimeError, ValueError) as exc:
            if self._detach_warned_turn != turn.ticket.turn_id:
                self._detach_warned_turn = turn.ticket.turn_id
                logger.warning(
                    "Could not verify agy trajectory before detaching schedule timer: {}", exc
                )
            return
        if not _trajectory_allows_schedule_detach(
            trajectory, expected_last_step=expected_last_step, schedule_steps=schedule_steps
        ):
            return
        transcript = await asyncio.to_thread(self.transcript)
        if (
            self._transport is not transport
            or self._prompt_turn is not turn
            or turn.latest != request
        ):
            return
        if self._schedule_detach_candidate(turn, transcript) != (
            expected_last_step,
            schedule_steps,
        ):
            return
        self._release_record(turn, transcript)
        projection = self._projection
        if projection is not None and projection.pending:
            return
        if projection is None:
            self._finish_turn(turn, "end_turn", transcript)
            return
        turn.record_stop("end_turn")
        self._replay(turn, projection, transcript)

    def _watch_output(self) -> None:
        projection, turn = self._projection, self._prompt_turn
        now = self._clock.now().timestamp()
        deadline = self._background.reply_deadline()
        if turn is None:
            self._replay_idle()
        elif projection is not None and (
            projection.pending or turn.stop_reason or (deadline is not None and deadline <= now)
        ):
            self._replay(turn, projection, self.transcript(), allow_unbound=True)
            turn = self._prompt_turn
        if self._background.tick(foreground_active=turn is not None):
            self._recycle_when_idle = True
            self._recycle_idle_peer()

    def background_work(self) -> BackgroundWork:
        return BackgroundWork() if self._closed else BackgroundWork(self._background.pending())

    def _live_transport(self) -> AgyTransport | None:
        t = self._transport
        return t if t is not None and t.alive and self._session_id and not self._closed else None

    def silence_floor_monotonic(self, turn_ids: Collection[str]) -> float | None:
        return None if self._closed else self._background.silence_floor_monotonic(turn_ids)


__all__ = ["EVENT_STREAM_END", "ActiveTurn", "AgySession", "CancelReport", "SessionClosedError"]
