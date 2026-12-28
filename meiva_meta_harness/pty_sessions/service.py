# meiva:note
# The pty-sessions service: every agent shell on this machine, one ordinary process.
#
# It holds each session's pty master and the in-memory session table, serves a
# unix-socket JSON-line protocol (`meiva.support.sessions.pty.protocol`) to the clients in
# agent and schedule processes, and is stopped and started with the
# rest of the roster. A session therefore outlives an agent, an agent host or a
# gateway restarting; it ends with its shell, a `kill`, a `close_all`, or this
# service stopping. No database, no plugin: the live session table is in memory.
#
# One event loop does the I/O: it accepts requests, reads every master and feeds
# its session's screen, ring and transcript, and ends sessions. Everything that can
# block (forking a shell, typing, a kill, a closure, a screen render) is a request handler
# run on the executor, so `ping` is answered on the loop and never queues behind
# them: the ownership probe times out at three seconds.
#
# Requests are `{"id", "method", ...}`. Methods: `ping`, `has`, `list`, `new`,
# `send`, `capture`, `resize`, `kill`, `close_all`.

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import re
import signal
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import TypeGuard

import psutil

from base.clock import Timers
from base.host.env.lifecycle import signal_target
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import (
    NETWORK_PROXY_KEYS,
    PROCESS_RECIPES,
    ProcessHomes,
    PtyStop,
    StopPlan,
    StopTarget,
    process_environment,
    pty_stop_plan,
    stop_plan,
)
from base.log import logger
from base.native_process.kernel_identity import pid_starttime_ticks
from base.native_process.os_platform import is_macos
from base.native_process.ownership import stable_create_time
from base.native_process.process_control import ProcessControl
from base.paths import logs_dir
from meiva.support.sessions.pty import closure, protocol
from meiva.support.sessions.pty.paths import (
    CAPTURE_MAX_LINES,
    DEFAULT_COLS,
    DEFAULT_ROWS,
    RESIZE_MAX,
    transcript_path,
)
from meiva.support.sessions.record import SessionRecord
from meiva_meta_harness.pty_sessions import session

# Session names ride the transcript filename; keep the conservative slug shape
# meiva/shell/sessions.py enforces for its names.
_NAME_RE = re.compile(r"[a-z][a-z0-9-]*")

# Neither reading one request nor delivering its answer may hold a connection forever.
_REQUEST_READ_TIMEOUT_S = 30.0
_RESPONSE_WRITE_TIMEOUT_S = 30.0

# How often the loop looks for a shell that exited without closing its pty (a
# background child still holds the slave, so no EOF reaches the master).
_EXIT_CHECK_S = 0.5

# Requests that block (a fork, a kill that waits for its members) each hold an
# executor thread: far more than the machine's sessions could ever need at once.
_OP_THREADS = 256

_LISTEN_BACKLOG = 128


class RequestError(Exception):
    """A request the service refuses: becomes an `err` response."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _text(req: dict[str, object], key: str) -> str:
    value = req.get(key)
    if not isinstance(value, str) or not value:
        raise RequestError(protocol.BAD_REQUEST, f"{key} must be a non-empty string")
    return value


def _count(req: dict[str, object], key: str, default: int, *, low: int, high: int) -> int:
    value = req.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise RequestError(protocol.BAD_REQUEST, f"{key} must be an integer")
    if not low <= value <= high:
        raise RequestError(protocol.BAD_REQUEST, f"{key} out of range: {value}")
    return value


def _seconds(req: dict[str, object], key: str) -> float:
    value = req.get(key)
    # JSON as Python reads it spells NaN and Infinity: as a budget, either one never runs out.
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value < math.inf:
        raise RequestError(protocol.BAD_REQUEST, f"{key} must be a finite non-negative number")
    return float(value)


def _flag(req: dict[str, object], key: str, *, default: bool) -> bool:
    value = req.get(key, default)
    if not isinstance(value, bool):
        raise RequestError(protocol.BAD_REQUEST, f"{key} must be a boolean")
    return value


def _forwardable(text: str) -> bool:
    """Whether an environment can carry `text`: no NUL, no surrogate that stands for no byte."""
    try:
        return b"\0" not in os.fsencode(text)
    except UnicodeEncodeError:
        return False


def _is_object_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def child_env(
    overlay: object, *, base_environ: Mapping[str, str], homes: ProcessHomes
) -> dict[str, str]:
    """Validate a shell request against the recipe before allocating a PTY."""
    if not _is_object_dict(overlay):
        raise RequestError(protocol.BAD_REQUEST, "env must be an object of strings")
    os_keys = PROCESS_RECIPES[ProcessKind.AGENT_SHELL].os_keys - NETWORK_PROXY_KEYS
    environ = dict(base_environ)
    launch_facts: dict[str, str] = {}
    for key, value in overlay.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise RequestError(protocol.BAD_REQUEST, "env must be an object of strings")
        if not key or "=" in key or not _forwardable(key) or not _forwardable(value):
            raise RequestError(protocol.BAD_REQUEST, f"env entry {key!r} cannot be forwarded")
        if key in os_keys:
            environ[key] = value
        else:
            launch_facts[key] = value
    try:
        return process_environment(
            ProcessKind.AGENT_SHELL, environ=environ, homes=homes, launch_facts=launch_facts
        )
    except ValueError as exc:
        raise RequestError(protocol.BAD_REQUEST, str(exc)) from exc


class PtyService:
    """The session table and the request handlers; `serve` runs them over a socket."""

    def __init__(
        self,
        *,
        home: Path,
        base_environ: Mapping[str, str],
        homes: ProcessHomes,
        process_control: ProcessControl,
        timers: Timers,
        now: Callable[[], float],
        pid: int,
    ) -> None:
        self._home = home
        self._homes = homes
        self._base_environ = base_environ
        self._process_control = process_control
        self._timers = timers
        self._pid = pid
        self._now = now
        self._sessions: dict[str, session.PtySession] = {}
        self._lock = threading.Lock()
        self._allocation_lock = threading.Lock()
        # Closures under way; `serve` adds one it never gives back when it stops.
        self._closures = 0
        # Set once `serve` runs: the loop and its task group, and the stop request.
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: asyncio.TaskGroup | None = None
        self._stop: asyncio.Event | None = None
        self._finished = False
        self._methods: dict[str, Callable[[dict[str, object]], dict[str, object] | None]] = {
            "ping": self._ping,
            "has": self._has,
            "list": self._list,
            "new": self._new,
            "send": self._send,
            "capture": self._capture,
            "resize": self._resize,
            "kill": self._kill,
            "close_all": self._close_all,
        }

    # -- table ---------------------------------------------------------------

    @property
    def _closing(self) -> bool:
        return self._closures > 0

    def _live(self, name: str) -> session.PtySession | None:
        """The named session while its shell runs; None otherwise."""
        with self._lock:
            found = self._sessions.get(name)
        if found is None or found.dead or not found.pid_matches():
            return None
        return found

    def _require(self, req: dict[str, object]) -> session.PtySession:
        name = _text(req, "name")
        found = self._live(name)
        if found is None:
            raise RequestError(protocol.NO_SUCH_SESSION, f"no such pty session: {name}")
        return found

    def _ended(self, ended: session.PtySession) -> None:
        with self._lock:
            if self._sessions.get(ended.name) is ended:
                del self._sessions[ended.name]

    # -- handlers ------------------------------------------------------------

    def _ping(self, req: dict[str, object]) -> dict[str, object]:
        del req
        return {"pid": self._pid}

    def _has(self, req: dict[str, object]) -> dict[str, object]:
        return {"alive": self._live(_text(req, "name")) is not None}

    def _list(self, req: dict[str, object]) -> dict[str, object]:
        prefix = req.get("prefix", "")
        if not isinstance(prefix, str):
            raise RequestError(protocol.BAD_REQUEST, "prefix must be a string")
        include_command = _flag(req, "include_initial_command", default=False)
        with self._lock:
            candidates = [s for n, s in sorted(self._sessions.items()) if n.startswith(prefix)]
        rows = [
            {
                "name": s.name,
                "pid": s.pid,
                "create_time": s.record.create_time,
                "starttime": s.record.starttime,
                "cmd": s.record.cmd,
                "cwd": s.record.cwd,
                "started_at": s.record.started_at,
                **({"initial_command": s.initial_command} if include_command else {}),
            }
            for s in candidates
            if not s.dead and s.pid_matches()
        ]
        return {"sessions": rows}

    def _new(self, req: dict[str, object]) -> dict[str, object]:
        name = _text(req, "name")
        if not _NAME_RE.fullmatch(name):
            raise RequestError(
                protocol.BAD_REQUEST, f"invalid session name {name!r}: use a lowercase slug"
            )
        cwd = _text(req, "cwd")
        if not Path(cwd).is_dir():
            raise RequestError(protocol.ERROR, f"cwd is not a directory: {cwd}")
        cmd = req.get("cmd")
        if cmd is not None:
            if not isinstance(cmd, str):
                raise RequestError(protocol.BAD_REQUEST, "cmd must be a string")
            try:
                _ = cmd.encode()
            except UnicodeEncodeError as exc:
                raise RequestError(protocol.BAD_REQUEST, f"cmd cannot be typed: {exc}") from exc
        env = child_env(req.get("env", {}), base_environ=self._base_environ, homes=self._homes)
        with self._allocation_lock:
            existing = self._live(name)
            if existing is not None:
                # Already exists = idempotent no-op.
                return {"pid": existing.pid, "created": False}
            if self._closing:
                raise RequestError(protocol.ERROR, "pty allocation refused: sessions are closing")
            created = self._spawn(name, cwd, env, cmd)
        return {"pid": created.pid, "created": True}

    def _spawn(
        self, name: str, cwd: str, env: dict[str, str], cmd: str | None
    ) -> session.PtySession:
        cols, rows = DEFAULT_COLS, DEFAULT_ROWS
        try:
            pid, master = session.fork_shell(cwd, env, cols, rows)
        except OSError as exc:
            # EAGAIN = the box hit kern.tty.ptmx_max (511 on macOS): fail the create cleanly.
            raise RequestError(protocol.ERROR, f"cannot allocate pty for {name}: {exc}") from exc
        try:
            session.set_winsz(master, cols, rows)
            try:
                create_time = stable_create_time(psutil.Process(pid), macos=is_macos())
            except psutil.NoSuchProcess:
                create_time = session.DEAD_CHILD_SENTINEL
            starttime = (
                None if create_time == session.DEAD_CHILD_SENTINEL else pid_starttime_ticks(pid)
            )
            record = SessionRecord(
                pid, create_time, session.SHELL_COMMAND, cwd, self._now(), starttime
            )
            created = session.PtySession(
                name,
                pid,
                master,
                cols,
                rows,
                record,
                transcript_path(logs_dir(home=self._home), name),
            )
        except BaseException as exc:
            # The shell exists but no session owns it yet. The direct child's PID is held
            # until waitpid reaps it since it has not been registered with the exit watcher.
            with contextlib.suppress(OSError):
                os.close(master)
            try:
                session.reap_child(
                    pid,
                    lambda signum: signal_target(
                        StopTarget.PID, pid, signum, process_control=self._process_control
                    ),
                    timers=self._timers,
                    force=True,
                )
            except (OSError, RuntimeError) as cleanup_error:
                exc.add_note(f"PTY child cleanup failed: {cleanup_error}")
            raise
        created.initial_command = cmd
        with self._lock:
            replaced = self._sessions.get(name)
            self._sessions[name] = created
        logger.info("pty session started: {name} (pid={pid})", name=name, pid=pid)
        assert self._loop is not None  # noqa: S101 — requests only arrive once `serve` runs
        if replaced is not None:
            # Its shell is gone but the exit check, which reads the table, had not come round
            # to it: with a background job on the slave nothing else would ever end it.
            self._loop.call_soon_threadsafe(self._end, replaced)
        self._loop.call_soon_threadsafe(self._attach, created, cmd)
        return created

    def _send(self, req: dict[str, object]) -> None:
        found = self._require(req)
        try:
            data = session.decode_data(req.get("data"))
        except (ValueError, TypeError):
            raise RequestError(protocol.BAD_REQUEST, "send requires base64 text as data") from None
        try:
            found.write(data, timers=self._timers)
        except TimeoutError as exc:
            raise RequestError(protocol.ERROR, f"session {found.name}: {exc}") from exc
        except OSError as exc:
            raise RequestError(protocol.ERROR, f"session {found.name} is gone: {exc}") from exc

    def _capture(self, req: dict[str, object]) -> dict[str, object]:
        found = self._require(req)
        # Protective clamp: CAPTURE_MAX_LINES (why it is a constant lives there).
        lines = _count(req, "lines", 200, low=1, high=CAPTURE_MAX_LINES)
        scrollback = _flag(req, "scrollback", default=True)
        return {"text": found.screen().render(lines, scrollback=scrollback)}

    def _resize(self, req: dict[str, object]) -> None:
        found = self._require(req)
        cols = _count(req, "cols", 0, low=1, high=RESIZE_MAX)
        rows = _count(req, "rows", 0, low=1, high=RESIZE_MAX)
        try:
            found.resize(cols, rows)
        except OSError as exc:
            raise RequestError(protocol.ERROR, f"session {found.name} is gone: {exc}") from exc

    def _kill(self, req: dict[str, object]) -> dict[str, object]:
        graceful = _flag(req, "graceful", default=False)
        found = self._live(_text(req, "name"))
        if found is None:
            return {"mode": "noop", "interrupted": False}
        try:
            interrupted = found.capture_foreground()
            return session.kill_session(
                found,
                graceful=graceful,
                interrupted=interrupted,
                process_control=self._process_control,
                own_pid=self._pid,
                timers=self._timers,
            )
        except RuntimeError as exc:
            raise RequestError(protocol.ERROR, str(exc)) from exc

    def _close_all(self, req: dict[str, object]) -> dict[str, object]:
        grace_s, kill_s = _seconds(req, "grace_s"), _seconds(req, "kill_s")
        plan = replace(pty_stop_plan(PtyStop.SERVICE), grace_s=grace_s, kill_wait_s=kill_s)
        return self.close_everything(plan=plan).to_wire()

    # -- closure -------------------------------------------------------------

    def close_everything(self, *, plan: StopPlan) -> closure.Outcome:
        """Refuse new sessions, close every live one, wait for the table to drain.

        New allocations are refused for the closure's duration; the caller
        (a stop) verifies afterwards that nothing was born meanwhile.
        """
        with self._lock:
            self._closures += 1
        try:
            with self._allocation_lock:
                pass  # an allocation admitted before the refusal is in the table from here on
            with self._lock:
                closing = list(self._sessions.values())
                for s in closing:
                    s.capture_foreground()
                targets = [
                    closure.Target(n, s.shell, s.known_groups)
                    for n, s in sorted(self._sessions.items())
                ]
            outcome = closure.close_sessions(
                targets,
                plan=plan,
                process_control=self._process_control,
                own_pid=self._pid,
                timers=self._timers,
            )
            assert self._loop is not None  # noqa: S101
            for s in closing:
                if not s.shell.live():
                    self._loop.call_soon_threadsafe(self._end, s)
            # Allow one shared teardown budget for the event loop to release the descriptors.
            deadline = self._timers.monotonic() + stop_plan(ProcessKind.AGENT_SHELL).kill_wait_s
            for s in closing:
                if s.shell.live():
                    # meiva:note
                    # Outcome reports the known shell survivor.
                    continue
                if not s.wait_dead(max(0.0, deadline - self._timers.monotonic())):
                    raise RuntimeError(f"session {s.name}: PTY teardown did not finish")
        finally:
            with self._lock:
                self._closures -= 1
        return outcome

    # -- the event loop ------------------------------------------------------
    #
    # Everything below runs on the loop thread.

    def _attach(self, created: session.PtySession, cmd: str | None) -> None:
        """Start reading a new session's master; drive its initial command, if any."""
        if created.ending:
            return  # its descriptor is closed, or another session's by now
        assert self._loop is not None  # noqa: S101
        self._loop.add_reader(created.master_fd, self._on_readable, created)
        if cmd is not None:
            created.initial = session.InitialCommand(created, cmd, now=self._loop.time())
            self._tick_initial(created)

    def _tick_initial(self, created: session.PtySession) -> None:
        pending = created.initial
        if pending is None or created.ending:
            return
        assert self._loop is not None and self._tasks is not None  # noqa: S101
        command = pending.step(now=self._loop.time())
        if command is None:
            self._loop.call_later(session.InitialCommand.TICK_S, self._tick_initial, created)
        else:
            _ = self._tasks.create_task(self._type_initial(created, command))

    async def _type_initial(self, created: session.PtySession, command: bytes) -> None:
        # Off the loop: a shell that is not reading yet makes the write wait, and the shell in
        # turn waits for the loop to read its echo.
        try:
            await asyncio.to_thread(created.write, command, timers=self._timers)
        except OSError as exc:
            logger.warning(
                "pty {name}: the initial command was not delivered: {exc}",
                name=created.name,
                exc=exc,
            )

    def _on_readable(self, created: session.PtySession) -> None:
        try:
            data = os.read(created.master_fd, created.read_size())
        except BlockingIOError:
            return
        except OSError as exc:
            logger.debug("pty {name}: read ended: {exc}", name=created.name, exc=exc)
            self._end(created)
            return
        if not data:
            self._end(created)  # EOF on the master: the slave side is gone
            return
        created.feed(data)
        created.log_write(data)

    def _end(self, ended: session.PtySession) -> None:
        """Stop reading `ended` and tear it down, once.

        The reader comes off the loop before anything closes the master: a
        descriptor number the kernel hands to the next session's master must
        never find this session's registration still in the loop's table.
        """
        if ended.ending:
            return
        ended.ending = True
        assert self._loop is not None and self._tasks is not None  # noqa: S101
        self._loop.remove_reader(ended.master_fd)
        self._tasks.create_task(self._finish(ended))

    async def _finish(self, ended: session.PtySession) -> None:
        try:
            await asyncio.to_thread(session.finish, ended, self._ended, timers=self._timers)
        except Exception:  # one session's teardown must not take the service down
            logger.exception("pty session {name} teardown failed", name=ended.name)

    async def _watch_exits(self) -> None:
        """End a session whose shell exited without the master reaching EOF."""
        while not self._finished:
            await asyncio.sleep(_EXIT_CHECK_S)
            with self._lock:
                watched = [s for s in self._sessions.values() if not s.ending]
            for watching in watched:
                try:
                    reaped, _status = os.waitpid(watching.pid, os.WNOHANG)
                except ChildProcessError:
                    reaped = watching.pid  # reaped elsewhere (a teardown): it is gone
                if reaped:
                    self._end(watching)

    def handle(self, req: dict[str, object]) -> dict[str, object]:
        """Answer one request object; never raises."""
        req_id = req.get("id")
        method = req.get("method")
        handler = self._methods.get(method) if isinstance(method, str) else None
        if handler is None:
            return protocol.err(req_id, protocol.BAD_REQUEST, f"unknown method {method!r}")
        try:
            return protocol.ok(req_id, handler(req))
        except RequestError as exc:
            return protocol.err(req_id, exc.code, exc.message)
        except Exception as exc:  # a handler bug must not wedge the service
            logger.exception("pty service method {method} failed", method=method)
            return protocol.err(req_id, protocol.ERROR, f"internal error in {method}: {exc}")

    async def _answer(self, reader: asyncio.StreamReader) -> dict[str, object] | None:
        """The response to the one request on a connection; None when it closed without one."""
        try:
            line = await asyncio.wait_for(reader.readline(), _REQUEST_READ_TIMEOUT_S)
            if not line:
                return None
            req = protocol.decode_object(line)
        except (ValueError, TypeError, RecursionError, TimeoutError, OSError) as exc:
            return protocol.err(None, protocol.ERROR, f"bad request: {exc}")
        if req.get("method") == "ping":
            return self.handle(req)  # on the loop: never queued behind a blocked op
        return await asyncio.get_running_loop().run_in_executor(None, self.handle, req)

    async def _connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Answer the one request on a connection, then close it."""
        try:
            response = await self._answer(reader)
            if response is None:
                return
            async with asyncio.timeout(_RESPONSE_WRITE_TIMEOUT_S):
                writer.write(protocol.encode(response))
                await writer.drain()
                writer.close()
                await writer.wait_closed()
        except OSError as exc:
            logger.debug("pty client left before its answer was delivered: {exc}", exc=exc)
        finally:
            # Closing would wait for a peer that never reads, and the service's exit with it.
            writer.transport.abort()

    async def serve(self, path: Path) -> None:
        """Serve on `path` until SIGTERM or SIGINT, then close every session still alive.

        The caller holds the home's instance lock, so a socket file already at
        `path` belongs to a service that is gone: it is replaced. The socket gets
        that name only once it listens. Bound under it directly, it would refuse
        for a moment the client that waited for the file to appear.
        """
        loop = asyncio.get_running_loop()
        self._loop = loop
        self._stop = asyncio.Event()
        loop.set_default_executor(ThreadPoolExecutor(_OP_THREADS, thread_name_prefix="pty-op"))
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._request_stop, sig)
        starting = path.with_suffix(".new")  # no longer than `path`, which fits `sun_path`
        starting.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(
            self._connection,
            path=str(starting),
            limit=protocol.MAX_REQUEST_BYTES,
            backlog=_LISTEN_BACKLOG,
        )
        starting.chmod(0o600)
        bound = starting.stat().st_ino
        _ = starting.replace(path)
        logger.info("pty-sessions serving {path}", path=path)
        async with asyncio.TaskGroup() as tasks:
            self._tasks = tasks
            tasks.create_task(self._watch_exits())
            await self._stop.wait()
            server.close()
            with contextlib.suppress(OSError):
                # Never unlink a later occupant's socket: only the inode this process bound.
                if path.stat().st_ino == bound:
                    path.unlink()
            with self._lock:
                self._closures += 1  # a connection accepted earlier can still ask for a session
            await asyncio.to_thread(self.close_everything, plan=pty_stop_plan(PtyStop.SERVICE))
            self._finished = True

    def _request_stop(self, signum: int) -> None:
        logger.info("pty-sessions stopping on signal {signum}", signum=signum)
        assert self._stop is not None  # noqa: S101
        self._stop.set()
