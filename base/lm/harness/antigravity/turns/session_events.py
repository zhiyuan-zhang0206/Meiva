from __future__ import annotations

from collections.abc import Callable, Coroutine, Sequence
from dataclasses import replace
from functools import partial

from base.api_contracts.harness.arp.events import (
    ContextUsage,
    HarnessCause,
    InterruptConfirmed,
    ToolUse,
)
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.background.tracker import BackgroundTracker
from base.lm.harness.antigravity.config import AntigravityConfig
from base.lm.harness.antigravity.mapping import (
    NativeReply,
    OutputProjection,
    ToolUpdates,
)
from base.lm.harness.antigravity.transcript.input_store import (
    verified_context_keys,
    verified_received_keys,
)
from base.lm.harness.antigravity.transcript.snapshot import TranscriptSnapshot
from base.lm.harness.antigravity.transport import AgyTransport, context_usage_from
from base.lm.harness.antigravity.turns.foreground import PromptTurn
from base.lm.harness.antigravity.turns.subagent_files import IdleReplies, SubagentReader
from base.lm.harness.base_session import BaseHarnessSession
from base.lm.harness.delivery import InputPhase
from base.lm.harness.session.acp.frames import session_update
from base.log import logger

# meiva:note
# Inbound ACP frame routing, transcript replay projection and turn settlement for AgySession.
# Sits directly below SessionOperations (BaseHarnessSession -> SessionEvents -> SessionOperations
# -> AgySession) so the package stays single-inheritance and acyclic.


class SessionEvents(BaseHarnessSession[AntigravityConfig]):
    _transport: AgyTransport | None
    _transport_failed: bool
    _recycle_when_idle: bool
    _prompt_turn: PromptTurn | None
    _projection: OutputProjection | None
    _tools: ToolUpdates
    _idle_replies: IdleReplies
    _subagents: SubagentReader
    _background: BackgroundTracker
    _retire_transport: Callable[[AgyTransport, BaseException | None], None]
    transcript: Callable[[], TranscriptSnapshot]
    _handle_compact_result: Callable[[int, dict[str, object]], bool]
    _observe_compaction: Callable[[TranscriptSnapshot], None]
    _replay_idle: Callable[[], None]
    _observe_parent_activity: Callable[[PromptTurn, list[dict[str, object]] | None], None]

    # meiva:note
    # An error that leaves a task of the session cancels every other task, the reader included, and the
    # task that opened the session. So work on a transport ends the way its reader does: an error
    # retires the transport, which fails the turn and lets the next input open a new process.
    async def _attend(self, transport: AgyTransport, work: Coroutine[object, object, None]) -> None:
        try:
            await work
        except Exception as exc:
            logger.opt(exception=True).warning("agy ACP session work failed: {}", exc)
            self._retire_transport(transport, exc)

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
                transport.refuse_request(request)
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
                usage: ContextUsage | None = context_usage_from(
                    update, turn_id=turn.ticket.turn_id if turn is not None else None
                )
                if usage is not None:
                    self._emit(replace(usage, generation=self.generation))
                transcript = self.transcript()
                self._observe_compaction(transcript)
                if turn is None:
                    self._background.note_reply_progress()
                    self._replay_idle()
                elif (projection := self._projection) is not None:
                    allow_unbound = turn.accepts_unbound_output
                    self._replay(turn, projection, transcript, allow_unbound=allow_unbound)
            case "agent_message_chunk" | "agent_thought_chunk" | "tool_call" | "tool_call_update":
                self._queue_output(update)
            case _:
                pass

    def _note_idle_progress(self, turn: PromptTurn | None) -> None:
        if turn is None:
            self._background.note_reply_progress()

    def _queue_output(self, update: dict[str, object]) -> None:
        kind = update.get("sessionUpdate")
        turn, projection = self._prompt_turn, self._projection
        tool_id = update.get("toolCallId")
        if isinstance(tool_id, str) and tool_id in self._tools:
            self._note_idle_progress(turn)
            self._tool_update(turn, update)
        elif turn is None:
            self._background.note_reply_progress()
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
        for index, extra in enumerate(reply.extra_notices):
            row_index = (
                reply.extra_notice_rows[index] if index < len(reply.extra_notice_rows) else None
            )
            self._background.observe_notice(
                extra.sender,
                extra.prompt,
                row_index=row_index,
                timer_prompt=extra.prompt if extra.cause is HarnessCause.SCHEDULED_WAKE else None,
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
            transport = self._transport
            check = self._check_stop(transport, turn, request, offset)
            _ = self._spawn(self._attend(transport, check))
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
        self._fail_active(exc)
        if turn is not None:
            turn.finished.set()
        if turn is not None and self._transport is not None:
            rows = self.transcript().rows
            self._idle_replies = IdleReplies(len(rows), self.config.max_buffered_events)
            if self._projection is not None:
                # agy also streams an error as reply text; the next turn must not take it.
                turn.close_projection(self._projection, rows)
        self._recycle_idle_peer()

    def _recycle_idle_peer(self) -> None:
        transport = self._transport
        if self._recycle_when_idle and self._prompt_turn is None and transport is not None:
            self._retire_transport(transport, None)
