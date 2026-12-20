from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
from collections.abc import AsyncIterator, Awaitable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from base.host.env.harness_binaries import resolve_harness_binary
from base.host.env.lifecycle import stop_process
from base.host.env.process_lifecycle import ProcessKind, StopPlan, spawn_plan
from base.host.env.processes import agent_auth_env_names
from base.lm.harness.codex.config import CodexConfig
from base.lm.harness.codex.frames import (
    ClosedHandler,
    JsonObject,
    JsonRpcError,
    Notification,
    NotificationHandler,
    Reply,
    RequestHandler,
    RequestParams,
    ServerRequest,
    TransportClosedError,
    classify,
    encode,
    notification_frame,
    request_frame,
)
from base.lm.harness.events import StreamEndReason, eof_reason
from base.lm.harness.process import PsutilChildProbe, apply_process_oom_score_adj, stderr_lines
from base.log import logger

READ_CHUNK_BYTES = 65536

# meiva:note
# A full-history response can carry a thread on one newline-delimited stdout
# line (39.4 MiB observed before resumes excluded turns), which exceeds
# an 8 MiB `StreamReader.readline()` limit. `_read_loop` reads 64 KiB chunks into a
# `bytearray` and splits on `\n`, with a 256 MiB per-frame cap so an unterminated
# stream from a wedged child cannot grow memory without bound.
# meiva:link base/lm/harness/codex/docs/codex.md
MAX_FRAME_BYTES = 256 * 1024 * 1024


# meiva:note
# The CLI this session spawns, resolved through the directories a harness installs into as well as
# PATH: the session environment it is handed need not carry a PATH at all, and a bare name would
# then resolve against the OS default.
# meiva:link base/lm/harness/docs/harness.md
def resolved_binary(
    config: CodexConfig, environ: Mapping[str, str], *, bin_dirs: Sequence[str] | None = None
) -> str:
    return resolve_harness_binary(config.binary, path_env=environ.get("PATH"), bin_dirs=bin_dirs)


@dataclass(slots=True)
class OpeningNotifications:
    limit: int
    _frames: list[tuple[str, dict[str, object]]] = field(default_factory=list)
    _overflow: bool = False

    def append(self, method: str, params: dict[str, object]) -> None:
        if len(self._frames) >= self.limit:
            self._overflow = True
            return
        self._frames.append((method, params))

    def frames(self) -> list[tuple[str, dict[str, object]]]:
        if self._overflow:
            raise RuntimeError("too many notifications before the Codex thread was opened")
        return self._frames


async def _iter_frames(
    stream: asyncio.StreamReader, *, max_frame_bytes: int
) -> AsyncIterator[bytes]:
    buffer = bytearray()
    while True:
        chunk = await stream.read(READ_CHUNK_BYTES)
        if not chunk:
            if buffer:
                yield bytes(buffer)
            return
        if b"\n" not in chunk:
            if len(buffer) + len(chunk) > max_frame_bytes:
                raise ValueError(f"stdout frame exceeded {max_frame_bytes} bytes")
            buffer.extend(chunk)
            continue
        parts = chunk.split(b"\n")
        if len(buffer) + len(parts[0]) > max_frame_bytes:
            raise ValueError(f"stdout frame exceeded {max_frame_bytes} bytes")
        if buffer:
            buffer.extend(parts[0])
            first = bytes(buffer)
            buffer = bytearray()
        else:
            first = parts[0]
        yield first
        for middle in parts[1:-1]:
            if len(middle) > max_frame_bytes:
                raise ValueError(f"stdout frame exceeded {max_frame_bytes} bytes")
            yield middle
        tail = parts[-1]
        if len(tail) > max_frame_bytes:
            raise ValueError(f"stdout frame exceeded {max_frame_bytes} bytes")
        if tail:
            buffer.extend(tail)


class _AppServerProtocol(asyncio.subprocess.SubprocessStreamProtocol):
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__(limit=READ_CHUNK_BYTES, loop=loop)
        self.exited = asyncio.Event()

    def process_exited(self) -> None:
        super().process_exited()
        self.exited.set()


class AppServerTransport(Protocol):
    @property
    def pid(self) -> int | None: ...

    # meiva:note
    # The CLI child's exit status in three states: None while it runs or when no child
    # was started, 0 normal, non-zero abnormal. The session records it on close, after
    # the process has been reaped.
    @property
    def returncode(self) -> int | None: ...

    def on_notification(self, handler: NotificationHandler | None) -> None: ...

    def on_request(self, handler: RequestHandler | None) -> None: ...

    def on_closed(self, handler: ClosedHandler | None) -> None: ...

    def start(self) -> Awaitable[None]: ...

    def request(
        self, method: str, params: RequestParams, *, timeout: float | None = None
    ) -> Awaitable[JsonObject]: ...

    def notify(self, method: str, params: RequestParams | None = None) -> Awaitable[None]: ...

    def close(self) -> Awaitable[None]: ...


# meiva:note
# JSON-RPC over the app-server's stdio transport: one JSON object per line, ids
# correlate replies, and server-initiated requests (approvals) must be answered on
# the same pipe or the turn parks forever. Replies and notifications interleave
# with those requests, so a single reader loop owns dispatch and everything the
# session sees arrives through the two injected handlers.
# meiva:link base/lm/harness/codex/docs/codex.md
class StdioAppServer:
    def __init__(
        self,
        command: Sequence[str],
        *,
        cwd: str | os.PathLike[str],
        environ: Mapping[str, str],
        request_timeout: float = 120.0,
        stderr: int | None = None,
        agent_id: int | None = None,
        max_frame_bytes: int = MAX_FRAME_BYTES,
        oom_score_adj: int | None = None,
        probe_stop: StopPlan | None = None,
    ) -> None:
        self._command = tuple(command)
        self._cwd = str(cwd)
        self._environ = dict(environ)
        self._request_timeout = request_timeout
        self._agent_id = agent_id
        self._stderr = asyncio.subprocess.PIPE if agent_id is not None else stderr
        self._max_frame_bytes = max_frame_bytes
        self._oom_score_adj = oom_score_adj
        self._probe_stop = probe_stop
        self._process: asyncio.subprocess.Process | None = None
        self._io: asyncio.SubprocessTransport | None = None
        self._exited: asyncio.Event | None = None
        self._tasks = asyncio.TaskGroup()
        self._children: set[asyncio.Task[None]] = set()
        self._tasks_entered = False
        self._pending: dict[int, asyncio.Future[Reply]] = {}
        self._next_id = 0
        self._write_lock = asyncio.Lock()
        self._notification_handler: NotificationHandler | None = None
        self._request_handler: RequestHandler | None = None
        self._closed_handler: ClosedHandler | None = None
        self._closed = False
        self._closing = False
        self.stream_end_reason = StreamEndReason.UNKNOWN_EOF

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    # meiva:note
    # The exit status of the CLI child, same three states as everywhere else: None
    # while it runs or when no child was ever started, 0 normal, non-zero abnormal.
    # The session records it on close, after this process has been reaped.
    @property
    def returncode(self) -> int | None:
        return None if self._process is None else self._process.returncode

    @property
    def stderr(self) -> asyncio.StreamReader | None:
        return None if self._process is None else self._process.stderr

    @property
    def closed(self) -> bool:
        return self._closed

    def on_notification(self, handler: NotificationHandler | None) -> None:
        self._notification_handler = handler

    def on_request(self, handler: RequestHandler | None) -> None:
        self._request_handler = handler

    def on_closed(self, handler: ClosedHandler | None) -> None:
        self._closed_handler = handler

    async def start(self) -> None:
        if self._process is not None:
            raise RuntimeError("transport already started")
        loop = asyncio.get_running_loop()
        protocol = _AppServerProtocol(loop)
        kind = ProcessKind.EXTERNAL_CLI if self._probe_stop is None else self._probe_stop.kind
        plan = spawn_plan(kind, harness="codex")
        io, _ = await loop.subprocess_exec(
            lambda: protocol,
            *self._command,
            cwd=self._cwd,
            env=self._environ,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=self._stderr,
            start_new_session=plan.start_new_session,
        )
        self._io = io
        self._exited = protocol.exited
        self._process = asyncio.subprocess.Process(io, protocol, loop)
        _ = apply_process_oom_score_adj(
            self._process.pid, self._oom_score_adj, probe=PsutilChildProbe()
        )
        await self._tasks.__aenter__()
        self._tasks_entered = True
        self._spawn(self._read_loop())
        if self._agent_id is not None and self._process.stderr is not None:
            self._spawn(self._drain_stderr(self._process.stderr, self._agent_id))

    async def request(
        self, method: str, params: RequestParams, *, timeout: float | None = None
    ) -> JsonObject:
        if self._closed:
            raise TransportClosedError(f"transport closed before {method}")
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[Reply] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._write(request_frame(request_id, method, params))
            reply = await asyncio.wait_for(
                future, timeout if timeout is not None else self._request_timeout
            )
        except TimeoutError:
            raise TimeoutError(f"app-server did not answer {method} in time") from None
        finally:
            self._pending.pop(request_id, None)
        outcome = reply.outcome()
        if isinstance(outcome, JsonRpcError):
            raise outcome
        return outcome

    async def notify(self, method: str, params: RequestParams | None = None) -> None:
        await self._write(notification_frame(method, params))

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._closed = True
        try:
            await self._close_process()
        finally:
            if self._io is not None:
                self._io.close()
        children = [task for task in self._children if not task.done()]
        for task in children:
            task.cancel()
        if children:
            await asyncio.gather(*children, return_exceptions=True)
        if self._tasks_entered:
            self._tasks_entered = False
            try:
                await self._tasks.__aexit__(None, None, None)
            except ExceptionGroup as group:
                for error in group.exceptions:
                    if self._closed_handler is not None:
                        self._closed_handler(f"app-server task failed: {error}")
        self._fail_pending("transport closed")

    async def _close_process(self) -> None:
        process, exited = self._process, self._exited
        if process is None or exited is None:
            return
        plan = self._probe_stop
        if plan is None:
            await self._terminate_process(process, exited)
            return
        if process.stdin is not None:
            process.stdin.close()
        _ = await asyncio.to_thread(stop_process, process.pid, plan=plan)

    # meiva:note
    # The graceful stop (decision 2026-12-18, rule 5): end stdin first, then terminate and kill
    # only if the app-server outlives each 5 s grace. Codex app-server 0.166.0 was recorded exiting
    # with status 0 at once on stdin EOF, ending its `unified_exec` commands with it.
    # meiva:link base/lm/harness/docs/background-work.md
    @staticmethod
    async def _terminate_process(
        process: asyncio.subprocess.Process, exited: asyncio.Event
    ) -> None:
        if process.returncode is not None:
            return
        if process.stdin is not None:
            with contextlib.suppress(OSError, RuntimeError):
                process.stdin.close()
            with contextlib.suppress(TimeoutError):
                _ = await asyncio.wait_for(exited.wait(), 5.0)
            if exited.is_set():
                return
        with contextlib.suppress(ProcessLookupError):
            process.terminate()
        try:
            _ = await asyncio.wait_for(exited.wait(), 5.0)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            _ = await exited.wait()

    async def _write(self, message: JsonObject) -> None:
        process = self._process
        if process is None or process.stdin is None or self._closed:
            raise TransportClosedError("app-server is not running")
        payload = encode(message)
        async with self._write_lock:
            process.stdin.write(payload)
            await process.stdin.drain()

    async def _drain_stderr(self, stream: asyncio.StreamReader, agent_id: int) -> None:
        secrets = (self._environ.get(name, "") for name in agent_auth_env_names("codex"))
        with contextlib.suppress(OSError):
            async for line in stderr_lines(stream, secrets=secrets):
                logger.info("codex stderr: {}", line, agent_id=agent_id, harness="codex")

    async def _read_loop(self) -> None:
        if self._process is None or self._process.stdout is None:
            raise RuntimeError("read loop started before the process")
        stdout = self._process.stdout
        try:
            async for line in _iter_frames(stdout, max_frame_bytes=self._max_frame_bytes):
                match classify(line):
                    case ServerRequest() as request:
                        await self._serve(request)
                    case Reply() as reply:
                        self._settle(reply)
                    case Notification() as notification:
                        self._notify(notification)
                    case None:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._shutdown(f"app-server stream failed: {exc}", StreamEndReason.PROTOCOL_ERROR)
            return
        self._shutdown("app-server closed its stdout", eof_reason(self.returncode))

    async def _serve(self, request: ServerRequest) -> None:
        handler = self._request_handler
        if handler is None:
            await self._write(request.refused())
            return
        try:
            answer = handler(request.method, request.params)
            result = await answer if inspect.isawaitable(answer) else answer
        except Exception as exc:
            await self._write(request.failed(exc))
            return
        await self._write(request.answered(result))

    def _settle(self, reply: Reply) -> None:
        future = self._pending.get(reply.request_id)
        if future is not None and not future.done():
            future.set_result(reply)

    def _notify(self, notification: Notification) -> None:
        handler = self._notification_handler
        if handler is not None:
            handler(notification.method, notification.params)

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
            self._shutdown(f"app-server stream failed: {error}", StreamEndReason.PROTOCOL_ERROR)

    def _shutdown(self, reason: str, category: StreamEndReason) -> None:
        if self._closed:
            return
        self._closed = True
        self.stream_end_reason = category
        self._fail_pending(reason)
        if self._closed_handler is not None:
            self._closed_handler(reason)

    def _fail_pending(self, reason: str) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(TransportClosedError(reason))
                future.exception()
        self._pending.clear()
