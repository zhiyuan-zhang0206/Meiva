from __future__ import annotations

import asyncio
import contextlib
import json
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from io import IOBase
from pathlib import Path

from base.api_contracts.harness.arp.events import StreamEnd, StreamEndReason
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.env.harness.owned_tree import (
    OwnedTreeStop,
    capture_owned_tree,
)
from base.host.env.lifecycle import StopOutcome, apply_spawn_nice, stop_process
from base.host.env.process_lifecycle import (
    ProcessKind,
    StopRequest,
    StopTarget,
    spawn_plan,
    stop_plan,
)
from base.lm.harness.process import (
    READ_CHUNK_BYTES,
    ProcessFamily,
    PsutilChildProbe,
    apply_process_oom_score_adj,
    drain_pipe,
    iter_lines,
    stderr_lines,
)
from base.lm.harness.session import ResumeIdentityMismatchError, SessionClosedError
from base.lm.harness.session.acp.frames import validate_envelope
from base.lm.harness.session.mcp_server import StdioMcpServer
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL, ProcessControl

# meiva:link base/lm/harness/session/acp/README.md
MAX_FRAME_BYTES = 256 * 1024 * 1024


STDERR_TAIL_LINES = 40


def _reader_descriptors(io: asyncio.SubprocessTransport) -> Iterator[int]:
    for fd in (1, 2):
        transport = io.get_pipe_transport(fd)
        if (
            transport is not None
            and isinstance(pipe := object_of(transport.get_extra_info, "pipe"), IOBase)
            and not pipe.closed
        ):
            yield pipe.fileno()


async def close_after_exit(
    process: asyncio.subprocess.Process, io: asyncio.SubprocessTransport, *, timeout_s: float
) -> None:
    """Let the event loop collect the exit code, then close the pipes.

    `io.close()` polls the child. If that collects the exit code first, asyncio reports 255.
    """
    with contextlib.suppress(TimeoutError):
        _ = await asyncio.wait_for(process.wait(), timeout=timeout_s)
    io.close()


@dataclass(frozen=True, slots=True)
class StdioMcpToolScope:
    server: StdioMcpServer
    name: str
    permission_input: tuple[tuple[str, str], ...]
    authorize: Callable[[int, str], bool]
    validate_arguments: Callable[[dict[str, object]], bool] | None = None

    def option(self, params: dict[str, object], session_id: str) -> str | None:
        if params.get("sessionId") != session_id:
            return None
        call, options = params.get("toolCall"), params.get("options")
        if not self._matches_call(call) or not is_object_list(options):
            return None
        one_time = [
            choice.get("optionId")
            for choice in options
            if is_object_dict(choice) and choice.get("kind") == "allow_once"
        ]
        if len(one_time) == 1 and isinstance(one_time[0], str) and one_time[0]:
            return one_time[0]
        return None

    def _matches_call(self, call: object) -> bool:
        if not is_object_dict(call):
            return False
        call_id = call.get("toolCallId")
        return (
            call.get("name") == self.name
            and call.get("status", "pending") == "pending"
            and isinstance(call_id, str)
            and bool(call_id)
            and self._matches_input(call.get("rawInput"))
        )

    def _matches_input(self, raw: object) -> bool:
        required = dict(self.permission_input)
        if self.validate_arguments is None:
            return raw == required
        if not is_object_dict(raw) or any(raw.get(key) != value for key, value in required.items()):
            return False
        return self.validate_arguments(
            {key: value for key, value in raw.items() if key not in required}
        )


class TransportClosedError(RuntimeError):
    pass


# meiva:note
# The peer answered a request without a result. `code` is the JSON-RPC error's integer code when
# the answer carries one, so a caller can tell a refused argument from any other failure.
class AcpRequestError(RuntimeError):
    def __init__(self, message: str, *, code: int | None) -> None:
        super().__init__(message)
        self.code = code


class StreamEndError(SessionClosedError):
    def __init__(self, stream_end: StreamEnd, detail: str) -> None:
        super().__init__(detail)
        self.stream_end = stream_end


class AcpTransport:
    def __init__(
        self,
        *,
        cwd: Path,
        environ: Mapping[str, str],
        owner_uid: int,
        process_marker: tuple[str, str],
        settle_seconds: float,
        request_seconds: float,
        executable_label: str,
        max_frame_bytes: int = MAX_FRAME_BYTES,
        oom_score_adj: int | None = None,
        process_control: ProcessControl = SYSTEM_PROCESS_CONTROL,
    ) -> None:
        self._process_control = process_control
        self._cwd = cwd
        self._environ = dict(environ)
        self._owner_uid = owner_uid
        self._process_marker = process_marker
        self._owned: OwnedTreeStop | None = None
        self._close_tried = False
        self._settle_seconds = settle_seconds
        self._request_seconds = request_seconds
        self._label = executable_label
        self._max_frame_bytes = max_frame_bytes
        self._oom_score_adj = oom_score_adj
        self._process: asyncio.subprocess.Process | None = None
        self._stdio: asyncio.SubprocessTransport | None = None
        self._family: ProcessFamily | None = None
        self._returncode: int | None = None
        self.close_isolated: bool | None = None
        self._queue: asyncio.Queue[dict[str, object] | None] = asyncio.Queue()
        self._tasks = asyncio.TaskGroup()
        self._tasks_entered = False
        self._pumps: list[asyncio.Task[None]] = []
        self._stderr: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self._conversation_id: str | None = None
        self._request_id = 0
        self._setup: dict[int, asyncio.Future[dict[str, object]]] = {}
        self._open_request: int | None = None
        self._close_lock = asyncio.Lock()
        self._session_ready = False
        self._stdout_ended = asyncio.Event()
        self._stream_end: tuple[StreamEndReason, str] | None = None
        self._cut_off = False

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @property
    def alive(self) -> bool:
        return self._process is not None and self._process.returncode is None

    @property
    def returncode(self) -> int | None:
        return self._returncode if self._process is None else self._process.returncode

    @property
    def conversation_id(self) -> str | None:
        return self._conversation_id

    @property
    def stderr_tail(self) -> tuple[str, ...]:
        return tuple(self._stderr)

    @property
    def stdout_ended(self) -> bool:
        return self._stdout_ended.is_set()

    @property
    def request_id(self) -> int:
        return self._request_id

    async def start(
        self, argv: Sequence[str], *, secrets: Sequence[str], on_stderr: Callable[[str], None]
    ) -> None:
        if self._process is not None:
            raise RuntimeError("transport already started")
        loop = asyncio.get_running_loop()
        protocol = asyncio.subprocess.SubprocessStreamProtocol(limit=READ_CHUNK_BYTES, loop=loop)
        plan = spawn_plan(ProcessKind.EXTERNAL_CLI, harness="antigravity")
        io, _ = await loop.subprocess_exec(
            lambda: protocol,
            *argv,
            cwd=str(self._cwd),
            env=self._environ,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=plan.start_new_session,
        )
        process = asyncio.subprocess.Process(io, protocol, loop)
        _ = apply_spawn_nice(process.pid, plan)
        self._process = process
        self._stdio = io
        owned = capture_owned_tree(process.pid, process_control=self._process_control)
        self._owned = None if owned is None else OwnedTreeStop(owned, self._process_control)
        self._close_tried = False
        probe = PsutilChildProbe()
        _ = apply_process_oom_score_adj(process.pid, self._oom_score_adj, probe=probe)
        self._family = ProcessFamily(
            process.pid,
            probe,
            uid=self._owner_uid,
            marker=self._process_marker,
            pipe_readers=_reader_descriptors(io),
        )
        if process.stdout is None or process.stderr is None:
            raise RuntimeError(f"{self._label} stdio pipes are not available")
        if not self._tasks_entered:
            _ = await self._tasks.__aenter__()
            self._tasks_entered = True

        self._pumps = [
            self._tasks.create_task(self._pump_stdout(process.stdout)),
            self._tasks.create_task(self._pump_stderr(process.stderr, secrets, on_stderr)),
        ]

    async def initialize(self) -> dict[str, object]:
        result = await self.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        version = result.get("protocolVersion")
        if type(version) is not int or version != 1:
            raise RuntimeError(f"{self._label} does not support ACP protocol version 1")
        return result

    def _open_params(
        self,
        *,
        session_id: str | None = None,
        mcp_servers: tuple[StdioMcpServer, ...] = (),
        metadata: dict[str, object] | None = None,
    ) -> dict[str, object]:
        params: dict[str, object] = {
            "cwd": str(self._cwd),
            "mcpServers": [server.as_wire() for server in mcp_servers],
        }
        if session_id is not None:
            params["sessionId"] = session_id
        if metadata is not None:
            params["_meta"] = metadata
        return params

    async def open_session(
        self,
        *,
        resume: str | None,
        mcp_servers: tuple[StdioMcpServer, ...] = (),
        metadata: dict[str, object] | None = None,
    ) -> str:
        params = self._open_params(session_id=resume, mcp_servers=mcp_servers, metadata=metadata)
        result = await self.request("session/load" if resume else "session/new", params)
        session_id = result.get("sessionId", resume)
        if not isinstance(session_id, str) or not session_id:
            raise RuntimeError(f"{self._label} returned an unexpected ACP session id")
        if resume is not None and session_id != resume:
            raise ResumeIdentityMismatchError(f"{self._label} opened another ACP session")
        self._conversation_id = session_id
        return session_id

    async def fork_session(
        self,
        *,
        source: str,
        mcp_servers: tuple[StdioMcpServer, ...] = (),
        metadata: dict[str, object] | None = None,
    ) -> str:
        params = self._open_params(session_id=source, mcp_servers=mcp_servers, metadata=metadata)
        result = await self.request("session/fork", params)
        session_id = result.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise RuntimeError(f"{self._label} returned an unexpected ACP session id")
        if session_id == source:
            raise RuntimeError(f"{self._label} forked into its source ACP session")
        self._conversation_id = session_id
        return session_id

    async def wait_for_exit(self) -> None:
        process = self._require_process()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(self._settle_seconds):
                await process.wait()
                _ = await asyncio.wait(self._pumps)

    async def request(self, method: str, params: dict[str, object]) -> dict[str, object]:
        request_id = self.next_request_id()
        future: asyncio.Future[dict[str, object]] = asyncio.get_running_loop().create_future()
        self._setup[request_id] = future
        if method in ("session/load", "session/new", "session/fork"):
            self._open_request = request_id
        try:
            async with asyncio.timeout(self._request_seconds):
                self._write({"id": request_id, "method": method, "params": params})
                await self.flush()
                response = await future
        except TimeoutError as exc:
            raise TimeoutError(
                f"{self._label} ACP {method}: no answer in {self._request_seconds:g} s"
            ) from exc
        finally:
            del self._setup[request_id]
        result = response.get("result")
        if is_object_dict(result):
            return result
        error = response.get("error")
        code = error.get("code") if is_object_dict(error) else None
        raise AcpRequestError(
            f"{self._label} ACP {method} failed: {error!r}",
            code=code if type(code) is int else None,
        )

    def next_request_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def prompt(
        self,
        request_id: int,
        blocks: Sequence[Mapping[str, object]],
        *,
        before_write: Callable[[], None],
    ) -> None:
        self._write(
            {
                "id": request_id,
                "method": "session/prompt",
                "params": {"sessionId": self._conversation_id, "prompt": list(blocks)},
            },
            before_write=before_write,
        )

    def cancel(self) -> None:
        self._write({"method": "session/cancel", "params": {"sessionId": self._conversation_id}})

    def respond(self, request_id: int | str, result: dict[str, object]) -> None:
        self._write({"id": request_id, "result": result})

    def respond_error(self, request_id: int | str) -> None:
        self._write({"id": request_id, "error": {"code": -32601, "message": "Method not found"}})

    def _write(
        self, payload: dict[str, object], *, before_write: Callable[[], None] | None = None
    ) -> None:
        stream = self._require_process().stdin
        if stream is None or stream.is_closing() or not self.alive or self.stdout_ended:
            raise TransportClosedError(f"{self._label} ACP stream is closed")
        data = (json.dumps({"jsonrpc": "2.0", **payload}) + "\n").encode()
        if before_write is not None:
            before_write()
        stream.write(data)

    async def flush(self) -> None:
        stream = self._require_process().stdin
        if stream is None:
            raise TransportClosedError(f"{self._label} stdin is missing")
        await stream.drain()

    def buffered_events(self) -> tuple[dict[str, object], ...]:
        frames: list[dict[str, object]] = []
        while not self._queue.empty():
            frame = self._queue.get_nowait()
            if frame is None:
                self._queue.put_nowait(None)
                break
            frames.append(frame)
        return tuple(frames)

    def observe_children(self) -> None:
        if self._family is not None:
            self._family.observe()

    async def close(self, *, broken: bool = False) -> None:
        async with self._close_lock:
            await self._close_process(broken=broken)

    async def _close_process(self, *, broken: bool) -> None:
        """Stop the processes and close the streams. When a process is left, this raises, and the
        next call stops what is left."""
        process, io = self._process, self._stdio
        if process is None and self._family is None:
            return
        try:
            await self._stop_processes(process, broken=broken)
        finally:
            if process is not None and io is not None:
                await close_after_exit(process, io, timeout_s=self._settle_seconds)
                await self._close_streams(process)
        self.close_isolated = self._owned is not None and self._returncode is not None

    async def _stop_processes(
        self, process: asyncio.subprocess.Process | None, *, broken: bool
    ) -> None:
        retry, self._close_tried = self._close_tried, True
        family = self._family
        stdin = None if process is None else process.stdin
        loop = asyncio.get_running_loop()
        plan = stop_plan(ProcessKind.EXTERNAL_CLI, harness="antigravity")

        def eof() -> None:
            if stdin is not None:
                _ = loop.call_soon_threadsafe(stdin.close)

        if family is not None:
            family.observe()
        if self._owned is not None:
            await asyncio.to_thread(
                self._owned.attempt,
                plan=plan,
                # An unusable ACP stream can have a full stdin buffer. EOF
                # would wait behind those writes, so retire the owned session directly.
                request=None if broken else eof,
            )
        if family is not None:
            family.observe_session(include_marked=broken, retry=retry)
            await self._stop_observed(family)
            family.close()
            self._family = None

    @staticmethod
    async def _stop_observed(family: ProcessFamily) -> None:
        members = family.owned()
        if not members:
            return
        plan = replace(
            stop_plan(ProcessKind.EXTERNAL_CLI, harness="antigravity"),
            request=StopRequest.NONE,
            target=StopTarget.OBSERVED_TREE,
        )
        result = await asyncio.to_thread(stop_process, family.root_pid, plan=plan, observed=members)
        if result.outcome is StopOutcome.SURVIVED:
            raise RuntimeError(f"Antigravity descendants did not stop: {result.survivors}")

    async def _close_streams(self, process: asyncio.subprocess.Process) -> None:
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=self._settle_seconds)
        finally:
            for pump in self._pumps:
                pump.cancel()
            self._pumps = []
            if self._tasks_entered:
                self._tasks_entered = False
                with contextlib.suppress(ExceptionGroup):
                    await self._tasks.__aexit__(None, None, None)
            self._returncode = process.returncode
            self._process = None
            self._stdio = None
            self._queue.put_nowait(None)

    async def events(self) -> AsyncIterator[dict[str, object]]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def wait_stdout_end(self) -> None:
        _ = await self._stdout_ended.wait()

    async def watch_stdout(self) -> bool:
        if self.stdout_ended:
            return False
        if self.alive:
            return True
        try:
            await asyncio.wait_for(self.wait_stdout_end(), self._settle_seconds)
        except TimeoutError:
            self._stream_end = (
                StreamEndReason.PROCESS_ERROR,
                f"{self._label} process exited ({self.returncode}) with stdout still open",
            )
            self._queue.put_nowait(None)
        return False

    async def stream_end(self) -> StreamEndError:
        reason, detail = self._stream_end or (
            StreamEndReason.PROCESS_ERROR,
            f"{self._label} ACP stream closed without EOF",
        )
        if reason is not StreamEndReason.CLEAN_EOF and not self._cut_off:
            return StreamEndError(StreamEnd(reason), detail)
        process = self._require_process()
        if process.returncode is None:
            with contextlib.suppress(TimeoutError):
                _ = await asyncio.wait_for(process.wait(), self._settle_seconds)
        code = process.returncode
        if code == 0 or (code is None and self._cut_off):
            return StreamEndError(StreamEnd(reason), detail)
        return StreamEndError(
            StreamEnd(StreamEndReason.PROCESS_ERROR), f"{detail} (process exit code: {code})"
        )

    async def _pump_stdout(self, stream: asyncio.StreamReader) -> None:
        try:
            async for line in iter_lines(stream, max_frame_bytes=self._max_frame_bytes):
                if not line.strip():
                    continue
                event = object_of(json.loads, line)
                self._route(event)
        except (ValueError, RecursionError) as exc:
            detail = f"invalid ACP frame: {exc}"
            # A process that dies while it writes leaves such a frame last; its exit is the reason.
            self._cut_off = stream.at_eof()
            self._stderr.append(detail)
            self._stream_end = (StreamEndReason.PROTOCOL_ERROR, detail)
        except (TransportClosedError, OSError) as exc:
            self._stream_end = (
                StreamEndReason.PROCESS_ERROR,
                f"{self._label} ACP stream failed: {exc}",
            )
        else:
            self._stream_end = (StreamEndReason.CLEAN_EOF, f"{self._label} ACP stream ended")
        finally:
            self._stdout_ended.set()
            for future in self._setup.values():
                if not future.done():
                    detail = (
                        self._stream_end[1]
                        if self._stream_end
                        else f"{self._label} ACP stream closed"
                    )
                    future.set_exception(TransportClosedError(detail))
            self._queue.put_nowait(None)
        await drain_pipe(stream)

    def _route(self, payload: object) -> None:
        event = validate_envelope(payload)
        request_id = event.get("id")
        method = event.get("method")
        if method is None and type(request_id) is int:
            setup = self._setup.get(request_id)
            if setup is not None:
                if not setup.done():
                    if request_id == self._open_request and "result" in event:
                        self._session_ready = True
                    setup.set_result(event)
                return
        # meiva:link base/lm/harness/session/acp/README.md
        if self._session_ready:
            self._queue.put_nowait(event)
        elif method is not None and isinstance(request_id, (int, str)):
            # The peer can be gone by now, and the frames it wrote after this one still count.
            with contextlib.suppress(TransportClosedError):
                self.respond_error(request_id)

    async def _pump_stderr(
        self, stream: asyncio.StreamReader, secrets: Sequence[str], on_stderr: Callable[[str], None]
    ) -> None:
        with contextlib.suppress(OSError):
            async for text in stderr_lines(stream, secrets=secrets):
                self._stderr.append(text)
                on_stderr(text)

    def _require_process(self) -> asyncio.subprocess.Process:
        if self._process is None:
            raise TransportClosedError(f"{self._label} transport is not started")
        return self._process
