from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from base.api_contracts.harness.arp.events import RecordChanged, ToolResult
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.background import SCHEDULE_TOOL
from base.lm.harness.antigravity.config import AntigravityConfig
from base.lm.harness.antigravity.transcript.input_store import drop_input, verified_context_keys
from base.lm.harness.antigravity.transcript.snapshot import TranscriptSnapshot
from base.lm.harness.antigravity.transport import AgyTransport, context_usage_from
from base.lm.harness.antigravity.turns.foreground import PromptTurn, prompt_stop
from base.lm.harness.antigravity.wire.acp import ToolCall
from base.lm.harness.base_session import BaseHarnessSession
from base.lm.harness.delivery import InputPhase
from base.lm.harness.session.acp.frames import session_update
from base.log import logger


class SessionEvents(BaseHarnessSession[AntigravityConfig]):
    _transport: AgyTransport | None
    _home: Path | None
    _prompt_turn: PromptTurn | None
    _tools: dict[str, ToolCall]
    _record_revision: tuple[int, ...] | None
    _invalidate_work: Callable[[], None]
    _retire_transport: Callable[[AgyTransport, BaseException], None]
    transcript: Callable[[], TranscriptSnapshot]
    _handle_compact_result: Callable[[int, dict[str, object]], bool]
    _observe_compaction: Callable[[TranscriptSnapshot], None]

    def _handle(self, transport: AgyTransport, payload: dict[str, object]) -> None:
        method = payload.get("method")
        request = payload.get("id")
        params = payload.get("params")
        if method is None and type(request) is int:
            if not self._handle_compact_result(request, payload):
                self._handle_prompt_result(request, payload)
        elif method == "session/update" and is_object_dict(params):
            if (update := session_update(payload, self._session_id)) is not None:
                self._handle_update(update)
        elif isinstance(request, (int, str)):
            if method == "session/request_permission" and is_object_dict(params):
                self._handle_permission(transport, request, params)
            else:
                transport.refuse_request(request)

    def _handle_permission(
        self, transport: AgyTransport, request: str | int, params: dict[str, object]
    ) -> None:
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
            case "usage_update":
                use = context_usage_from(update, turn_id=turn.ticket.turn_id if turn else None)
                if use is not None:
                    self._emit(replace(use, generation=self.generation))
            case "agent_message_chunk" if turn is not None:
                for event in turn.preview(update, "reply"):
                    self._emit(event)
            case "agent_thought_chunk" if turn is not None:
                for event in turn.preview(update, "reasoning"):
                    self._emit(event)
            case "tool_call" | "tool_call_update" if turn is not None:
                self._preview_tool(turn, update)
            case _:
                pass

    def _preview_tool(self, turn: PromptTurn, update: dict[str, object]) -> None:
        tool_id = update.get("toolCallId")
        if not isinstance(tool_id, str):
            return
        call = self._tools.get(tool_id)
        if call is None:
            if update.get("sessionUpdate") != "tool_call":
                return
            for event in turn.close_preview():
                self._emit(event)
            call = ToolCall.from_update(update, turn_id=turn.ticket.turn_id, tool_id=tool_id)
            self._tools[tool_id] = call
            self._emit(call.use)
        if call.use.name == SCHEDULE_TOOL:
            self._invalidate_work()
        if (result := call.result(update)) is not None:
            del self._tools[tool_id]
            self._emit(result)

    def _observe_record(self, transcript: TranscriptSnapshot) -> None:
        self._observe_compaction(transcript)
        transcript.persist_bindings()
        turn = self._prompt_turn
        if turn is not None:
            waiting = [
                key for key in turn.keys if self._ledger.phase(key) is not InputPhase.IN_CONTEXT
            ]
            for key in verified_context_keys(transcript.rows[turn.transcript_offset :], waiting):
                self._apply(self._ledger.in_context(key, turn.ticket.turn_id))
        if transcript.revision is not None and transcript.revision != self._record_revision:
            self._record_revision = transcript.revision
            self._emit(RecordChanged())

    def _handle_prompt_result(self, request: int, response: dict[str, object]) -> None:
        turn = self._prompt_turn
        if turn is None or request not in turn.requests:
            return
        key = turn.requests.pop(request)
        reason, error = prompt_stop(response)
        refused = "error" in response
        if request != turn.latest:
            if refused:
                self._lose_refused_input(key)
            return
        if reason is None and turn.requests:
            turn.latest = max(turn.requests)
            if refused:
                self._lose_refused_input(key)
            return
        turn.stop_pending = True
        _ = self._spawn(self._settle_prompt(turn, request, key, reason, error, refused=refused))

    async def _settle_prompt(
        self,
        turn: PromptTurn,
        request: int,
        key: str,
        reason: str | None,
        error: object,
        *,
        refused: bool,
    ) -> None:
        transcript = await self._turn_record(turn, request)
        if transcript is None:
            return
        if reason is None:
            detail = error.get("message") if is_object_dict(error) else None
            self._fail_stopped(
                turn, f"Antigravity: {detail or repr(error)}", key if refused else None
            )
            return
        if reason == "end_turn":
            if (failure := turn.transcript_error(transcript)) is not None:
                self._fail_stopped(turn, failure)
                return
            offset = turn.unanswered_from(transcript)
            if offset is not None and (transport := self._transport) is not None:
                await self._check_stop(transport, turn, request, offset)
                return
        self._finish_turn(turn, reason, transcript)

    async def _turn_record(self, turn: PromptTurn, request: int) -> TranscriptSnapshot | None:
        try:
            transcript = await asyncio.to_thread(self.transcript)
            if self._prompt_turn is not turn or turn.latest != request:
                return None
            self._observe_record(transcript)
        except (OSError, ValueError) as exc:
            if self._prompt_turn is turn and turn.latest == request:
                self._fail_prompt_turn(exc)
            return None
        return transcript

    async def _check_stop(
        self, transport: AgyTransport, turn: PromptTurn, request: int, step_offset: int
    ) -> None:
        # agy can omit a permanent model error from JSONL and return end_turn anyway.
        error = None
        try:
            error = await transport.run_error(step_offset=step_offset)
        except (RuntimeError, OSError, ValueError) as exc:
            logger.warning("Could not read why an agy prompt ended: {}", exc)
        transcript = await self._turn_record(turn, request)
        if transcript is None:
            return
        if error is not None and turn.unanswered_from(transcript) is not None:
            self._fail_stopped(turn, error)
        else:
            self._finish_turn(turn, "end_turn", transcript)

    def _lose_refused_input(self, key: str) -> None:
        loss = self._ledger.lost(key)
        for event in loss.events:
            drop_input(self._home, self._session_id, event)
        self._apply(loss)

    def _finish_turn(self, turn: PromptTurn, reason: str, transcript: TranscriptSnapshot) -> None:
        ticket = turn.ticket
        for event in turn.close_preview():
            self._emit(event)
        self._apply(self._ledger.lose_unsettled(ticket.turn_id))
        completion = turn.complete(
            transcript, reason, self._session_id, self._monotonic(), self.generation
        )
        self._totals = self._totals.with_turn(
            completion.usage, measured=not completion.usage_uncertain
        )
        turn.interrupted = completion.interrupted
        if turn.interrupted:
            for tool_id in self._tools:
                self._emit(ToolResult(ticket.turn_id, tool_id, is_error=True, content="Cancelled"))
        self._tools.clear()
        self._emit(completion)
        self._prompt_turn = None
        self._complete(ticket)
        turn.finished.set()

    def _fail_stopped(self, turn: PromptTurn, error: str, refused: str | None = None) -> None:
        # A failed turn owns its lost inputs so the host can surface the failure without retrying it.
        self._fail_prompt_turn(RuntimeError(error))
        if refused is not None:
            self._lose_refused_input(refused)
        self._apply(self._ledger.lose_unsettled(turn.ticket.turn_id))

    def _fail_prompt_turn(self, exc: BaseException) -> None:
        turn, self._prompt_turn = self._prompt_turn, None
        self._tools.clear()
        self._fail_active(exc)
        if turn is not None:
            turn.finished.set()
