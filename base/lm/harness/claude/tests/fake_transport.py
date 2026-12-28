from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from base.host.boundary.json_values import is_object_dict


@dataclass(frozen=True, slots=True)
class Emit:
    message: dict[str, object]


@dataclass(frozen=True, slots=True)
class Finish:
    message: dict[str, object]


@dataclass(frozen=True, slots=True)
class Block:
    pass


@dataclass(frozen=True, slots=True)
class EndStream:
    pass


type ScriptStep = Emit | Finish | Block | EndStream


def result_frame(
    *,
    session_id: str = "session-1",
    subtype: str = "success",
    is_error: bool = False,
    num_turns: int = 1,
    duration_ms: int = 10,
    result: str | None = "",
    stop_reason: str | None = "end_turn",
    usage: dict[str, object] | None = None,
    model_usage: dict[str, object] | None = None,
    errors: list[str] | None = None,
    origin: dict[str, object] | None = None,
    terminal_reason: str | None = None,
    api_error_status: int | None = None,
    total_cost_usd: float | None = None,
) -> dict[str, object]:
    frame: dict[str, object] = {
        "type": "result",
        "session_id": session_id,
        "subtype": subtype,
        "is_error": is_error,
        "num_turns": num_turns,
        "duration_ms": duration_ms,
        "usage": {} if usage is None else usage,
        "stop_reason": stop_reason,
    }
    if result is not None:
        frame["result"] = result
    if model_usage is not None:
        frame["modelUsage"] = model_usage
    if errors is not None:
        frame["errors"] = errors
    if origin is not None:
        frame["origin"] = origin
    if terminal_reason is not None:
        frame["terminal_reason"] = terminal_reason
    if api_error_status is not None:
        frame["api_error_status"] = api_error_status
    if total_cost_usd is not None:
        frame["total_cost_usd"] = total_cost_usd
    return frame


def assistant_frame(
    *,
    content: list[dict[str, object]],
    model: str = "claude-sonnet-5-5",
    message_id: str = "msg-1",
    usage: dict[str, object] | None = None,
    parent_tool_use_id: str | None = None,
    error: str | None = None,
    is_api_error_message: bool = False,
) -> dict[str, object]:
    body: dict[str, object] = {
        "role": "assistant",
        "id": message_id,
        "model": model,
        "content": content,
    }
    if usage is not None:
        body["usage"] = usage
    frame: dict[str, object] = {
        "type": "assistant",
        "message": body,
        "parent_tool_use_id": parent_tool_use_id,
    }
    if error is not None:
        frame["error"] = error
    if is_api_error_message:
        frame["isApiErrorMessage"] = True
    return frame


def user_echo_frame(content: object, *, uuid: str | None = None) -> dict[str, object]:
    frame: dict[str, object] = {
        "type": "user",
        "message": {"role": "user", "content": content},
        "parent_tool_use_id": None,
    }
    if uuid is not None:
        frame["uuid"] = uuid
    return frame


def system_frame(subtype: str, **fields: object) -> dict[str, object]:
    return {"type": "system", "subtype": subtype, **fields}


def rate_limit_frame(
    *,
    status: str,
    rate_limit_type: str | None = None,
    utilization: float | None = None,
    resets_at: int | None = None,
    session_id: str = "session-1",
) -> dict[str, object]:
    info: dict[str, object] = {"status": status}
    if rate_limit_type is not None:
        info["rateLimitType"] = rate_limit_type
    if utilization is not None:
        info["utilization"] = utilization
    if resets_at is not None:
        info["resetsAt"] = resets_at
    return {
        "type": "rate_limit_event",
        "rate_limit_info": info,
        "session_id": session_id,
        "uuid": "rate-limit-1",
    }


_EOF = object()


class FakeClaudeTransport:
    def __init__(
        self,
        argv: tuple[str, ...],
        *,
        cwd: Path,
        environ: Mapping[str, str],
        max_buffer_size: int,
        oom_score_adj: int | None,
        harness: FakeTransportFactory,
    ) -> None:
        self.argv = argv
        self.cwd = cwd
        self.environ = dict(environ)
        self.max_buffer_size = max_buffer_size
        self.oom_score_adj = oom_score_adj
        self._harness = harness
        self._queue: asyncio.Queue[dict[str, object] | BaseException | object] = asyncio.Queue()
        self.sent: list[dict[str, object]] = []
        self.queries: list[str] = []
        self.requests: list[tuple[str, dict[str, object]]] = []
        self.started = False
        self.closed = False
        self.close_calls = 0
        self.write_error: Exception | None = None
        self.interrupt_error: Exception | None = None
        self._returncode: int | None = None
        self._pid: int | None = harness.pid

    @property
    def pid(self) -> int | None:
        return self._pid

    @property
    def returncode(self) -> int | None:
        return self._returncode

    @property
    def stderr_tail(self) -> str:
        return self._harness.stderr_tail

    async def start(self) -> None:
        if self._harness.start_error is not None:
            raise self._harness.start_error
        self.started = True
        self.push_init()

    def push_init(self) -> None:
        reported = self._harness.mcp_servers
        self.push(
            system_frame(
                "init",
                session_id=self._harness.session_id,
                model=self._harness.model,
                cwd=str(self.cwd),
                **({} if reported is None else {"mcp_servers": reported}),
            )
        )

    async def request(
        self,
        subtype: str,
        payload: Mapping[str, object] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, object]:
        del timeout
        body = dict(payload) if payload is not None else {}
        self.requests.append((subtype, body))
        if subtype == self._harness.unanswered:
            await asyncio.Event().wait()
        if subtype == "initialize":
            if self._harness.init_error is not None:
                raise self._harness.init_error
            return dict(self._harness.server_info)
        if subtype == "interrupt":
            if self.interrupt_error is not None:
                raise self.interrupt_error
            self.push(
                result_frame(
                    session_id=self._harness.session_id,
                    subtype="error_during_execution",
                    is_error=True,
                    terminal_reason="aborted_streaming",
                )
            )
        return {}

    async def write(self, message: Mapping[str, object]) -> None:
        if self.write_error is not None:
            raise self.write_error
        frame = dict(message)
        self.sent.append(frame)
        inner = frame.get("message")
        content = inner.get("content") if is_object_dict(inner) else None
        text = content if isinstance(content, str) else ""
        self.queries.append(text)
        if self._harness.passive:
            return
        if text == "/compact":
            script = (
                self._harness.compact_scripts.pop(0)
                if self._harness.compact_scripts
                else [
                    Emit(system_frame("compact_boundary", session_id=self._harness.session_id)),
                    Finish(result_frame(session_id=self._harness.session_id)),
                ]
            )
            self._run_script(script)
            return
        uuid = frame.get("uuid")
        self.push(user_echo_frame(content, uuid=uuid if isinstance(uuid, str) else None))
        script = (
            self._harness.scripts.pop(0)
            if self._harness.scripts
            else [Finish(result_frame(session_id=self._harness.session_id, result="ok"))]
        )
        self._run_script(script)

    def _run_script(self, script: Sequence[ScriptStep]) -> None:
        for step in script:
            if isinstance(step, Emit):
                self.push(step.message)
            elif isinstance(step, Finish):
                self.push(step.message)
                return
            elif isinstance(step, EndStream):
                self.end_stream()
                return
            elif isinstance(step, Block):
                return

    def push(self, message: dict[str, object]) -> None:
        self._queue.put_nowait(message)

    def end_stream(self, *, returncode: int | None = None) -> None:
        self._returncode = returncode
        self._queue.put_nowait(_EOF)

    def fail_stream(self, error: Exception) -> None:
        self._queue.put_nowait(error)

    async def messages(self) -> AsyncIterator[dict[str, object]]:
        while True:
            item = await self._queue.get()
            if item is _EOF:
                return
            if isinstance(item, Exception):
                raise item
            if isinstance(item, dict):
                yield item

    async def close(self) -> None:
        self.close_calls += 1
        if self._harness.close_error is not None:
            self.closed = True
            self._queue.put_nowait(_EOF)
            raise self._harness.close_error
        if self.closed:
            return
        self.closed = True
        if self._returncode is None:
            self._returncode = 0
        self._queue.put_nowait(_EOF)


@dataclass
class FakeTransportFactory:
    scripts: list[list[ScriptStep]] = field(default_factory=list)
    compact_scripts: list[list[ScriptStep]] = field(default_factory=list)
    server_info: dict[str, object] = field(default_factory=dict)
    session_id: str = "session-1"
    model: str = "claude-sonnet-5-5"
    passive: bool = False
    pid: int | None = 4242
    stderr_tail: str = ""
    start_error: Exception | None = None
    init_error: Exception | None = None
    close_error: Exception | None = None
    mcp_servers: list[dict[str, object]] | None = None
    unanswered: str | None = None
    transports: list[FakeClaudeTransport] = field(default_factory=list)

    def __call__(
        self,
        argv: tuple[str, ...],
        *,
        cwd: Path,
        environ: Mapping[str, str],
        max_buffer_size: int,
        oom_score_adj: int | None,
    ) -> FakeClaudeTransport:
        transport = FakeClaudeTransport(
            argv,
            cwd=cwd,
            environ=environ,
            max_buffer_size=max_buffer_size,
            oom_score_adj=oom_score_adj,
            harness=self,
        )
        self.transports.append(transport)
        return transport
