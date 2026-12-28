"""One live pty session inside the service: shell child, master fd, screen, transcript.

The service owns every master. A session is the `bash -l -i` child of the
service on its own pty. The service's event loop reads the master and feeds a
lazily built pyte screen model, a bounded raw ring and the byte transcript
(`PtySession.feed`); this module holds what a session is and the blocking steps
around it (fork, kill, teardown).
"""

from __future__ import annotations

import base64
import contextlib
import errno
import fcntl
import os
import signal
import struct
import termios
import threading
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

import psutil

from base.clock import Deadline, Timers
from base.host.env.lifecycle import apply_spawn_nice, wait_until_exited
from base.host.env.process_lifecycle import ProcessKind, spawn_plan
from base.host.env.processes import PtyStop, pty_stop_plan, stop_plan
from base.log import logger
from base.native_process.os_platform import is_macos
from base.native_process.ownership import OwnedProcess, stable_create_time
from base.native_process.process_control import ProcessControl
from meiva.support.sessions.pty import process_groups
from meiva.support.sessions.pty.screen import PtyScreen
from meiva.support.sessions.record import SessionRecord
from meiva_meta_harness.pty_sessions import log_writer

# A pid is "the same process we launched" only if its start-time matches to
# within this tolerance when no start tick is recorded.
_CREATE_TIME_TOLERANCE_S = 2.0

# How many bytes one master read may return (pty buffers are ~4-64 KB). While a
# live pyte screen is fed on the event loop, a read is small so one chatty session
# holds the loop for milliseconds, not a tenth of a second (pyte parses ~0.5 MB/s).
READ_CHUNK = 65536
READ_CHUNK_LIVE_SCREEN = 4096

# Per-session byte transcript is a best-effort debug aid; cap it so a long-lived
# shell cannot grow without bound. Past the cap the service stops appending.
_TRANSCRIPT_CAP_BYTES = 64 * 1024 * 1024

# Raw ring buffer cap for lazy screen replay. Full-screen redraws and scrolling
# self-heal after truncation, so the bounded tail matches finite scrollback.
_RAW_RING_CAP = 2 * 1024 * 1024
# How much of the output that arrived during a replay is fed under the session lock, where the
# event loop may wait for it: some 30 ms of parsing.
_LAST_REPLAY_BYTES = 16 * 1024

# Prompt-wait cap before the initial command is written anyway (a busy CI box
# can init an interactive shell slowly); then a settle beat.
_INITIAL_CMD_READY_TIMEOUT_S = 30.0
_INITIAL_CMD_SETTLE_S = 0.3

# How long one write waits for a program that reads nothing at all: less than the client's
# 30-second request timeout, so `send` can still say so. A full terminal is retried on a short
# pause, because Linux does not wake a poll for a pty master that has room again.
_WRITE_TIMEOUT_S = 20.0
_WRITE_RETRY_S = 0.005


def _resolve_bash_binary() -> str:
    for candidate in ("/opt/homebrew/bin/bash", "/usr/local/bin/bash", "/bin/bash"):
        p = Path(candidate)
        if p.is_file() and os.access(p, os.X_OK):
            return candidate
    return "/bin/bash"


# The shell: a login interactive bash, the classic pane shape.
SHELL_ARGV = (_resolve_bash_binary(), "-l", "-i")
SHELL_COMMAND = " ".join(SHELL_ARGV)

# Sentinel for a child whose create_time could not be read (died at spawn: the
# pid is at its most reusable moment); it can never match a reused pid.
DEAD_CHILD_SENTINEL = -1.0


def set_winsz(fd: int, cols: int, rows: int) -> None:
    """TIOCSWINSZ on `fd` (master or the child's slave)."""
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _become_shell(cwd: str, env: dict[str, str], cols: int, rows: int) -> NoReturn:
    """The forked child: exec the login shell, or say on the pty why not and exit.

    `fork_shell` forked it with every signal blocked. It drops the service's handlers
    before it takes one: they write to the wakeup descriptor this child shares with the
    service's loop, so a signal meant for the new shell would stop the service. Resetting
    all of them also covers ignored ones, which would survive exec.
    """
    try:
        _ = signal.set_wakeup_fd(-1)
        for sig in signal.valid_signals() - {signal.SIGKILL, signal.SIGSTOP}:
            _ = signal.signal(sig, signal.SIG_DFL)
        _ = signal.pthread_sigmask(signal.SIG_SETMASK, ())
        set_winsz(0, cols, rows)  # fd 0 = the pty slave
        os.chdir(cwd)
        os.execve(SHELL_ARGV[0], list(SHELL_ARGV), env)  # noqa: S606 — the pty child execs the login shell directly; a wrapper would defeat the pty
    except BaseException as exc:
        # Fork child: no logger and no locks a sibling thread might hold,
        # so the only channel is raw fd 2, the pty slave the user's
        # terminal reads. Already gone: nothing left to report on.
        with contextlib.suppress(OSError):
            os.write(2, f"meiva: could not start the login shell: {exc!r}\n".encode())
        os._exit(127)


def fork_shell(cwd: str, env: dict[str, str], cols: int, rows: int) -> tuple[int, int]:
    """Fork the login shell on a new pty; returns (pid, master_fd). The child never returns.

    Called from a request thread of a multi-threaded process, so the child does
    only what cannot wait on a lock another thread held at the fork: signal
    dispositions, a window size ioctl, chdir and exec with an environment built
    beforehand. The master fd is made non-inheritable at once and the child is
    reniced via `apply_spawn_nice`; the allocation lock serializes forks, so no
    sibling shell is forked while the master fd is inheritable.
    """
    plan = spawn_plan(ProcessKind.AGENT_SHELL)
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, signal.valid_signals())
    try:
        # Not `pty.fork`: when the fork is refused (the process limit), it opens a second pty,
        # is refused again and leaves both descriptors open.
        pid, master = os.forkpty()
        if pid == 0:
            _become_shell(cwd, env, cols, rows)
    finally:
        _ = signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    os.set_inheritable(master, False)  # noqa: FBT003 — positional-only
    _ = apply_spawn_nice(pid, plan)
    return pid, master


class PtySession:
    """The one live pty session: child, master fd, screen model and transcript.

    The pyte screen model is built lazily on the first screen need (capture /
    prompt wait): until then output accumulates in a bounded raw ring the
    screen is replayed from, keeping capture-free sessions pyte-free.
    """

    def __init__(
        self,
        name: str,
        pid: int,
        master_fd: int,
        cols: int,
        rows: int,
        record: SessionRecord,
        log_path: Path,
        *,
        log_cap: int = _TRANSCRIPT_CAP_BYTES,
    ) -> None:
        self.name = name
        self.pid = pid
        # No call on the master may wait: not the loop's reads, not a write under `_lock`.
        os.set_blocking(master_fd, False)
        self.master_fd = master_fd
        self.cols = cols
        self.rows = rows
        self.record = record
        self.initial_command: str | None = None
        self._screen: PtyScreen | None = None
        # Only explicitly captured foreground leaders; no session membership scan.
        self.known_groups: tuple[OwnedProcess, ...] = ()
        self._ring = bytearray()
        self._log_fd, created = log_writer.open_session_log(log_path, name, pid=pid)
        self._log_written = os.fstat(self._log_fd).st_size if created else 0
        self._log_cap = log_cap
        self._log_write_failures = 0
        # Driven by the service's loop: the initial command waiting on the prompt,
        # and whether the teardown has been requested.
        self.initial: InitialCommand | None = None
        self.ending = False
        self._lock = threading.Lock()
        self._build_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._dead = False
        self._finished = threading.Event()
        self._finish_error: Exception | None = None
        self._screen_feed_failed = False
        self._cond = threading.Condition(self._lock)

    @property
    def shell(self) -> OwnedProcess:
        """The shell's recorded birth identity."""
        return OwnedProcess(self.pid, self.record.create_time, self.record.starttime)

    def _open_master(self) -> int:
        """The master's descriptor, for one call under `_lock`; OSError once the session ended.

        The teardown claims the session under the same lock before it closes the master
        (`begin_finish`). Without it a late write or resize would reach whatever the kernel
        gave the number to next: another session's terminal.
        """
        if self._dead:
            raise OSError(errno.EBADF, "its terminal is closed")
        return self.master_fd

    def capture_foreground(self) -> bool:
        """Record a verified foreground leader; return conservative interruption state.

        The terminal supplies one process-group ID. A missing or unverifiable
        leader is unknown work, never authority to signal a guessed group.
        """
        self.known_groups = ()
        try:
            if not self.shell.live():
                return True
            with self._lock:
                group = os.tcgetpgrp(self._open_master())
            if group == self.pid:
                return False
            if group <= 1:
                return True
            leader = OwnedProcess.capture(psutil.Process(group))
            if os.getpgid(group) != group or os.getsid(group) != self.pid:
                return True
            if not leader.live() or not self.shell.live():
                return True
            self.known_groups = (leader,)
        except (OSError, RuntimeError, psutil.Error) as exc:
            logger.warning("pty {name}: foreground target unknown: {exc}", name=self.name, exc=exc)
        return True

    def feed(self, data: bytes) -> None:
        """Ingest output: the live screen when one exists, the raw ring otherwise.

        Called on the service's event loop, so it never waits on the screen
        build (`screen`): bytes that arrive meanwhile land in the fresh ring and
        are replayed before the screen is published. pyte must never take the
        session down (a fidelity bug would kill the shell with it): a feed error
        is logged once per session and the ring remains the degraded capture
        source.
        """
        with self._lock:
            screen = self._screen
            if screen is None:
                self._ring += data
                if len(self._ring) > _RAW_RING_CAP:
                    del self._ring[: len(self._ring) - _RAW_RING_CAP]
                return
        self._feed_screen(screen, data)

    def _feed_screen(self, screen: PtyScreen, data: bytes) -> None:
        """Feed pyte; a failure is reported at WARNING once per session, not per chunk."""
        try:
            screen.feed(data)
        except Exception:
            if not self._screen_feed_failed:
                self._screen_feed_failed = True
                logger.opt(exception=True).warning(
                    "pty session {}: the screen model failed to ingest output; capture may be "
                    "degraded (further failures are not logged)",
                    self.name,
                )

    def read_size(self) -> int:
        """How many bytes the next master read may take."""
        return READ_CHUNK if self.live_screen() is None else READ_CHUNK_LIVE_SCREEN

    def screen(self) -> PtyScreen:
        """The pyte model (a ``screen.PtyScreen``), built on first need by replaying the ring.

        Replaying a full ring takes seconds, so it runs outside the session lock:
        output that arrives during the replay accumulates in a fresh ring and is
        replayed next, until little is left. The screen is published in the same
        critical section that feeds this rest, so no byte is lost and a resize
        during the replay is applied. A shell that prints faster than pyte replays
        would never get there: once a round brings more than half of the one
        before, the screen skips to the end of it, as the capped ring does. (To
        stop reading the shell meanwhile is no way out: on macOS a process whose
        output nobody reads cannot exit, so a kill would fail.)
        """
        with self._build_lock:
            with self._lock:
                if self._screen is not None:
                    return self._screen
                replay, self._ring = bytes(self._ring), bytearray()
            screen = PtyScreen(self.cols, self.rows)
            while True:
                self._feed_screen(screen, replay)
                with self._lock:
                    late, self._ring = bytes(self._ring), bytearray()
                    if len(late) <= _LAST_REPLAY_BYTES or len(late) > len(replay) // 2:
                        self._feed_screen(screen, late[-_LAST_REPLAY_BYTES:])
                        screen.resize(self.rows, self.cols)
                        self._screen = screen
                        return screen
                replay = late

    def live_screen(self) -> PtyScreen | None:
        """The screen model when one was built, else None (never builds one)."""
        with self._lock:
            return self._screen

    def log_write(self, data: bytes) -> None:
        """Append to the byte transcript, up to the per-session cap.

        Best-effort: past the cap (or on a write error) the service stops
        appending but the session keeps running. The event loop only.
        """
        if self._log_written >= self._log_cap:
            return
        room = self._log_cap - self._log_written
        try:
            written = os.write(self._log_fd, data[:room])
        except OSError as exc:
            # disk full / fd gone: stop trying, keep the session
            self._log_write_failures += 1
            if self._log_write_failures == 1 or self._log_write_failures % 50 == 0:
                logger.warning(
                    "pty {name}: transcript write failed ({n} time(s)); the session keeps "
                    "running and its transcript is now incomplete: {err}",
                    name=self.name,
                    n=self._log_write_failures,
                    err=repr(exc),
                    event="pty_transcript",
                )
            return
        self._log_written += written

    @property
    def dead(self) -> bool:
        with self._lock:
            return self._dead

    def begin_finish(self) -> bool:
        """Atomically claim the teardown; exactly one caller wins.

        The check-and-set must share one lock: the reader seeing EOF while a
        request thread's write observes the death would otherwise both close
        the master fd, and a double close can kill an unrelated fd this
        process has since opened.
        """
        with self._cond:
            if self._dead:
                return False
            self._dead = True
            self._cond.notify_all()
            return True

    def wait_dead(self, timeout: float) -> bool:
        """Wait for actual descriptor teardown, not just its single-winner claim."""
        if not self._finished.wait(timeout):
            return False
        if self._finish_error is not None:
            raise self._finish_error
        return True

    def pid_matches(self) -> bool:
        """True when this shell's pid has not been recycled and the shell still runs."""
        try:
            proc = psutil.Process(self.pid)
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                return False
            if self.record.starttime is not None:
                return self.record.identifies(self.pid) is True
            return (
                abs(stable_create_time(proc, macos=is_macos()) - self.record.create_time)
                <= _CREATE_TIME_TOLERANCE_S
            )
        except psutil.Error:
            return False

    def write(self, data: bytes, *, timers: Timers) -> None:
        """Type all of `data`, unmixed with any other write, as fast as the program reads it.

        TimeoutError when the program reads nothing for `_WRITE_TIMEOUT_S`, any other OSError
        when the session is gone.
        """
        deadline = Deadline.after(timers, _WRITE_TIMEOUT_S)
        if not self._write_lock.acquire(timeout=_WRITE_TIMEOUT_S):
            raise TimeoutError("nothing was typed: an earlier write is still waiting")
        try:
            rest = memoryview(data)
            while rest:
                try:
                    with self._lock:
                        written = os.write(self._open_master(), rest)
                except BlockingIOError:
                    written = 0
                if written:
                    rest = rest[written:]
                    deadline = Deadline.after(timers, _WRITE_TIMEOUT_S)
                    continue
                if deadline.left() is None:
                    raise TimeoutError(
                        f"its program is not reading: {len(rest)} of {len(data)} bytes were not typed"
                    )
                timers.sleep(_WRITE_RETRY_S)
        finally:
            self._write_lock.release()

    def resize(self, cols: int, rows: int) -> None:
        with self._lock:
            set_winsz(self._open_master(), cols, rows)
            self.cols, self.rows = cols, rows
            if self._screen is not None:
                self._screen.resize(rows, cols)
        # The foreground TUI redraws on SIGWINCH, delivered to the pane's
        # process group, so signal the group, not just the shell.
        if self.pid_matches():
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(self.pid, signal.SIGWINCH)


def reap_child(
    pid: int, send_signal: Callable[[int], bool], *, timers: Timers, force: bool = False
) -> None:
    """Reap the direct PTY child, escalating if its slave closed while it still ran."""
    plan = pty_stop_plan(PtyStop.REAP)

    def pending() -> bool:
        try:
            reaped, _ = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return False  # already reaped
        return reaped == 0

    if not pending():
        return
    if not force:
        _ = send_signal(plan.signal)
        if wait_until_exited(pending, plan.grace_s, timers):
            return
    _ = send_signal(plan.kill_signal)
    if not wait_until_exited(pending, plan.kill_wait_s, timers):
        raise RuntimeError(f"PTY child {pid} survived teardown")


def finish(session: PtySession, on_end: Callable[[PtySession], None], *, timers: Timers) -> None:
    """End-of-life teardown. Idempotent: one caller runs it.

    ORDER MATTERS: `on_end` first, the moment the teardown is claimed. It drops
    the session from the service table, so from that instant a concurrent
    same-name `new` sees no session and can never adopt this dying one as its
    success. Only then the slow parts run: reap the child (bounded polls), close
    the master (hangs up the slave's foreground group) and the transcript.
    """
    if not session.begin_finish():
        return
    try:
        for operation in (
            lambda: on_end(session),
            lambda: reap_child(session.pid, session.shell.send_signal, timers=timers),
            lambda: os.close(session.master_fd),
            lambda: os.close(session._log_fd),
        ):
            try:
                operation()
            except Exception as exc:
                if session._finish_error is None:
                    session._finish_error = exc
                else:
                    logger.warning(
                        "pty {name}: additional teardown failure: {exc}", name=session.name, exc=exc
                    )
    finally:
        session._finished.set()
    if session._finish_error is not None:
        raise session._finish_error
    logger.info("pty session ended: {name} (pid={pid})", name=session.name, pid=session.pid)


class InitialCommand:
    """Submits the session's initial command once its login shell is READY.

    A pre-ready write is flushed by the shell's own tcsetattr(TCSAFLUSH) during
    interactive init (the loss observed under a slow CI login shell). Readiness is
    the prompt: bash prints it only after setting its terminal modes. The service
    ticks `step` until it is due, so a slow login shell blocks no request.
    (Watching the prompt builds the pyte screen: an initial-command session pays
    the import; a plain interactive shell does not.)
    """

    TICK_S = 0.1

    def __init__(self, session: PtySession, cmd: str, *, now: float) -> None:
        self._session = session
        self._cmd = cmd
        self._give_up_at = now + _INITIAL_CMD_READY_TIMEOUT_S
        self._send_at: float | None = None

    def step(self, *, now: float) -> bytes | None:
        """Note the prompt; the input to type once the shell has settled, None until then."""
        if self._send_at is None:
            prompt = self._session.screen().current_line()
            if prompt.endswith(("$", "#")) or now >= self._give_up_at:
                self._send_at = now + _INITIAL_CMD_SETTLE_S
            return None
        return self._cmd.encode() + b"\r" if now >= self._send_at else None


def kill_session(
    session: PtySession,
    *,
    graceful: bool,
    process_control: ProcessControl,
    own_pid: int,
    timers: Timers,
    interrupted: bool | None = None,
) -> dict[str, object]:
    """Close the PTY shell and its known foreground group, best effort.

    Background jobs and detached descendants are not discovered or certified
    gone. Concrete signal failures propagate; only vanished births are noops.
    """
    shell = session.shell
    if not shell.live():
        return {"mode": "noop", "interrupted": False}
    if interrupted is None:
        interrupted = session.capture_foreground()
    targets = (*session.known_groups, shell)
    plan = stop_plan(ProcessKind.AGENT_SHELL)
    escalated, remaining = process_groups.stop(
        ((plan.signal, targets),),
        plan=plan,
        graceful=graceful,
        process_control=process_control,
        own_pid=own_pid,
        timers=timers,
    )
    mode = "forced" if escalated else "graceful"
    if shell.live():
        raise RuntimeError(f"session {session.name}: shell survived the kill")
    if not session.wait_dead(plan.kill_wait_s):
        raise RuntimeError(f"session {session.name}: PTY teardown did not finish")
    verdict: dict[str, object] = {"mode": mode, "interrupted": interrupted}
    if remaining:
        verdict["survivors"] = sorted(identity.pid for identity in remaining)
        verdict["interrupted"] = True
    return verdict


def decode_data(value: object) -> bytes:
    """The bytes of a base64 `data` field (ValueError or TypeError when it is not base64 text)."""
    if not isinstance(value, str):
        raise TypeError("data must be base64 text")
    return base64.b64decode(value, validate=True)
