from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.acp import prompt_blocks
from base.lm.harness.antigravity.background import BackgroundState
from base.lm.harness.antigravity.background.tracker import BackgroundTracker
from base.lm.harness.antigravity.config import AntigravityConfig
from base.lm.harness.antigravity.foreground import (
    OpenPrompt,
    PromptTurn,
    confirm_background_wait,
    observe_foreground_stall,
    unwritten,
)
from base.lm.harness.antigravity.mapping import NativeReply, OutputProjection, ToolUpdates
from base.lm.harness.antigravity.reconciliation.opening import AgyOpening, SessionCleanup
from base.lm.harness.antigravity.reconciliation.queue_files import agy_home, reconcile_acp_inputs
from base.lm.harness.antigravity.subagent_files import IdleReplies, SubagentReader
from base.lm.harness.antigravity.timing_refresh import TimingRefresh, fetch_descendants
from base.lm.harness.antigravity.transcript.input_store import (
    drop_input,
    log_prompt,
    observe_inputs,
)
from base.lm.harness.antigravity.transcript.snapshot import PrefixReader, TranscriptSnapshot
from base.lm.harness.antigravity.transport import AgyTransport, TransportClosedError
from base.lm.harness.base_session import (
    EVENT_STREAM_END,
    ActiveTurn,
    BaseHarnessSession,
    SessionBinding,
    SessionClock,
)
from base.lm.harness.cancel import CancelReport, spawned_since, unobserved_cancel
from base.lm.harness.delivery import (
    HarnessInput,
    InputPhase,
    InputPreparation,
    Reconciliation,
    validated_batch,
)
from base.lm.harness.engine import ForegroundStallProof
from base.lm.harness.events import (
    AckSignal,
    AssistantText,
    BridgeEvent,
    InterruptConfirmed,
    SessionFailed,
    SessionStarted,
    ToolResult,
    ToolUse,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.process import ChildProbe
from base.lm.harness.session import (
    BackgroundWork,
    InputsNotWrittenError,
    SessionClosedError,
    SessionTotals,
)
from base.lm.harness.session.acp.frames import session_update
from base.lm.harness.session.transcript.record_file import RecordPrefix

TRANSCRIPT_POLL_SECONDS = 0.5
TIMING_REFRESH_MIN_INTERVAL_SECONDS = 1.0


class AgySession(BaseHarnessSession[AntigravityConfig]):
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
        timing_refresh_interval: float = TIMING_REFRESH_MIN_INTERVAL_SECONDS,
        count_prefix: PrefixReader = TranscriptSnapshot.count_prefix,
    ) -> None:
        super().__init__(
            config, binding=binding, probe=probe, totals=SessionTotals(cost_usd=None), clock=clock
        )
        self._environ = dict(environ) if environ else None
        has_home = home is not None or bool(environ and environ.get("HOME"))
        self._home = agy_home(home, environ) if has_home else None
        self._opening = AgyOpening(transport_factory, self._home, count_prefix)
        self._closing = SessionCleanup()
        self._transport: AgyTransport | None = None
        self._transport_failed = self._recycle_when_idle = self._resume_projection = False
        self._retirement: asyncio.Task[None] | None = None
        self._retirement_error: Exception | None = None
        self._prompt_turn: PromptTurn | None = None
        self._projection: OutputProjection | None = None
        self._tools, self._adopted = ToolUpdates(), set[str]()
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
            invalidate_wait=self._invalidate_background_wait,
            child_label=lambda cid: self._subagents.child_label(self._session_id, cid),
            spawn=self._spawn,
            fetch_descendants=lambda fresh: fetch_descendants(
                self._live_transport,
                max_age=config.subagent_descendant_refresh_seconds,
                force_fresh=fresh,
            ),
            descendant_refresh_interval=config.subagent_descendant_refresh_seconds,
        )
        self._timing_refresh = TimingRefresh(
            clock, self._spawn, agent_id=self.agent_id, interval=timing_refresh_interval
        )

    def _read_records(
        self, session_id: str, keys: Sequence[str]
    ) -> dict[str, Reconciliation] | None:
        return reconcile_acp_inputs(agy_home(self._home, self._environ), session_id, keys)

    def _emit(self, event: BridgeEvent) -> None:
        if isinstance(event, AssistantText):
            event = replace(event, generation=self.generation)
            if self._prompt_turn is not None and event.turn_id == self._prompt_turn.ticket.turn_id:
                self._background.on_assistant_text(event.turn_id)
        super()._emit(event)
        drop_input(self._home, self._session_id, event)

    def adopt(self, keys: Sequence[str]) -> None:
        super().adopt(keys)
        self._adopted.update(keys)

    async def start(self, *, resume: str | None = None) -> None:
        if self._session_id is not None or self._opening.active:
            raise RuntimeError("session already started")
        if self._closed:
            raise SessionClosedError("session is closed")
        resume = await self._resolve_resume(resume)
        await self._enter_tasks()
        try:
            _ = await self._open_transport(resume)
        except BaseException:
            if not self._closed:
                await self._close_tasks()
            raise

    async def _open_transport(self, resume: str | None) -> AgyTransport:
        if self._closed:
            raise SessionClosedError("session is closed")
        generation = self._begin_generation()
        self._resume_projection = resume is not None
        return await self._opening.run(
            resume,
            agent_id=self.agent_id,
            current=lambda: not self._closed and generation == self.generation,
            install=partial(self._install_transport, generation),
            retire=partial(self._close_transport, broken=True),
        )

    async def _install_transport(
        self, generation: int, transport: AgyTransport, session_id: str, prefix: RecordPrefix | None
    ) -> None:
        if self.config.require_output_attribution and self._resume_projection and prefix is None:
            raise RuntimeError("Antigravity cannot verify the resumed provider record prefix")
        self._transport_failed, self._retirement, self._session_id = False, None, session_id
        self._idle_replies = IdleReplies(0, self.config.max_buffered_events, startup_prefix=prefix)
        self._model = self.config.model
        self._emit(SessionStarted(session_id, self.config.model, str(self.config.cwd)))
        await self._bind()
        self._transport = transport
        for frame in transport.acp.buffered_events():
            self._handle(transport, frame)
        self._reader = self._spawn(self._read_loop(transport, generation))
        _ = self._spawn(self._watch(transport, generation))

    async def close(self, *, reason: str = "closed") -> None:
        self._closed = True
        await self._closing.run(partial(self._close, reason))

    async def _close(self, reason: str) -> None:
        self._timing_refresh.cancel()
        self._background.cancel_refresh()
        self._subagents.reset_transcript()
        if self._prompt_turn is not None:
            self._prompt_turn.finished.set()
        if (ticket := self._active) is not None:
            if ticket.started_at is None:
                self._apply(self._ledger.rejected(ticket.input_key, reason))
            ticket.interrupt_ready.set()
        self._background.signal()
        transport = self._transport
        self._active = self._prompt_turn = self._transport = None
        try:
            await self._opening.close()
            await self._await_retirement()
            if transport is not None and self._retirement is None:
                await self._close_transport(transport)
        finally:
            await self._close_tasks()
            self._finish_close(reason)

    async def _close_transport(self, transport: AgyTransport, *, broken: bool = False) -> None:
        try:
            await transport.close(broken=broken, agent_id=self.agent_id)
        finally:
            self._exit_code, self._close_isolated = transport.returncode, transport.close_isolated

    def transport_exit_unconfirmed(self) -> bool:
        return self._transport_failed or (self._transport is not None and not self._transport.alive)

    @property
    def cli_pid(self) -> int | None:
        return self._transport.pid if self._transport is not None else None

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        await self.deliver_with_opening(inputs)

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

    async def reconcile(self, keys: Sequence[str]) -> dict[str, Reconciliation]:
        contextual = set(keys).intersection(self._ledger.keys_in(InputPhase.IN_CONTEXT))
        known = dict.fromkeys(contextual, Reconciliation.IN_CONTEXT)
        unknown = [key for key in keys if key not in known and not unwritten(self._ledger, key)]
        persisted = await super().reconcile(unknown) if unknown else {}
        return {**dict.fromkeys(keys, Reconciliation.NOT_FOUND), **persisted, **known}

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
            self._send_prompt(transport, turn, prepare(entry) if prepare is not None else entry)
        except (TransportClosedError, OSError) as exc:
            self._retire_transport(transport, exc)
        return transport

    async def _await_background_reply(self) -> None:
        while not self._closed and self._prompt_turn is None:
            self._background.clear_wait()
            if self._transport is not None:
                self._replay_idle()
            draining = bool(self._projection and self._projection.has_undrained_native)
            if not self._background.blocks_prompt(draining_echo=draining):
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
            await self._await_background_reply()
            if self._transport and self._projection and self._projection.has_undrained_native:
                self._retire_transport(self._transport)
            transport = self._transport
            if transport is None:
                await self._await_retirement()
                transport = await self._open_transport(self._session_id)
            pid = transport.pid
            self._baseline = self._probe.tool_processes(pid) if pid is not None else {}
            transcript = await asyncio.to_thread(self._transcript)
            turn = PromptTurn(
                ticket,
                len(transcript.rows),
                capture_record_projection=self.config.require_output_attribution,
            )
            if self._projection is None:
                required = self._resume_projection or self._subagents.has_children(self._session_id)
                self._projection = OutputProjection(turn.transcript_offset, fences_replay=True)
                turn.requires_output_attribution = required or turn.capture_record_projection
            elif self._resume_projection:
                self._projection.fences_replay = True
            self._resume_projection = False
            self._prompt_turn = turn
            ticket.started_at = self._monotonic()
            self._send_prompt(transport, turn, ticket.prepare_input(), starts_turn=True)
        except (OSError, RuntimeError, TimeoutError) as exc:
            if self._active is ticket:
                if transport is not None and self._prompt_turn is not None:
                    self._retire_transport(transport, exc)
                else:
                    msg = f"agy ACP startup failed: {exc}"
                    self._apply(self._ledger.rejected(ticket.input_key, msg))
                    self._fail_turn(ticket, exc)
        finally:
            ticket.interrupt_ready.set()

    def _send_prompt(
        self,
        transport: AgyTransport,
        turn: PromptTurn,
        entry: HarnessInput,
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
        blocks = prompt_blocks(transport.prompt_input(entry))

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
            turn = self._prompt_turn
            parked = turn.ticket.turn_id if turn and turn.open_for_wait_probe else None
            error: BaseException = await transport.stream_end(parked_turn_id=parked)
        except Exception as exc:
            error = exc
        self._retire_transport(transport, error)

    def _retire_transport(
        self, transport: AgyTransport, error: BaseException | None = None
    ) -> None:
        if self._transport is not transport or self._closed:
            return
        self._transport = None
        self._transport_failed, self._recycle_when_idle = error is not None, False
        self._timing_refresh.cancel()
        self._background.retire()
        self._tools.clear()
        self._subagents.defer_replies(self._projection if error is None else None, self._session_id)
        self._projection = None
        self._subagents.reset_transcript()
        self._idle_replies = IdleReplies(0, self.config.max_buffered_events)
        if error is not None:
            self._emit(transport.stream_failure(error, generation=self.generation))
            self._fail_prompt_turn(error)
        self._retirement = self._spawn(self._close_retired(transport, broken=error is not None))

    async def _close_retired(self, transport: AgyTransport, *, broken: bool) -> None:
        try:
            await self._close_transport(transport, broken=broken)
        except (RuntimeError, OSError, TimeoutError) as exc:
            self._retirement_error = exc
            if broken:
                self._emit(SessionFailed(error=str(exc)))

    async def _await_retirement(self) -> None:
        if self._retirement is not None:
            await asyncio.shield(self._retirement)
        if self._retirement_error is not None:
            raise self._retirement_error

    def _handle(self, transport: AgyTransport, payload: dict[str, object]) -> None:
        method = payload.get("method")
        request = payload.get("id")
        params = payload.get("params")
        if method is None and type(request) is int:
            self._handle_result(request, payload)
        elif method == "session/update" and is_object_dict(params):
            if (update := session_update(payload, self._session_id)) is not None:
                self._handle_update(update)
        elif isinstance(request, (int, str)):
            if method != "session/request_permission" or not is_object_dict(params):
                transport.acp.respond_error(request)
                return
            if (ticket := self._active) is not None and params.get("sessionId") == self._session_id:
                if transport.grant_scoped_permission(request, params):
                    return
                call = params.get("toolCall")
                title = call.get("title") if is_object_dict(call) else None
                ticket.denials.append(title if isinstance(title, str) else "tool permission")
            transport.reject_permission(request, params)

    def _handle_update(self, update: dict[str, object]) -> None:
        turn = self._prompt_turn
        self._invalidate_background_wait()
        match update.get("sessionUpdate"):
            case "user_message_chunk" if turn is not None:
                self._observe_transcript_inputs(turn, self._transcript())
            case "usage_update":
                self.request_timing_refresh()
                if turn is None:
                    self._replay_idle()
                elif (projection := self._projection) is not None:
                    allow_unbound = turn.open_for_wait_probe
                    self._replay(turn, projection, self._transcript(), allow_unbound=allow_unbound)
            case "agent_message_chunk" | "agent_thought_chunk" | "tool_call" | "tool_call_update":
                self._queue_output(update)
            case _:
                pass

    def _queue_output(self, update: dict[str, object]) -> None:
        kind = update.get("sessionUpdate")
        turn, projection = self._prompt_turn, self._projection
        tool_id = update.get("toolCallId")
        if isinstance(tool_id, str) and tool_id in self._tools:
            self._tool_update(turn, update)
        elif turn is None:
            self._idle_replies.note_frame(update)
        elif projection and (kind != "tool_call_update" or projection.expects_tool(tool_id)):
            projection.pending.append(update)
            if kind == "tool_call" and not turn.requires_output_attribution:
                self._replay(turn, projection, self._transcript())
                for frame in turn.unbound_frames(projection):
                    self._tool_update(turn, frame)

    def _replay(
        self,
        turn: PromptTurn,
        projection: OutputProjection,
        transcript: TranscriptSnapshot,
        *,
        allow_unbound: bool = False,
    ) -> None:
        for frame, finished, block, foreground_record, input_key in turn.projected_frames(
            projection, transcript
        ):
            for event in turn.project_output(
                frame,
                partial(self._tool_update, turn, input_key=input_key),
                finished=finished,
                block=block,
                foreground_record=foreground_record,
            ):
                self._emit(event)
        for event in turn.settle_streamed_text(projection, transcript):
            self._emit(event)
        for reply in projection.background_replies(transcript, self._session_id, self._subagents):
            self._finish_background_reply(reply)
        reason = turn.settle_projection(
            projection, transcript.rows, self._monotonic, at_poll=allow_unbound
        )
        if reason:
            for event in turn.restore_verified_text(projection, transcript):
                self._emit(event)
        if allow_unbound and not turn.requires_output_attribution:
            for frame in turn.unbound_frames(projection, include_text=True):
                for event in turn.project_output(frame, partial(self._tool_update, turn)):
                    self._emit(event)
        if reason:
            self._finish_turn(turn, reason, transcript)

    def _finish_background_reply(self, reply: NativeReply) -> None:
        begun, text, completed = reply.events(
            self._mint_turn_id(), self._session_id, self.generation
        )
        self._totals = self._totals.with_turn(
            completed.usage, measured=not completed.usage_uncertain
        )
        for event in (begun, text, completed):
            self._emit(event)
        self._background.observe_notice(
            reply.notice.sender,
            reply.notice.prompt,
            row_index=reply.notice_row,
            timer_prompt=reply.timer_prompt,
        )

    def _tool_update(
        self,
        turn: PromptTurn | None,
        update: dict[str, object],
        block: str | None = None,
        input_key: str | None = None,
    ) -> None:
        turn_id = turn.ticket.turn_id if turn else None
        for event in self._tools.update(update, turn_id, block=block, input_key=input_key):
            if isinstance(event, ToolUse) and turn is not None:
                self._flush_text(turn)
            self._emit(event)
            self._background.observe_tool(event)

    def _flush_text(self, turn: PromptTurn) -> None:
        for event in turn.flush_text():
            self._emit(event)

    def _replay_idle(self) -> None:
        if result := self._subagents.replay_idle(
            self._idle_replies, self._projection, self._session_id
        ):
            projection, replies, needed = result
            for reply in replies:
                self._finish_background_reply(reply)
            self._projection = projection if needed or self._background.has_detached else None
            self._background.signal()

    def _handle_result(self, request: int, response: dict[str, object]) -> None:
        turn = self._prompt_turn
        if turn is None or request not in turn.requests:
            return
        if latest := request == turn.latest:
            self._invalidate_background_wait()
        key = turn.requests.pop(request)
        reason, error = turn.prompt_stop(request, response)
        if reason is not None and reason != "cancelled":
            self._ack_input(turn, key)
        transcript = self._transcript()
        self._observe_transcript_inputs(turn, transcript)
        if quota := turn.quota_fault(request, error, transcript, self._clock.now()):
            self._fail_prompt_turn(quota)
            return
        if reason is None:
            self._apply(self._ledger.lost(key))
            if latest and turn.requests:
                turn.latest = max(turn.requests)
            elif latest:
                self._fail_prompt_turn(RuntimeError(f"agy ACP prompt failed: {error!r}"))
            return
        if latest:
            projection = self._projection
            if projection is None or not turn.needs_output_proof(projection, reason):
                self._finish_turn(turn, reason, transcript)
                return
            turn.record_stop(reason, projection)
            turn.stop_deadline = self._monotonic() + self.config.background_reply_seconds
            self._replay(turn, projection, transcript)

    def _observe_transcript_inputs(self, turn: PromptTurn, transcript: TranscriptSnapshot) -> None:
        for key in observe_inputs(transcript.rows, transcript.fresh, (*turn.keys, *self._adopted)):
            self._ack_input(turn, key)

    def _ack_input(self, turn: PromptTurn, key: str) -> None:
        if self._ledger.phase(key) is InputPhase.IN_CONTEXT:
            return
        self._apply(self._ledger.in_context(key, turn.ticket.turn_id))
        self._adopted.discard(key)
        self._background.on_input(
            turn.ticket.turn_id,
            prior_timers=turn.prior_timers.pop(key, frozenset[str]()),
        )

    def _finish_turn(self, turn: PromptTurn, reason: str, transcript: TranscriptSnapshot) -> None:
        ticket, rows = turn.ticket, transcript.rows
        self._flush_text(turn)
        self._observe_parent_activity(turn, rows)
        self._apply(self._ledger.lose_unsettled(ticket.turn_id))
        completion = turn.complete(
            transcript, reason, self._session_id, self._monotonic(), self.generation
        )
        self._totals = self._totals.with_turn(
            completion.usage, measured=not completion.usage_uncertain
        )
        turn.interrupted = completion.interrupted
        if turn.interrupted:
            for result in self._tools.cancel(ticket.turn_id):
                self._emit(result)
                self._background.observe_tool(result)
        self._emit(completion)
        if turn.interrupted:
            self._emit(InterruptConfirmed(ticket.turn_id, self.generation))
        self.request_timing_refresh()
        self._background.finish_turn(ticket.turn_id, cancelled=turn.interrupted)
        self._prompt_turn = None
        self._idle_replies = IdleReplies(len(rows), self.config.max_buffered_events)
        if self._projection is not None:
            turn.close_projection(self._projection, rows)
        elif self._background.has_detached:
            self._projection = OutputProjection(len(rows), fences_replay=True)
        self._complete(ticket)
        turn.finished.set()
        self._recycle_idle_peer()

    def _fail_prompt_turn(self, exc: BaseException) -> None:
        turn, self._prompt_turn = self._prompt_turn, None
        if turn is not None:
            turn.finished.set()
        self._fail_active(exc)
        self._recycle_idle_peer()

    def _recycle_idle_peer(self) -> None:
        transport = self._transport
        if self._recycle_when_idle and self._prompt_turn is None and transport is not None:
            self._retire_transport(transport)

    def _transcript(self) -> TranscriptSnapshot:
        return self._subagents.read_transcript(self._session_id)

    async def _watch(self, transport: AgyTransport, generation: int) -> None:
        while self._transport is transport and self._ledger.accepts(generation):
            await self._clock.asleep(TRANSCRIPT_POLL_SECONDS)
            if self._transport is not transport or not await transport.acp.watch_stdout():
                return
            transport.observe_children()
            if self._session_id is not None:
                _ = await asyncio.to_thread(self._subagents.read_transcript, self._session_id)
                if self._transport is not transport or not self._ledger.accepts(generation):
                    return
            self._watch_output()
            turn = self._prompt_turn
            if turn is not None:
                unacked = any(self._ledger.phase(key) is InputPhase.RECEIVED for key in turn.keys)
                transcript = self._subagents.changed_parent(self._session_id, turn, retry=unacked)
                if transcript is not None:
                    self._observe_transcript_inputs(turn, transcript)
                self._observe_parent_activity(turn, transcript.rows if transcript else None)
            if self._adopted and self._transport is transport:
                await self._ack_adopted(transport)

    def _watch_output(self) -> None:
        projection, turn = self._projection, self._prompt_turn
        now = self._clock.now().timestamp()
        deadline = self._background.reply_deadline()
        if turn is None:
            self._replay_idle()
        elif projection is not None and (
            projection.pending or turn.stop_reason or (deadline is not None and deadline <= now)
        ):
            self._replay(turn, projection, self._transcript(), allow_unbound=True)
            turn = self._prompt_turn
        if self._background.tick(foreground_active=turn is not None):
            self._recycle_when_idle = True
            self._recycle_idle_peer()

    async def _ack_adopted(self, transport: AgyTransport) -> None:
        try:
            trajectory = await transport.trajectory(conversation_id=self._session_id)
        except (OSError, RuntimeError):
            return
        keys = self._adopted.intersection(trajectory.client_message_ids())
        if self._live_transport() is not transport or not keys:
            return
        turn = self._active
        turn_id = turn.turn_id if turn is not None else self._mint_turn_id()
        for key in keys:
            self._apply(self._ledger.in_context(key, turn_id))
        self._adopted.difference_update(keys)

    def _observe_parent_activity(
        self, turn: PromptTurn, rows: list[dict[str, object]] | None
    ) -> None:
        resolved = self._subagents.observe_parent(
            turn,
            rows,
            self._session_id,
            self._emit_parent_tool,
            limit=self.config.max_buffered_events,
            on_command=self._background.observe_launched_command,
            on_command_done=self._background.observe_completed_command,
        )
        for row_index, notice in resolved:
            self._background.on_wakeup(turn.ticket.turn_id)
            self._background.observe_notice(notice.sender, notice.prompt, row_index=row_index)

    def _emit_parent_tool(self, event: BridgeEvent) -> None:
        self._emit(event)
        if isinstance(event, ToolUse | ToolResult):
            self._background.observe_tool(event, include_schedules=False)

    def _track_schedule(self, event: ToolUse | ToolResult) -> None:
        self._background.observe_tool(event)

    def background_work(self) -> BackgroundWork:
        return BackgroundWork() if self._closed else BackgroundWork(self._background.pending())

    def _live_transport(self) -> AgyTransport | None:
        t = self._transport
        return t if t is not None and t.alive and self._session_id and not self._closed else None

    def silence_floor_monotonic(self, turn_ids: Collection[str]) -> float | None:
        return None if self._closed else self._background.silence_floor_monotonic(turn_ids)

    def _invalidate_background_wait(self) -> None:
        if (transport := self._transport) is not None:
            transport.invalidate_background_wait()

    async def foreground_idle(self, turn_ids: Collection[str]) -> bool:
        return await self.foreground_stall_proof(turn_ids) is not None

    async def foreground_stall_proof(
        self, turn_ids: Collection[str], *, accepted_input_watermark: int | None = None
    ) -> ForegroundStallProof | None:
        return await observe_foreground_stall(
            self._open_prompt, turn_ids, self.generation, accepted_input_watermark
        )

    async def waiting_on_background(self, turn_ids: Collection[str]) -> bool:
        return await confirm_background_wait(
            self._open_prompt, turn_ids, self._background.confirmed_wait_until
        )

    def _open_prompt(self) -> OpenPrompt:
        return self._live_transport(), self._prompt_turn

    def request_timing_refresh(self) -> None:
        transport = self._live_transport()
        if transport is not None:
            self._timing_refresh.request(transport, lambda: self._live_transport() is transport)


__all__ = ["EVENT_STREAM_END", "ActiveTurn", "AgySession", "CancelReport", "SessionClosedError"]
