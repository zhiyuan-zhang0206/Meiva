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
    InterruptConfirmed,
    SessionFailed,
    SessionStarted,
    ToolUse,
    TurnOrigin,
    TurnStarted,
)
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.acp import prompt_blocks
from base.lm.harness.antigravity.background import BackgroundState
from base.lm.harness.antigravity.background.tracker import BackgroundTracker
from base.lm.harness.antigravity.config import AntigravityConfig
from base.lm.harness.antigravity.foreground import PromptTurn, unwritten
from base.lm.harness.antigravity.mapping import (
    NativeReply,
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
from base.lm.harness.antigravity.subagent_files import IdleReplies, SubagentReader
from base.lm.harness.antigravity.transcript.input_store import (
    drop_input,
    log_prompt,
    verified_context_keys,
    verified_received_keys,
)
from base.lm.harness.antigravity.transcript.snapshot import (
    PrefixReader,
    TranscriptSnapshot,
    agy_home,
)
from base.lm.harness.antigravity.transport import (
    AgyTransport,
    TransportClosedError,
    context_usage_from,
)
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
from base.lm.harness.session.acp.frames import session_update
from base.lm.harness.session.transcript.record_file import RecordPrefix
from base.log import logger

TRANSCRIPT_POLL_SECONDS = 0.5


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
        _ = self._spawn(self._watch(transport, generation))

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
        self._ledger = self._ledger.sent(command.input.key)
        try:
            self._send_prompt(transport, turn, command.input)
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
            transcript = await asyncio.to_thread(self.transcript)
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
        blocks = prompt_blocks(
            transport.prompt_input(entry),
            capabilities=transport.prompt_capabilities,
        )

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
        self._fail_compact(f"agy ACP transport exited during compaction: {error or 'stream ended'}")
        self._transport = None
        self._transport_failed, self._recycle_when_idle = error is not None, False
        self.on_change()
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
            if broken:
                self._emit(SessionFailed(error=str(exc)))

    async def _await_retirement(self) -> None:
        """Return once no process of an earlier transport is left; close it again if that failed."""
        if self._retirement is not None:
            _ = await asyncio.wait((self._retirement,))
        if self._unclosed is not None:
            await self._close_transport(self._unclosed, broken=True)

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
        match update.get("sessionUpdate"):
            case "user_message_chunk" if turn is not None:
                self._release_record(turn, self.transcript())
            case "usage_update":
                if (
                    usage := context_usage_from(
                        update, turn_id=turn.ticket.turn_id if turn is not None else None
                    )
                ) is not None:
                    self._emit(replace(usage, generation=self.generation))
                transcript = self.transcript()
                self._observe_compaction(transcript)
                if turn is None:
                    self._replay_idle()
                elif (projection := self._projection) is not None:
                    allow_unbound = turn.accepts_unbound_output
                    self._replay(turn, projection, transcript, allow_unbound=allow_unbound)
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
        else:
            if (
                kind in ("agent_message_chunk", "agent_thought_chunk", "tool_call")
                and not turn.requires_output_attribution
                and any(self._ledger.phase(key) is InputPhase.RECEIVED for key in turn.keys)
            ):
                transcript = self.transcript()
                turn.output_after_input_keys |= verified_received_keys(transcript.rows, turn.keys)
                self._release_record(turn, transcript)
            if projection and (kind != "tool_call_update" or projection.expects_tool(tool_id)):
                projection.pending.append(update)
                if kind == "tool_call" and not turn.requires_output_attribution:
                    self._replay(turn, projection, self.transcript())
                    for frame in turn.unbound_frames(projection):
                        self._tool_update(turn, frame)

    # meiva:note
    # The record holds each input before the output it led to. The host places both where their
    # events arrive, so an input is acknowledged right before the first output recorded after it,
    # and an input that joined a running turn after the output recorded before it.
    # meiva:link base/lm/harness/antigravity/docs/antigravity.md
    def _release_record(self, turn: PromptTurn, transcript: TranscriptSnapshot) -> None:
        self._observe_compaction(transcript)
        transcript.persist_bindings()
        if (projection := self._projection) is not None:
            for output in turn.projected_output(projection, transcript):
                self._ack_recorded_inputs(turn, transcript.rows[: output.record_end])
                for event in turn.project_output(
                    output.frame,
                    partial(self._tool_update, turn, input_key=output.input_key),
                    finished=output.finished,
                    block=output.block,
                    foreground_record=output.foreground_record,
                ):
                    self._emit(event)
            for event in turn.settle_streamed_text(projection, transcript):
                self._emit(event)
            for reply in projection.background_replies(
                transcript, self._session_id, self._subagents
            ):
                self._finish_background_reply(reply)
        self._ack_recorded_inputs(turn, transcript.rows)

    def _replay(
        self,
        turn: PromptTurn,
        projection: OutputProjection,
        transcript: TranscriptSnapshot,
        *,
        allow_unbound: bool = False,
    ) -> None:
        self._release_record(turn, transcript)
        reason = turn.settle_projection(projection, transcript.rows, at_poll=allow_unbound)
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
        self.on_change()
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
            self.on_change()
            self._background.observe_tool(event)

    def _flush_text(self, turn: PromptTurn) -> None:
        for event in turn.flush_text():
            self._emit(event)

    def _handle_result(self, request: int, response: dict[str, object]) -> None:
        if self._handle_compact_result(request, response):
            return
        self._handle_prompt_result(request, response)

    def _handle_prompt_result(self, request: int, response: dict[str, object]) -> None:
        turn = self._prompt_turn
        if turn is None or request not in turn.requests:
            return
        latest = request == turn.latest
        key = turn.requests.pop(request)
        reason, error = turn.prompt_stop(request, response)
        transcript = self.transcript()
        self._release_record(turn, transcript)
        if latest and (transcript_error := turn.transcript_error(transcript)) is not None:
            self._fail_stopped(turn, transcript_error)
            return
        if reason is None:
            if latest and turn.requests:
                turn.latest = max(turn.requests)
            elif latest:
                detail = error.get("message") if is_object_dict(error) else None
                self._fail_stopped(turn, f"Antigravity: {detail or repr(error)}")
            self._apply(self._ledger.lost(key))
            return
        if latest:
            self._stop_prompt(turn, request, reason, transcript)

    def _stop_prompt(
        self, turn: PromptTurn, request: int, reason: str, transcript: TranscriptSnapshot
    ) -> None:
        offset = turn.unanswered_from(transcript) if reason == "end_turn" else None
        if offset is not None and self._transport is not None:
            _ = self._spawn(self._check_stop(self._transport, turn, request, offset))
        else:
            self._settle_stop(turn, reason, transcript)

    # meiva:note
    # agy answers a prompt whose model call failed for good (quota, region, unknown model) with
    # `end_turn`, and leaves the error out of the transcript. Only its own steps tell this from a
    # reply that the transcript does not hold yet.
    # meiva:link base/lm/harness/antigravity/docs/antigravity.md
    async def _check_stop(
        self, transport: AgyTransport, turn: PromptTurn, request: int, step_offset: int
    ) -> None:
        error = None
        try:
            error = await transport.run_error(step_offset=step_offset)
        except (RuntimeError, OSError, ValueError) as exc:
            logger.warning("Could not read why an agy prompt ended: {}", exc)
        if self._prompt_turn is not turn or turn.latest != request:
            return
        if error is not None:
            self._fail_stopped(turn, error)
        else:
            self._settle_stop(turn, "end_turn", self.transcript())

    def _settle_stop(self, turn: PromptTurn, reason: str, transcript: TranscriptSnapshot) -> None:
        projection = self._projection
        if projection is None or not turn.needs_output_proof(projection, reason):
            self._finish_turn(turn, reason, transcript)
            return
        turn.record_stop(reason)
        self._replay(turn, projection, transcript)

    def _ack_recorded_inputs(self, turn: PromptTurn, rows: Sequence[dict[str, object]]) -> None:
        waiting = [k for k in turn.keys if self._ledger.phase(k) is not InputPhase.IN_CONTEXT]
        if not waiting:
            return
        for key in verified_context_keys(
            rows, waiting, model_output_keys=turn.output_after_input_keys
        ):
            self._apply(self._ledger.in_context(key, turn.ticket.turn_id))
            self.on_change()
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
                self.on_change()
                self._background.observe_tool(result)
        self._emit(completion)
        if turn.interrupted:
            self._emit(InterruptConfirmed(ticket.turn_id, self.generation))
        self.on_change()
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

    def _fail_stopped(self, turn: PromptTurn, error: str) -> None:
        # The fault goes before the losses: the host offers a lost input again unless its turn failed.
        self._fail_prompt_turn(RuntimeError(error))
        self._apply(self._ledger.lose_unsettled(turn.ticket.turn_id))

    def _fail_prompt_turn(self, exc: BaseException) -> None:
        turn, self._prompt_turn = self._prompt_turn, None
        if turn is not None:
            turn.finished.set()
            if self._projection is not None:
                # agy also streams an error as reply text; the next turn must not take it.
                turn.close_projection(self._projection, self.transcript().rows)
        self._fail_active(exc)
        self._recycle_idle_peer()

    def _recycle_idle_peer(self) -> None:
        transport = self._transport
        if self._recycle_when_idle and self._prompt_turn is None and transport is not None:
            self._retire_transport(transport)

    def transcript(self) -> TranscriptSnapshot:
        return self._subagents.read_transcript(self._session_id)

    async def _watch(self, transport: AgyTransport, generation: int) -> None:
        while self._transport is transport and self._ledger.accepts(generation):
            await self._clock.asleep(TRANSCRIPT_POLL_SECONDS)
            if self._transport is not transport or not await transport.acp.watch_stdout():
                return
            transport.observe_children()
            if self._session_id is not None:
                transcript = await asyncio.to_thread(
                    self._subagents.read_transcript, self._session_id
                )
                if self._transport is not transport or not self._ledger.accepts(generation):
                    return
                self._observe_compaction(transcript)
            self._watch_output()
            turn = self._prompt_turn
            if turn is not None:
                unacked = any(self._ledger.phase(key) is InputPhase.RECEIVED for key in turn.keys)
                transcript = self._subagents.changed_parent(self._session_id, turn, retry=unacked)
                if transcript is not None:
                    self._release_record(turn, transcript)
                self._observe_parent_activity(turn, transcript.rows if transcript else None)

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
