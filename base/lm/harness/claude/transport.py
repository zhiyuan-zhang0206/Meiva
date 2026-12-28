from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from collections.abc import AsyncIterator, Coroutine, Mapping
from dataclasses import replace
from pathlib import Path

from base.host.env.lifecycle import (
    StopOutcome,
    apply_spawn_nice,
    observe_process_tree,
    stop_process,
)
from base.host.env.process_lifecycle import (
    ProcessKind,
    StopRequest,
    spawn_plan,
    stop_plan,
)
from base.host.env.processes import agent_auth_env_names
from base.lm.harness.claude.frames import (
    DEFAULT_CONTROL_TIMEOUT_SECONDS,
    ControlRequest,
    ControlRequestError,
    ControlResponse,
    MessageFrame,
    TransportClosedError,
    classify,
    control_error_response,
    encode,
    initialize_request,
    interrupt_request,
    stop_task_request,
)
from base.lm.harness.process import iter_lines, stderr_lines
from base.log import logger

_STDERR_TAIL_MAX_CHARS = 4096
_EOF_WAIT_SECONDS = 1.0
_STDERR_FLUSH_SECONDS = 0.5
_EOF = object()


class ClaudeSubprocessTransport:
    """Direct stream-json stdio transport for one `claude` CLI subprocess."""

    def __init__(
        self,
        argv: tuple[str, ...],
        *,
        cwd: Path,
        environ: Mapping[str, str],
        max_buffer_size: int,
        oom_score_adj: int | None = None,
        control_timeout: float = DEFAULT_CONTROL_TIMEOUT_SECONDS,
    ) -> None:
        self._argv = argv
        self._cwd = cwd
        self._environ = dict(environ)
        self._max_buffer_size = max_buffer_size
        self._oom_score_adj = oom_score_adj
        self._control_timeout = control_timeout
        self._process: asyncio.subprocess.Process | None = None
        self._tasks = asyncio.TaskGroup()
        self._tasks_entered = False
        self._children: set[asyncio.Task[None]] = set()
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future[ControlResponse]] = {}
        self._inbound: asyncio.Queue[dict[str, object] | Exception | object] = asyncio.Queue()
        self._stderr_tail: deque[str] = deque()
        self._stderr_tail_chars = 0
        self._request_seq = 0
        self._closed = False
        self._close_reason = "Claude transport is closed"
        self._closing = False
        self._eof_sent = False

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @property
    def returncode(self) -> int | None:
        return None if self._process is None else self._process.returncode

    @property
    def stderr_tail(self) -> str:
        return "\n".join(self._stderr_tail)

    async def start(self) -> None:
        if self._process is not None:
            raise RuntimeError("Claude transport already started")
        if self._closed:
            raise TransportClosedError("Claude transport is closed")
        plan = spawn_plan(ProcessKind.EXTERNAL_CLI, harness="claude_code")
        process = await asyncio.create_subprocess_exec(
            *self._argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self._cwd),
            env=self._environ,
            start_new_session=plan.start_new_session,
        )
        _ = apply_spawn_nice(process.pid, plan)
        self._process = process
        await self._tasks.__aenter__()
        self._tasks_entered = True
        if process.stderr is not None:
            self._stderr_task = self._spawn(self._drain_stderr(process.stderr))
        self._reader_task = self._spawn(self._read_loop())

    async def write(self, message: Mapping[str, object]) -> None:
        process = self._process
        if self._closed:
            raise TransportClosedError(self._close_reason)
        if process is None or process.stdin is None:
            raise TransportClosedError("Claude CLI is not running")
        payload = encode(message)
        async with self._write_lock:
            if self._closed or process.stdin.is_closing():
                raise TransportClosedError("Claude CLI stdin is closed")
            process.stdin.write(payload)
            await process.stdin.drain()

    async def request(
        self,
        subtype: str,
        payload: Mapping[str, object] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, object]:
        if self._closed:
            raise TransportClosedError(f"No {subtype} request: {self._close_reason}")
        if self._process is None:
            raise TransportClosedError(f"Claude transport not started before {subtype}")
        self._request_seq += 1
        request_id = f"req_{self._request_seq}"
        future: asyncio.Future[ControlResponse] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            # The write counts too: it waits for as long as the CLI does not read its stdin.
            async with asyncio.timeout(timeout if timeout is not None else self._control_timeout):
                await self.write(_build_control_request(request_id, subtype, payload))
                reply = await future
        except TimeoutError:
            raise TimeoutError(f"Claude CLI did not answer {subtype} in time") from None
        finally:
            _ = self._pending.pop(request_id, None)
        outcome = reply.outcome()
        if isinstance(outcome, ControlRequestError):
            raise outcome
        return outcome

    async def messages(self) -> AsyncIterator[dict[str, object]]:
        while True:
            item = await self._inbound.get()
            if item is _EOF:
                return
            if isinstance(item, Exception):
                raise item
            if isinstance(item, dict):
                yield item

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._closed = True
        process = self._process
        result_survivors: tuple[object, ...] | None = None
        try:
            if process is not None:
                members = await asyncio.to_thread(observe_process_tree, process.pid)
                plan = replace(
                    stop_plan(ProcessKind.EXTERNAL_CLI, harness="claude_code"),
                    request=StopRequest.STDIN_EOF,
                )
                loop = asyncio.get_running_loop()

                def eof() -> None:
                    if process.stdin is not None:
                        _ = loop.call_soon_threadsafe(process.stdin.close)

                result = await asyncio.to_thread(
                    stop_process,
                    process.pid,
                    plan=plan,
                    observed=members,
                    request=eof,
                    request_pending=lambda: process.returncode is None,
                )
                if process.returncode is None:
                    with contextlib.suppress(TimeoutError):
                        _ = await asyncio.wait_for(process.wait(), timeout=_EOF_WAIT_SECONDS)
                if result.outcome is StopOutcome.SURVIVED:
                    result_survivors = result.survivors
        finally:
            children = [task for task in self._children if not task.done()]
            for task in children:
                _ = task.cancel()
            if children:
                _ = await asyncio.gather(*children, return_exceptions=True)
            if self._tasks_entered:
                self._tasks_entered = False
                try:
                    await self._tasks.__aexit__(None, None, None)
                except ExceptionGroup as group:
                    for error in group.exceptions:
                        if isinstance(error, Exception):
                            self._fail_and_stop(RuntimeError(f"Claude stream failed: {error}"))
            self._fail_pending("Claude transport closed")
            self._emit_eof()
        if result_survivors is not None:
            raise RuntimeError(f"Claude process tree did not stop: {result_survivors}")

    def _spawn(self, coro: Coroutine[object, object, None]) -> asyncio.Task[None]:
        task = self._tasks.create_task(coro)
        self._children.add(task)
        task.add_done_callback(self._on_task_done)
        return task

    def _on_task_done(self, task: asyncio.Task[None]) -> None:
        self._children.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self._fail_and_stop(RuntimeError(f"Claude stream failed: {error}"))

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        secrets = (self._environ.get(name, "") for name in agent_auth_env_names("claude_code"))
        with contextlib.suppress(OSError):
            async for line in stderr_lines(stream, secrets=secrets):
                logger.info("claude stderr: {}", line, harness="claude_code")
                self._record_stderr(line)

    def _record_stderr(self, line: str) -> None:
        self._stderr_tail.append(line)
        self._stderr_tail_chars += len(line) + 1
        while self._stderr_tail and self._stderr_tail_chars > _STDERR_TAIL_MAX_CHARS:
            dropped = self._stderr_tail.popleft()
            self._stderr_tail_chars -= len(dropped) + 1

    async def _read_loop(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            self._fail_and_stop(RuntimeError("Claude read loop started before subprocess"))
            return
        try:
            async for line in iter_lines(process.stdout, max_frame_bytes=self._max_buffer_size):
                match classify(line):
                    case ControlResponse() as reply:
                        self._settle(reply)
                    case ControlRequest() as request:
                        # Not awaited: the CLI may read its stdin only once its output is read.
                        _ = self._spawn(self._refuse_control_request(request))
                    case MessageFrame() as frame:
                        self._inbound.put_nowait(frame.data)
                    case None:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fail_and_stop(RuntimeError(f"Claude stream failed: {exc}"))
            return
        await self._wait_exit_and_stderr(process)
        code = process.returncode
        tail = self.stderr_tail
        detail = f": {tail}" if tail else ""
        self._closed = True
        self._close_reason = f"Claude CLI closed its stdout (exit code: {code}){detail}"
        self._fail_pending(self._close_reason)
        self._emit_eof()

    async def _wait_exit_and_stderr(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            with contextlib.suppress(TimeoutError):
                _ = await asyncio.wait_for(process.wait(), timeout=_EOF_WAIT_SECONDS)
        if self._stderr_task is not None and not self._stderr_task.done():
            with contextlib.suppress(TimeoutError):
                _ = await asyncio.wait_for(
                    asyncio.shield(self._stderr_task), timeout=_STDERR_FLUSH_SECONDS
                )

    async def _refuse_control_request(self, request: ControlRequest) -> None:
        reason = f"unsupported control request: {request.subtype or 'unknown'}"
        with contextlib.suppress(OSError, TransportClosedError):
            await self.write(control_error_response(request.request_id, reason))

    def _settle(self, reply: ControlResponse) -> None:
        future = self._pending.get(reply.request_id)
        if future is not None and not future.done():
            future.set_result(reply)

    def _fail_and_stop(self, error: Exception) -> None:
        self._closed = True
        self._close_reason = str(error)
        self._fail_pending(self._close_reason)
        if not self._eof_sent:
            self._eof_sent = True
            self._inbound.put_nowait(error)

    def _fail_pending(self, reason: str) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(TransportClosedError(reason))
                _ = future.exception()
        self._pending.clear()

    def _emit_eof(self) -> None:
        if not self._eof_sent:
            self._eof_sent = True
            self._inbound.put_nowait(_EOF)


def _build_control_request(
    request_id: str, subtype: str, payload: Mapping[str, object] | None
) -> dict[str, object]:
    if subtype == "initialize":
        return initialize_request(request_id)
    if subtype == "interrupt":
        return interrupt_request(request_id)
    if subtype == "stop_task":
        raw_task_id = None if payload is None else payload.get("task_id")
        if not isinstance(raw_task_id, str) or not raw_task_id:
            raise ValueError("stop_task control request requires a non-empty string 'task_id'")
        return stop_task_request(request_id, raw_task_id)
    raise ValueError(f"unsupported Claude control request subtype: {subtype!r}")
