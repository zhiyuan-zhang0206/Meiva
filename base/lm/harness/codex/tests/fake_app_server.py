from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from typing import Protocol

from base.lm.harness.codex.frames import (
    ClosedHandler,
    JsonObject,
    JsonRpcError,
    NotificationHandler,
    RequestHandler,
    RequestParams,
    TransportClosedError,
)

CODEX_PID = 4242


# meiva:note
# An in-process app-server with the same transport surface and scripted replies.
# The test pushes notifications through the helpers below, so it controls exactly
# where in the turn each one lands.
class _Reapable(Protocol):
    def reap(self, *pids: int) -> None: ...


class FakeAppServer:
    def __init__(
        self,
        *,
        thread_id: str = "thread-1",
        # Default to None so an in-process fake never captures or signals a real host PID;
        # unit tests that verify PID tracking opt in explicitly via `pid=CODEX_PID` with a fake probe.
        pid: int | None = None,
        resume_fails: bool = False,
        fork_thread_id: str | None = None,
        fork_error: JsonRpcError | None = None,
        resume_cwd: str = "workspace",
        config: JsonObject | None = None,
        returncode: int | None = None,
    ) -> None:
        self.thread_id = thread_id
        self.config = {} if config is None else config
        self._pid = pid
        # meiva:note
        # The exit status the session records on close. A fake server has
        # no child process, so None unless a test asks for a specific one.
        self._returncode = returncode
        self.probe: _Reapable | None = None
        self.resume_fails = resume_fails
        self.fork_thread_id = fork_thread_id
        self.fork_error = fork_error
        self.resume_cwd = resume_cwd
        self.started = False
        self.closed = False
        self.requests: list[tuple[str, RequestParams]] = []
        self.notifications: list[tuple[str, RequestParams | None]] = []
        self.turn_ids: list[str] = []
        self.steer_error: JsonRpcError | None = None
        self.compact_error: JsonRpcError | None = None
        self.compact_no_item = False
        self.compact_turn_failure: str | None = None
        self.compact_turn_error_notification: str | None = None
        self.compact_gate: asyncio.Future[None] | None = None
        self.compact_turn_ids: list[str] = []
        self.on_interrupt: Callable[[], None] | None = None
        self.close_error: RuntimeError | None = None
        # meiva:note
        # A gate a test can hold shut to keep `turn/start` unanswered, so it can push a
        # notification into the window where the turn exists but its name does not.
        # meiva:link base/lm/harness/docs/attribution.md
        self.turn_start_gate: asyncio.Future[None] | None = None
        self.turn_start_id: str | None = None
        self._notification_handler: NotificationHandler | None = None
        self._request_handler: RequestHandler | None = None
        self._closed_handler: ClosedHandler | None = None

    @property
    def pid(self) -> int | None:
        return self._pid

    @property
    def returncode(self) -> int | None:
        return self._returncode

    def on_notification(self, handler: NotificationHandler | None) -> None:
        self._notification_handler = handler

    def on_request(self, handler: RequestHandler | None) -> None:
        self._request_handler = handler

    def on_closed(self, handler: ClosedHandler | None) -> None:
        self._closed_handler = handler

    async def start(self) -> None:
        self.started = True

    async def request(
        self, method: str, params: RequestParams, *, timeout: float | None = None
    ) -> JsonObject:
        self.requests.append((method, params))
        if method == "initialize":
            return {"userAgent": "fake-app-server"}
        if method == "config/read":
            return {"config": self.config}
        if method == "thread/start":
            return {
                "thread": {"id": self.thread_id, "cwd": params.get("cwd")},
                "model": "gpt-fake",
            }
        if method == "thread/resume":
            return self._resume_thread(params)
        if method == "thread/fork":
            return self._fork_thread(params)
        if method == "turn/start":
            if self.turn_start_gate is not None:
                await self.turn_start_gate
            turn_id = self.turn_start_id or f"codex-turn-{len(self.turn_ids) + 1}"
            self.turn_ids.append(turn_id)
            return {"turn": {"id": turn_id, "status": "inProgress"}}
        if method == "turn/steer":
            if self.steer_error is not None:
                raise self.steer_error
            return {"turnId": params.get("expectedTurnId")}
        if method == "turn/interrupt":
            if self.on_interrupt is not None:
                self.on_interrupt()
            return {}
        if method == "thread/compact/start":
            return await self._start_compact()
        return {}

    async def notify(self, method: str, params: RequestParams | None = None) -> None:
        self.notifications.append((method, params))

    async def close(self) -> None:
        # meiva:note
        # The transport owns shutdown. Model the parent exiting separately from
        # any survivors its shutdown reports to the session.
        # meiva:link base/lm/harness/docs/harness.md
        if self.probe is not None and self._pid is not None:
            self.probe.reap(self._pid)
        self.disconnect("closed by client")
        if self.close_error is not None:
            raise self.close_error

    def disconnect(self, reason: str = "app-server closed its stdout") -> None:
        if self.closed:
            return
        self.closed = True
        if self.compact_gate is not None and not self.compact_gate.done():
            self.compact_gate.set_exception(TransportClosedError(reason))
        if self._closed_handler is not None:
            self._closed_handler(reason)

    def _emit_compaction_turn(self) -> None:
        turn_id = f"compact-turn-{len(self.compact_turn_ids) + 1}"
        self.compact_turn_ids.append(turn_id)
        self.emit(
            "turn/started",
            {
                "threadId": self.thread_id,
                "turn": {"id": turn_id, "status": "inProgress", "items": []},
            },
        )
        if self.compact_turn_error_notification is not None:
            self.emit(
                "error",
                {
                    "threadId": self.thread_id,
                    "turnId": turn_id,
                    "willRetry": False,
                    "error": {"message": self.compact_turn_error_notification},
                },
            )
            return
        if self.compact_turn_failure is not None:
            self.emit(
                "turn/completed",
                {
                    "threadId": self.thread_id,
                    "turn": {
                        "id": turn_id,
                        "status": "failed",
                        "error": {"message": self.compact_turn_failure},
                        "durationMs": 5,
                        "items": [],
                    },
                },
            )
            return
        if not self.compact_no_item:
            self.emit(
                "item/completed",
                {
                    "threadId": self.thread_id,
                    "turnId": turn_id,
                    "item": {"type": "contextCompaction", "id": f"compact-item-{turn_id}"},
                },
            )
        self.emit(
            "turn/completed",
            {
                "threadId": self.thread_id,
                "turn": {"id": turn_id, "status": "completed", "durationMs": 5, "items": []},
            },
        )

    async def ask(self, method: str, params: JsonObject) -> JsonObject:
        assert self._request_handler is not None, "session registered no request handler"
        reply = self._request_handler(method, params)
        return await reply if inspect.isawaitable(reply) else reply

    def emit(self, method: str, params: JsonObject) -> None:
        assert self._notification_handler is not None, "session registered no notification handler"
        self._notification_handler(method, params)

    async def _start_compact(self) -> JsonObject:
        if self.compact_error is not None:
            raise self.compact_error
        if self.compact_gate is not None:
            await self.compact_gate
        self._emit_compaction_turn()
        return {}

    def _fork_thread(self, params: RequestParams) -> JsonObject:
        if self.fork_error is not None:
            raise self.fork_error
        return {
            "thread": {
                "id": self.fork_thread_id or f"{params.get('threadId')}-fork",
                "cwd": params.get("cwd"),
            },
            "model": "gpt-fake",
        }

    def _resume_thread(self, params: RequestParams) -> JsonObject:
        if self.resume_fails:
            raise JsonRpcError(-32603, "thread not found")
        return {
            "thread": {"id": params["threadId"], "cwd": self.resume_cwd},
            "model": "gpt-fake",
        }

    def methods(self) -> list[str]:
        return [method for method, _ in self.requests]

    def params_for(self, method: str) -> list[RequestParams]:
        return [params for called, params in self.requests if called == method]

    @property
    def current_turn(self) -> str:
        return self.turn_ids[-1]

    def delta(self, text: str, *, item_id: str = "msg-1", turn_id: str | None = None) -> None:
        self.emit(
            "item/agentMessage/delta",
            {
                "threadId": self.thread_id,
                "turnId": turn_id or self.current_turn,
                "itemId": item_id,
                "delta": text,
            },
        )

    def reasoning_delta(self, text: str, *, item_id: str = "rs-1") -> None:
        self.emit(
            "item/reasoning/summaryTextDelta",
            {
                "threadId": self.thread_id,
                "turnId": self.current_turn,
                "itemId": item_id,
                "summaryIndex": 0,
                "delta": text,
            },
        )

    def message(
        self,
        text: str,
        *,
        item_id: str = "msg-1",
        phase: str = "final_answer",
        turn_id: str | None = None,
    ) -> None:
        self.emit(
            "item/completed",
            {
                "threadId": self.thread_id,
                "turnId": turn_id or self.current_turn,
                "completedAtMs": 0,
                "item": {"type": "agentMessage", "id": item_id, "text": text, "phase": phase},
            },
        )

    def command_started(
        self,
        *,
        item_id: str = "exec-1",
        command: str = "echo hi",
        cwd: str = "workspace",
        turn_id: str | None = None,
    ) -> None:
        self.emit(
            "item/started",
            {
                "threadId": self.thread_id,
                "turnId": turn_id or self.current_turn,
                "item": {
                    "type": "commandExecution",
                    "id": item_id,
                    "command": command,
                    "cwd": cwd,
                    "status": "inProgress",
                },
            },
        )

    def command_completed(
        self,
        *,
        item_id: str = "exec-1",
        exit_code: int = 0,
        output: str = "hi",
        status: str = "completed",
        turn_id: str | None = None,
    ) -> None:
        self.emit(
            "item/completed",
            {
                "threadId": self.thread_id,
                "turnId": turn_id or self.current_turn,
                "item": {
                    "type": "commandExecution",
                    "id": item_id,
                    "command": "echo hi",
                    "cwd": "workspace",
                    "status": status,
                    "exitCode": exit_code,
                    "aggregatedOutput": output,
                },
            },
        )

    def usage(
        self,
        *,
        input_tokens: int = 10,
        output_tokens: int = 5,
        cached_input_tokens: int = 0,
        model_context_window: int | None = 200000,
        turn_id: str | None = None,
    ) -> None:
        self.emit(
            "thread/tokenUsage/updated",
            {
                "threadId": self.thread_id,
                "turnId": turn_id or self.current_turn,
                "tokenUsage": {
                    "total": {"inputTokens": input_tokens, "outputTokens": output_tokens},
                    "last": {
                        "inputTokens": input_tokens,
                        "cachedInputTokens": cached_input_tokens,
                        "cacheWriteInputTokens": 0,
                        "outputTokens": output_tokens,
                        "reasoningOutputTokens": 0,
                        "totalTokens": input_tokens + output_tokens,
                    },
                    "modelContextWindow": model_context_window,
                },
            },
        )

    def complete(
        self,
        *,
        status: str = "completed",
        error: str | None = None,
        duration_ms: int = 12,
        turn_id: str | None = None,
    ) -> None:
        turn: JsonObject = {
            "id": turn_id or self.current_turn,
            "status": status,
            "durationMs": duration_ms,
            "items": [],
        }
        if error is not None:
            turn["error"] = {"message": error}
        self.emit("turn/completed", {"threadId": self.thread_id, "turn": turn})
