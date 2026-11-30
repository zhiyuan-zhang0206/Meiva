from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import signal
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.env.harness_binaries import resolve_harness_binary
from base.lm.harness.antigravity.acp import validate_envelope
from base.lm.harness.antigravity.config import MINIMUM_ACP_VERSION, AntigravityConfig
from base.lm.harness.antigravity.rpc import (
    LIVE_SUBMIT_TIMEOUT_SECONDS,
    AntigravityServer,
    antigravity_rpc_async,
    find_process_rpc_server,
    first_live_descendant,
    probe_descendant,
    read_trajectory,
)
from base.lm.harness.antigravity.timing_store import store_timings
from base.lm.harness.antigravity.trajectory import (
    Trajectory,
    descendant_ids,
    is_unkilled_descendant,
    trajectory_summaries,
)
from base.lm.harness.antigravity.transcript.window import session_file
from base.lm.harness.cancel import CancelReport, Sweep, observed_cancel
from base.lm.harness.events import SessionFailed, StreamEnd, StreamEndReason
from base.lm.harness.process import (
    READ_CHUNK_BYTES,
    ChildProbe,
    ProcessFamily,
    PsutilChildProbe,
    WaitClock,
    drain_pipe,
    iter_lines,
    stderr_lines,
    wait_gone,
)
from base.lm.harness.session import SessionClosedError
from base.log import logger

# meiva:note
# A single NDJSON line can carry a large tool result or accumulated turn state;
# chunked 64 KiB reads assemble lines without `StreamReader.readline()`'s 8 MiB
# separator limit while capping one frame at 256 MiB so an unterminated stream
# from a wedged child cannot grow memory without bound.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md
MAX_FRAME_BYTES = 256 * 1024 * 1024


CANCEL_POLL_SECONDS = 0.02
STDERR_TAIL_LINES = 40


def _permission_outcome(params: dict[str, object]) -> dict[str, object]:
    options = params.get("options")
    if is_object_list(options):
        for kind in ("reject_once", "reject_always"):
            for option in options:
                if is_object_dict(option) and option.get("kind") == kind:
                    option_id = option.get("optionId")
                    if isinstance(option_id, str):
                        return {"outcome": {"outcome": "selected", "optionId": option_id}}
    return {"outcome": {"outcome": "cancelled"}}


class TransportClosedError(RuntimeError):
    pass


class StreamEndError(SessionClosedError):
    def __init__(self, stream_end: StreamEnd, detail: str) -> None:
        super().__init__(detail)
        self.stream_end = stream_end


type WaitKey = tuple[str | None, int, int]


@dataclass(frozen=True, slots=True)
class WaitSample:
    key: WaitKey
    observed: float
    expires: float
    confirmed: bool


class AgyTransport:
    def __init__(
        self,
        config: AntigravityConfig,
        *,
        environ: Mapping[str, str],
        owner_uid: int,
        generation_id: str,
        clock: WaitClock,
        max_frame_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        if not generation_id:
            raise ValueError("an ACP transport requires a process generation ID")
        self._config = config
        self._clock = clock
        self._max_frame_bytes = max_frame_bytes
        self._environ = dict(environ)
        self._owner_uid = owner_uid
        self._process_marker = ("MEIVA_AGY_GEN_ID", generation_id)
        csrf_seed = self._environ.get("MEIVA_HARNESS_HANDLE") or str(config.cwd)
        self._csrf_token = (
            self._environ.get("ANTIGRAVITY_SERVER_CSRF_TOKEN", "").strip()
            or hashlib.sha256(csrf_seed.encode("utf-8")).hexdigest()[:32]
        )
        self._environ["ANTIGRAVITY_SERVER_CSRF_TOKEN"] = self._csrf_token
        self._environ[self._process_marker[0]] = self._process_marker[1]
        self._process: asyncio.subprocess.Process | None = None
        self._stdio: asyncio.SubprocessTransport | None = None
        self._family: ProcessFamily | None = None
        self._returncode: int | None = None
        self.close_isolated: bool | None = None
        self._agent_id: int | None = None
        self._spawn_ms = 0.0
        self._queue: asyncio.Queue[dict[str, object] | None] = asyncio.Queue()
        self._tasks = asyncio.TaskGroup()
        self._tasks_entered = False
        self._pumps: list[asyncio.Task[None]] = []
        self._stderr: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self._conversation_id: str | None = None
        self._request_id = 0
        self._setup: dict[int, asyncio.Future[dict[str, object]]] = {}
        self._live_request: int | None = None
        self._close_lock = asyncio.Lock()
        self._session_ready = False
        self._stdout_ended = asyncio.Event()
        self._eof_at: float | None = None
        self._closing = False
        self._stream_end: tuple[StreamEndReason, str] | None = None
        self._rpc_server: AntigravityServer | None = None
        self._last_live_descendant: tuple[str, str] | None = None
        self._background_epoch = 0
        self._background_sample: WaitSample | None = None
        self._parent_sample: WaitSample | None = None
        self._watchdog_tasks: asyncio.TaskGroup | None = None
        self._wait_probe: asyncio.Task[None] | None = None

    @classmethod
    def create(
        cls,
        config: AntigravityConfig,
        *,
        environ: Mapping[str, str],
        owner_uid: int,
        generation_id: str,
        clock: WaitClock,
    ) -> AgyTransport:
        resolved = resolve_harness_binary(config.executable[0], path_env=environ.get("PATH"))
        config = replace(config, executable=(resolved, *config.executable[1:]))
        return cls(
            config, environ=environ, owner_uid=owner_uid, generation_id=generation_id, clock=clock
        )

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @property
    def alive(self) -> bool:
        return self._process is not None and self._process.returncode is None

    # meiva:note
    # The exit status of the CLI child, same three states as everywhere else: None
    # while it runs or when no child was ever started, 0 normal, non-zero abnormal.
    # The session records it on close, after this process has been reaped.
    def stream_failure(self, error: BaseException, *, generation: int) -> SessionFailed:
        end = (
            error.stream_end
            if isinstance(error, StreamEndError)
            else StreamEnd(StreamEndReason.PROTOCOL_ERROR)
        )
        return SessionFailed(
            str(error), replace(end, generation=generation, exit_code=self.returncode)
        )

    @property
    def returncode(self) -> int | None:
        return self._returncode if self._process is None else self._process.returncode

    @property
    def conversation_id(self) -> str | None:
        return self._conversation_id

    @property
    def stderr_tail(self) -> tuple[str, ...]:
        return tuple(self._stderr)

    async def start(self, *, agent_id: int | None = None) -> None:
        if self._process is not None:
            raise RuntimeError("transport already started")
        started = self._clock.monotonic()
        self._agent_id = agent_id
        argv = self._config.command()
        loop = asyncio.get_running_loop()
        protocol = asyncio.subprocess.SubprocessStreamProtocol(limit=READ_CHUNK_BYTES, loop=loop)
        io, _ = await loop.subprocess_exec(
            lambda: protocol,
            *argv,
            cwd=str(self._config.cwd),
            env=self._environ,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        process = asyncio.subprocess.Process(io, protocol, loop)
        self._process = process
        self._stdio = io
        self._family = ProcessFamily(
            process.pid, PsutilChildProbe(), uid=self._owner_uid, marker=self._process_marker
        )
        if process.stdout is None or process.stderr is None:
            raise RuntimeError("agy stdio pipes are not available")
        if not self._tasks_entered:
            _ = await self._tasks.__aenter__()
            self._tasks_entered = True
            self._watchdog_tasks = await asyncio.TaskGroup().__aenter__()
        self._pumps = [
            self._tasks.create_task(self._pump_stdout(process.stdout)),
            self._tasks.create_task(self._pump_stderr(process.stderr, agent_id=agent_id)),
        ]

        self._spawn_ms = (self._clock.monotonic() - started) * 1000

    async def open_session(self, *, resume: str | None) -> str:
        opening = self._clock.monotonic()
        try:
            initialized = await self._request(
                "initialize", {"protocolVersion": 1, "clientCapabilities": {}}
            )
        except (TransportClosedError, OSError) as exc:
            raise await self._startup_error(exc) from exc
        self._require_acp_version(initialized)
        initialized_at = self._clock.monotonic()
        params: dict[str, object] = {"cwd": str(self._config.cwd), "mcpServers": []}
        if resume is not None:
            params["sessionId"] = resume
        result = await self._request("session/load" if resume else "session/new", params)
        # session/load can omit sessionId and sends historical updates before the response.
        session_id = result.get("sessionId", resume)
        if not isinstance(session_id, str) or not session_id or (resume and session_id != resume):
            raise RuntimeError("agy returned an unexpected ACP session id")
        self._conversation_id = session_id
        opened_at = self._clock.monotonic()
        _ = await self._request(
            "session/set_model", {"sessionId": session_id, "modelId": self._config.model}
        )
        configured_at = self._clock.monotonic()
        logger.info(
            "Antigravity ACP startup completed",
            event="agy_acp_startup",
            agent_id=self._agent_id if self._agent_id is not None else "-",
            harness="antigravity",
            resumed=resume is not None,
            spawn_ms=self._spawn_ms,
            initialize_ms=(initialized_at - opening) * 1000,
            open_session_ms=(opened_at - initialized_at) * 1000,
            set_model_ms=(configured_at - opened_at) * 1000,
            total_ms=self._spawn_ms + (configured_at - opening) * 1000,
        )
        return session_id

    async def _startup_error(self, error: BaseException) -> TransportClosedError:
        process = self._require_process()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(self._config.cancel_settle_seconds):
                await process.wait()
                _ = await asyncio.wait(self._pumps)
        minimum = ".".join(map(str, MINIMUM_ACP_VERSION))
        stderr = "\n".join(self.stderr_tail)
        return TransportClosedError(
            f"agy ACP startup failed (requires agy {minimum} or later, exit={process.returncode}): "
            f"{error}\n{stderr}"
        )

    def _require_acp_version(self, initialized: dict[str, object]) -> None:
        if initialized.get("protocolVersion") != 1:
            raise RuntimeError("agy does not support ACP protocol version 1")
        info = initialized.get("agentInfo")
        version = info.get("version") if is_object_dict(info) else None
        match = (
            re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:\+.+)?", version)
            if isinstance(version, str)
            else None
        )
        if match is None or tuple(map(int, match.groups())) < MINIMUM_ACP_VERSION:
            minimum = ".".join(map(str, MINIMUM_ACP_VERSION))
            raise RuntimeError(
                f"lossless ACP steering requires agy {minimum} or later, got {version!r}"
            )

    async def _request(self, method: str, params: dict[str, object]) -> dict[str, object]:
        request_id = self.next_request_id()
        future: asyncio.Future[dict[str, object]] = asyncio.get_running_loop().create_future()
        self._setup[request_id] = future
        if method in ("session/load", "session/new"):
            self._live_request = request_id
        try:
            async with asyncio.timeout(self._config.startup_request_seconds):
                self._write({"id": request_id, "method": method, "params": params})
                await self.flush()
                response = await future
        finally:
            del self._setup[request_id]
        result = response.get("result")
        if not is_object_dict(result):
            raise RuntimeError(f"agy ACP {method} failed: {response.get('error')!r}")
        return result

    def next_request_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def prompt(
        self, request_id: int, blocks: list[dict[str, str]], *, before_write: Callable[[], None]
    ) -> None:
        self._write(
            {
                "id": request_id,
                "method": "session/prompt",
                "params": {"sessionId": self._conversation_id, "prompt": blocks},
            },
            before_write=before_write,
        )

    def cancel(self) -> None:
        self.invalidate_background_wait()
        self._write({"method": "session/cancel", "params": {"sessionId": self._conversation_id}})

    async def report_cancel(
        self,
        probe: ChildProbe,
        observed: Mapping[int, str],
        spawned: Mapping[int, str],
        *,
        turn_id: str,
        interrupt_ms: float,
        pid: int,
    ) -> CancelReport:
        gone, waited_ms = await wait_gone(
            probe,
            spawned,
            timeout_seconds=self._config.cancel_settle_seconds,
            poll_seconds=CANCEL_POLL_SECONDS,
            clock=self._clock,
        )
        return observed_cancel(
            turn_id=turn_id,
            interrupt_ms=interrupt_ms,
            pid=pid,
            cli_alive=self.alive,
            sweep=Sweep(
                observed,
                spawned,
                gone,
                waited_ms,
                tuple(child for child in spawned if probe.is_alive(child)),
            ),
        )

    def reject_permission(self, request_id: int | str, params: dict[str, object]) -> None:
        self._write({"id": request_id, "result": _permission_outcome(params)})

    def respond_error(self, request_id: int | str) -> None:
        self._write({"id": request_id, "error": {"code": -32601, "message": "Method not found"}})

    def _write(
        self, payload: dict[str, object], *, before_write: Callable[[], None] | None = None
    ) -> None:
        stream = self._require_process().stdin
        if stream is None or stream.is_closing() or not self.alive or self.stdout_ended:
            raise TransportClosedError("agy ACP stream is closed")
        data = (json.dumps({"jsonrpc": "2.0", **payload}) + "\n").encode()
        if before_write is not None:
            before_write()
        stream.write(data)

    async def flush(self) -> None:
        stream = self._require_process().stdin
        if stream is None:
            raise TransportClosedError("agy stdin is missing")
        await stream.drain()

    async def flush_prompt(self) -> None:
        async with asyncio.timeout(self._config.prompt_write_seconds):
            await self.flush()

    def buffered_events(self) -> tuple[dict[str, object], ...]:
        frames: list[dict[str, object]] = []
        while not self._queue.empty():
            frame = self._queue.get_nowait()
            if frame is None:
                self._queue.put_nowait(None)
                break
            frames.append(frame)
        return tuple(frames)

    def _timing_record(self, conversation_id: str | None = None) -> Path | None:
        target = conversation_id or self._conversation_id
        if not target or not self._environ.get("HOME"):
            return None
        return session_file(self._environ, target)

    def has_timing_record(self, *, conversation_id: str | None = None) -> bool:
        try:
            return self._timing_record(conversation_id) is not None
        except OSError:
            return False

    # meiva:note
    # The live state of the conversation: `GetCascadeTrajectory` exposes both the top-level run status
    # and child-step statuses while stdout is silent. An unexpected shape raises `AgyInterfaceError`.
    async def trajectory(self, *, conversation_id: str | None = None) -> Trajectory:
        server, target_conversation = await self._rpc_target(conversation_id)
        trajectory = await read_trajectory(server, target_conversation)
        try:
            record = self._timing_record(target_conversation)
            if record is not None:
                await asyncio.to_thread(store_timings, record, trajectory)
        except OSError:
            logger.opt(exception=True).warning(
                "native timing record could not be located; provider execution is unchanged",
                event="harness_timing_record_unavailable",
            )
        return trajectory

    def invalidate_background_wait(self) -> None:
        self._background_epoch += 1
        self._background_sample = self._parent_sample = None

    def _wait_key(self) -> WaitKey:
        return self._conversation_id, self._request_id, self._background_epoch

    def _current_sample(
        self, sample: WaitSample | None, key: WaitKey, *, at: float | None = None
    ) -> WaitSample | None:
        now = self._clock.monotonic() if at is None else at
        return (
            sample
            if sample is not None and sample.key == key and sample.observed <= now < sample.expires
            else None
        )

    def confirmed_background_wait(self, *, at: float | None = None) -> bool:
        sample = self._current_sample(self._background_sample, self._wait_key(), at=at)
        return sample is not None and sample.confirmed

    async def foreground_idle(self) -> bool:
        return await self.foreground_idle_sample() is not None

    async def foreground_idle_sample(self) -> WaitSample | None:
        sample = await self._sample_wait(scheduled_until=None)
        return sample if sample is not None and sample.confirmed else None

    async def background_wait(self, scheduled_until: Callable[[], float | None]) -> bool:
        sample = await self._sample_wait(scheduled_until=scheduled_until)
        return sample is not None and sample.confirmed

    async def _sample_wait(
        self, *, scheduled_until: Callable[[], float | None] | None
    ) -> WaitSample | None:
        key, tasks = self._wait_key(), self._watchdog_tasks
        if tasks is None:
            return None
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(LIVE_SUBMIT_TIMEOUT_SECONDS):
                for _ in range(2):
                    if not self._probe_current(key):
                        return None
                    sample = (
                        self._parent_sample if scheduled_until is None else self._background_sample
                    )
                    if (current := self._current_sample(sample, key)) is not None:
                        return current
                    if self._wait_probe is None or self._wait_probe.done():
                        self._wait_probe = tasks.create_task(self._probe_wait(key, scheduled_until))
                        _ = await asyncio.wait((self._wait_probe,))
                        break
                    _ = await asyncio.wait((self._wait_probe,))
        sample = self._parent_sample if scheduled_until is None else self._background_sample
        return self._current_sample(sample, key) if self._probe_current(key) else None

    # meiva:link base/lm/harness/antigravity/docs/antigravity.md
    async def _probe_wait(
        self, key: WaitKey, scheduled_until: Callable[[], float | None] | None
    ) -> None:
        target = key[0]
        until = None
        parent = None
        try:
            async with asyncio.timeout(LIVE_SUBMIT_TIMEOUT_SECONDS):
                server, target = await self._rpc_target(target)
                parent = await read_trajectory(server, target)
                if self._probe_current(key):
                    idle = parent.is_idle_without_planner()
                    self._remember_parent(key, idle=idle)
                    if idle and scheduled_until is not None:
                        until = await self._parked_until(
                            key, server, target, parent, scheduled_until
                        )
        except Exception as exc:
            if parent is None and self._probe_current(key):
                self._remember_parent(key, idle=False)
            if isinstance(exc, (OSError, RuntimeError, ValueError)):
                logger.opt(exception=True).debug("Antigravity trajectory probe failed")
            else:
                logger.opt(exception=True).warning(
                    "Unexpected Antigravity trajectory probe failure"
                )
        if scheduled_until is not None and self._probe_current(key):
            observed = self._clock.monotonic()
            expires = observed + self._config.background_wait_probe_interval_seconds
            self._background_sample = WaitSample(
                key,
                observed,
                min(until, expires) if until is not None else expires,
                until is not None,
            )

    def _probe_current(self, key: WaitKey) -> bool:
        return (
            not self._closing and self.alive and not self.stdout_ended and key == self._wait_key()
        )

    def _remember_parent(self, key: WaitKey, *, idle: bool) -> None:
        observed = self._clock.monotonic()
        expires = observed + self._config.background_wait_probe_interval_seconds
        self._parent_sample = WaitSample(key, observed, expires, idle)
        if not idle:
            self._background_sample = None

    async def _parked_until(
        self,
        key: WaitKey,
        server: AntigravityServer,
        target: str,
        parent: Trajectory,
        scheduled_until: Callable[[], float | None],
    ) -> float | None:
        if parent.is_reactive_background_idle():
            return float("inf")
        if (until := scheduled_until()) is not None:
            return until
        if not await self._has_live_descendant(key, server, target) or not self._probe_current(key):
            return None
        parent = await read_trajectory(server, target)
        if not self._probe_current(key):
            return None
        idle = parent.is_idle_without_planner()
        self._remember_parent(key, idle=idle)
        return float("inf") if idle else None

    async def _has_live_descendant(
        self, key: WaitKey, server: AntigravityServer, parent: str
    ) -> bool:
        cached = self._last_live_descendant
        self._last_live_descendant = None
        summaries = trajectory_summaries(
            await antigravity_rpc_async("GetAllCascadeTrajectories", {}, server=server)
        )
        previous = (
            cached[1]
            if cached is not None
            and cached[0] == parent
            and is_unkilled_descendant(summaries, parent, cached[1])
            else None
        )
        timeout = self._config.descendant_rpc_timeout_seconds
        if not self._probe_current(key):
            return False
        if previous is not None and await probe_descendant(server, previous, timeout):
            child = previous
        elif self._probe_current(key):
            child = await first_live_descendant(
                server,
                descendant_ids(
                    summaries, parent, self._config.max_idle_descendant_probes, skip=previous
                ),
                concurrency=self._config.descendant_rpc_concurrency,
                timeout=timeout,
                current=lambda: self._probe_current(key),
            )
        else:
            return False
        if child is None or not self._probe_current(key):
            return False
        self._last_live_descendant = (parent, child)
        return True

    async def _rpc_target(self, conversation_id: str | None) -> tuple[AntigravityServer, str]:
        process = self._require_process()
        if process.returncode is not None:
            raise TransportClosedError("agy is not running")
        target_conversation = conversation_id or self._conversation_id
        if process.returncode is not None or not target_conversation:
            raise TransportClosedError("agy is not running")
        server = self._rpc_server
        if server is None:
            server = await self._discover_rpc_server(process.pid)
            self._rpc_server = server
        return server, target_conversation

    async def _discover_rpc_server(self, pid: int) -> AntigravityServer:
        try:
            async with asyncio.timeout(LIVE_SUBMIT_TIMEOUT_SECONDS):
                while self.alive and not self._closing:
                    server = await find_process_rpc_server(pid, self._csrf_token)
                    if server is not None:
                        return server
                    await asyncio.sleep(CANCEL_POLL_SECONDS)
        except TimeoutError as exc:
            raise RuntimeError(
                f"No Antigravity Connect RPC endpoint responded for process {pid}"
            ) from exc
        raise TransportClosedError("agy is not running")

    def observe_children(self) -> None:
        if self._family is not None:
            self._family.observe()

    async def close(self, *, broken: bool = False, agent_id: int | None = None) -> None:
        async with self._close_lock:
            self._closing = True
            try:
                if (probe := self._wait_probe) is not None:
                    _ = probe.cancel()
                if (tasks := self._watchdog_tasks) is not None:
                    self._watchdog_tasks = None
                    _ = await tasks.__aexit__(None, None, None)
            finally:
                await self._close_process(broken=broken, agent_id=agent_id)

    async def _close_process(self, *, broken: bool, agent_id: int | None) -> None:
        process, io, family = self._process, self._stdio, self._family
        try:
            if process is not None and io is not None:
                try:
                    if family is not None:
                        family.observe()
                    if not broken:
                        await self._request_exit(process)
                finally:
                    stdin = io.get_pipe_transport(0)
                    if isinstance(stdin, asyncio.WriteTransport) and not stdin.is_closing():
                        stdin.abort()
                    io.close()
                    try:
                        if family is not None:
                            family.observe_session(include_marked=broken)
                            family.kill()
                    finally:
                        await self._close_streams(process)
        finally:
            if family is not None:
                observed_root = await family.settle(
                    harness="antigravity",
                    include_marked=broken,
                    agent_id=agent_id,
                    timeout=self._config.cancel_settle_seconds,
                    clock=self._clock,
                    poll_seconds=CANCEL_POLL_SECONDS,
                )
                self.close_isolated = (
                    True if observed_root and self._returncode is not None else None
                )
                self._family = None

    async def _request_exit(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.send_signal(signal.SIGINT)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=self._config.cancel_settle_seconds)

    async def _close_streams(self, process: asyncio.subprocess.Process) -> None:
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=self._config.cancel_settle_seconds)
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
            self._rpc_server = None
            self._last_live_descendant = None
            self.invalidate_background_wait()
            self._queue.put_nowait(None)

    async def events(self) -> AsyncIterator[dict[str, object]]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    @property
    def stdout_ended(self) -> bool:
        return self._stdout_ended.is_set()

    async def watch_stdout(self) -> bool:
        if self.stdout_ended:
            return False
        if self.alive:
            return True
        try:
            await asyncio.wait_for(self._stdout_ended.wait(), self._config.cancel_settle_seconds)
        except TimeoutError:
            self._stream_end = (
                StreamEndReason.PROCESS_ERROR,
                f"agy process exited ({self.returncode}) with stdout still open",
            )
            self._queue.put_nowait(None)
        return False

    async def stream_end(self, *, parked_turn_id: str | None) -> StreamEndError:
        reason, detail = self._stream_end or (
            StreamEndReason.PROCESS_ERROR,
            "agy ACP stream closed without EOF",
        )
        if reason is not StreamEndReason.CLEAN_EOF:
            return StreamEndError(StreamEnd(reason), detail)
        parked = (
            parked_turn_id
            if self._eof_at is not None and self.confirmed_background_wait(at=self._eof_at)
            else None
        )
        process = self._require_process()
        if process.returncode is None:
            with contextlib.suppress(TimeoutError):
                _ = await asyncio.wait_for(process.wait(), self._config.cancel_settle_seconds)
        if (code := process.returncode) == 0:
            return StreamEndError(StreamEnd(reason, parked), detail)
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
        except ValueError as exc:
            detail = f"invalid ACP frame: {exc}"
            self._stderr.append(detail)
            self._stream_end = (StreamEndReason.PROTOCOL_ERROR, detail)
        except (TransportClosedError, OSError) as exc:
            self._stream_end = (StreamEndReason.PROCESS_ERROR, f"agy ACP stream failed: {exc}")
        else:
            self._eof_at = self._clock.monotonic()
            self._stream_end = (StreamEndReason.CLEAN_EOF, "agy ACP stream ended")
        finally:
            self._stdout_ended.set()
            for future in self._setup.values():
                if not future.done():
                    detail = self._stream_end[1] if self._stream_end else "agy ACP stream closed"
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
                    if request_id == self._live_request and "result" in event:
                        self._session_ready = True
                    setup.set_result(event)
                return
        if self._session_ready:
            self._queue.put_nowait(event)
        elif method is not None and isinstance(request_id, (int, str)):
            self.respond_error(request_id)

    async def _pump_stderr(self, stream: asyncio.StreamReader, *, agent_id: int | None) -> None:
        with contextlib.suppress(OSError):
            secrets = (self._csrf_token, self._environ.get("MEIVA_HARNESS_HANDLE", ""))
            async for text in stderr_lines(stream, secrets=secrets):
                self._stderr.append(text)
                if agent_id is not None:
                    logger.info(
                        "antigravity stderr: {}", text, agent_id=agent_id, harness="antigravity"
                    )

    def _require_process(self) -> asyncio.subprocess.Process:
        if self._process is None:
            raise TransportClosedError("agy transport is not started")
        return self._process
