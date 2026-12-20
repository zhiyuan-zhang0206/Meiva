from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator, Coroutine, Iterable
from pathlib import Path
from typing import Protocol

import psutil

from base.log.redaction import REDACTED
from base.native_process.ownership import (
    MacOSPipePeers,
    OwnedProcess,
    process_argv,
    process_environment,
)

SIGTERM = 15
SIGKILL = 9
_STDERR_LOG_CHARS = 4096
READ_CHUNK_BYTES = 65536
PROC_ROOT = Path("/proc")
OOM_SCORE_ADJ_MIN = 0
OOM_SCORE_ADJ_MAX = 1000


def clamp_oom_score_adj(score: int) -> int:
    return min(max(score, OOM_SCORE_ADJ_MIN), OOM_SCORE_ADJ_MAX)


def apply_process_oom_score_adj(
    pid: int | None,
    score: int | None,
    *,
    proc_root: Path = PROC_ROOT,
    probe: ChildProbe | None = None,
) -> int | None:
    if pid is None or pid <= 1 or score is None:
        return None
    clamped = clamp_oom_score_adj(score)
    if clamped == 0:
        return None
    root_path = proc_root / str(pid) / "oom_score_adj"
    try:
        _ = root_path.write_text(str(clamped), encoding="utf-8")
    except OSError:
        return None
    if probe is not None:
        for child_pid in probe.descendants(pid):
            if child_pid > 1:
                with contextlib.suppress(OSError):
                    _ = (proc_root / str(child_pid) / "oom_score_adj").write_text(
                        str(clamped), encoding="utf-8"
                    )
    return clamped


async def iter_lines(stream: asyncio.StreamReader, *, max_frame_bytes: int) -> AsyncIterator[bytes]:
    buffer = bytearray()
    while True:
        chunk = await stream.read(READ_CHUNK_BYTES)
        if not chunk:
            if buffer:
                yield bytes(buffer)
            return
        if b"\n" not in chunk:
            if len(buffer) + len(chunk) > max_frame_bytes:
                raise ValueError(f"stream line exceeded {max_frame_bytes} bytes")
            buffer.extend(chunk)
            continue
        parts = chunk.split(b"\n")
        if len(buffer) + len(parts[0]) > max_frame_bytes:
            raise ValueError(f"stream line exceeded {max_frame_bytes} bytes")
        if buffer:
            buffer.extend(parts[0])
            first = bytes(buffer)
            buffer = bytearray()
        else:
            first = parts[0]
        yield first
        for middle in parts[1:-1]:
            if len(middle) > max_frame_bytes:
                raise ValueError(f"stream line exceeded {max_frame_bytes} bytes")
            yield middle
        tail = parts[-1]
        if len(tail) > max_frame_bytes:
            raise ValueError(f"stream line exceeded {max_frame_bytes} bytes")
        if tail:
            buffer.extend(tail)


async def drain_pipe(stream: asyncio.StreamReader) -> None:
    while await stream.read(READ_CHUNK_BYTES):
        pass


async def stderr_lines(
    stream: asyncio.StreamReader, *, secrets: Iterable[str] = ()
) -> AsyncIterator[str]:
    secret_values = tuple(value for value in secrets if value)
    oversized = False
    while True:
        try:
            line = await stream.readuntil(b"\n")
            eof = False
        except asyncio.LimitOverrunError as exc:
            await stream.readexactly(exc.consumed)
            oversized = True
            continue
        except asyncio.IncompleteReadError as exc:
            line = exc.partial
            eof = True
        text = (
            "[stderr line exceeded the pipe reader limit]"
            if oversized
            else line.decode("utf-8", errors="replace").rstrip()
        )
        for secret in secret_values:
            text = text.replace(secret, REDACTED)
        if len(text) > _STDERR_LOG_CHARS:
            text = text[:_STDERR_LOG_CHARS] + " [stderr line truncated]"
        if text:
            yield text
        if eof:
            return
        oversized = False


class ChildProbe(Protocol):
    def descendants(self, pid: int) -> dict[int, str]: ...

    def tool_processes(self, pid: int) -> dict[int, str]: ...

    def is_alive(self, pid: int) -> bool: ...

    def started_at(self, pid: int) -> float | None: ...

    def kill(self, pid: int, sig: int) -> None: ...


class PsutilChildProbe:
    def descendants(self, pid: int) -> dict[int, str]:
        try:
            parent = psutil.Process(pid)
            children = parent.children(recursive=True)
        except psutil.Error:
            return {}
        observed: dict[int, str] = {}
        for child in children:
            try:
                observed[child.pid] = _command(child)
            except psutil.Error:
                continue
        return observed

    # meiva:note
    # The processes of the CLI's tool calls, told from the CLI's own helpers (MCP servers, the Codex
    # code-mode host). Both CLIs start a tool call's command as a direct child that leads a session of
    # its own, and everything the command starts without detaching stays in that session; a helper stays
    # in the CLI's session, or sits below such a helper. So a tool process is a member of a session led
    # by a direct child of `pid` that is not `pid`'s own session. A process that detaches itself (a
    # daemon, a helper's detached worker) is not a tool process: it was set apart from the call on purpose.
    # Command lines cannot tell them apart (the probe keeps 200 characters and the CLIs wrap the command
    # differently); the session structure can, and was recorded on Claude Code and Codex 0.166.
    # meiva:link meiva_meta_harness/harness/docs/harness.md
    def tool_processes(self, pid: int) -> dict[int, str]:
        try:
            parent = psutil.Process(pid)
            own_session = os.getsid(pid)
            children = parent.children(recursive=True)
            direct = {child.pid for child in parent.children()}
        except (psutil.Error, OSError):
            return {}
        tools: dict[int, str] = {}
        for child in children:
            try:
                session = os.getsid(child.pid)
            except OSError:
                continue
            if session != own_session and session == child.pid and child.pid in direct:
                tools[child.pid] = _command(child)
        for child in children:
            try:
                session = os.getsid(child.pid)
            except OSError:
                continue
            if session in tools and child.pid not in tools:
                tools[child.pid] = _command(child)
        return tools

    def is_alive(self, pid: int) -> bool:
        try:
            process = psutil.Process(pid)
            return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
        except psutil.Error:
            return False

    # meiva:note
    # When the process now holding `pid` started, or None when none does. Together with the pid
    # it names one process: a pid the system handed to a later process answers a different time.
    def started_at(self, pid: int) -> float | None:
        try:
            return psutil.Process(pid).create_time()
        except psutil.Error:
            return None

    def kill(self, pid: int, sig: int) -> None:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return


def _command(process: psutil.Process) -> str:
    try:
        parts = process_argv(process)
    except (psutil.Error, OSError):
        parts = []
    return " ".join(parts)[:200]


# meiva:note
# The harness SDKs expose neither the child's pid nor its exit status, so this
# module reads them off `client._transport._process`. `client_transport` is the one
# place that private path lives; everything else asks it. `disconnect()` sets
# `_transport = None` before it returns, so a caller that needs the exit status must
# capture the transport (or the process) first and ask afterwards — asking the
# client later answers None, which would read as "never observed".
# meiva:note
# The adapter's answer to `exit_code`, in one place: None until the session closes,
# then whatever its CLI child reported (0 normal, non-zero abnormal). A session sets
# `_exit_code` as it closes and inherits the reader from here, so five adapters cannot
# drift into five slightly different answers.
class ExitStatus:
    _exit_code: int | None = None

    @property
    def exit_code(self) -> int | None:
        return self._exit_code


class SdkProcess(Protocol):
    @property
    def pid(self) -> int | None: ...

    @property
    def returncode(self) -> int | None: ...


class SdkTransport(Protocol):
    @property
    def _process(self) -> SdkProcess | None: ...


class SdkClient(Protocol):
    @property
    def _transport(self) -> object: ...


def client_transport(client: SdkClient | None) -> SdkTransport | None:
    return getattr(client, "_transport", None)


def client_process(client: SdkClient | None) -> SdkProcess | None:
    return getattr(client_transport(client), "_process", None)


# meiva:note
# The child's exit status: None while it runs, or when there is no process.
def process_returncode(process: SdkProcess | None) -> int | None:
    return None if process is None else getattr(process, "returncode", None)


def client_pid(client: SdkClient | None) -> int | None:
    pid = getattr(client_process(client), "pid", None)
    return pid if isinstance(pid, int) else None


def snapshot(probe: ChildProbe, pid: int | None) -> dict[int, str]:
    if pid is None:
        return {}
    return probe.descendants(pid)


def tool_snapshot(probe: ChildProbe, pid: int | None) -> dict[int, str]:
    if pid is None:
        return {}
    return probe.tool_processes(pid)


# meiva:note
# Ends processes a cancel is answerable for: SIGTERM first, SIGKILL for whatever is still running
# after `grace_seconds`. Returns the pids that needed SIGKILL, so the report names what did not
# leave on request. Callers pass pids read from a fresh snapshot, never remembered ones.
# meiva:link meiva_meta_harness/harness/docs/harness.md
async def terminate(
    probe: ChildProbe,
    pids: Iterable[int],
    *,
    grace_seconds: float,
    poll_seconds: float,
    clock: WaitClock,
) -> tuple[int, ...]:
    targets = [pid for pid in pids if pid > 1]
    for pid in targets:
        probe.kill(pid, SIGTERM)
    gone, _ = await wait_gone(
        probe, targets, timeout_seconds=grace_seconds, poll_seconds=poll_seconds, clock=clock
    )
    if gone:
        return ()
    stubborn = tuple(pid for pid in targets if probe.is_alive(pid))
    for pid in stubborn:
        probe.kill(pid, SIGKILL)
    return stubborn


# meiva:note
# What a wait for processes to exit needs of a clock: the interval to measure and the pause
# between polls. The session's clock satisfies it.
class WaitClock(Protocol):
    def monotonic(self) -> float: ...

    def asleep(self, seconds: float) -> Coroutine[object, object, None]: ...


async def wait_gone(
    probe: ChildProbe,
    pids: Iterable[int],
    *,
    timeout_seconds: float,
    poll_seconds: float,
    clock: WaitClock,
) -> tuple[bool, float]:
    watched = list(pids)
    started = clock.monotonic()
    if not watched:
        return (True, 0.0)
    while True:
        if not any(probe.is_alive(pid) for pid in watched):
            return (True, (clock.monotonic() - started) * 1000.0)
        if clock.monotonic() - started >= timeout_seconds:
            return (False, (clock.monotonic() - started) * 1000.0)
        await clock.asleep(poll_seconds)


class ProcessFamily:
    def __init__(
        self,
        root_pid: int,
        probe: ChildProbe,
        *,
        uid: int,
        marker: tuple[str, str],
        pipe_readers: Iterable[int] = (),
    ) -> None:
        self._root = root_pid
        self._probe = probe
        self._started = probe.started_at(root_pid)
        self._known = {root_pid: self._started}
        self._marker = marker
        self._uid = uid
        self._pipe_peers = MacOSPipePeers(pipe_readers)

    def observe(self) -> None:
        if self._same_root():
            self._capture(self._probe.descendants(self._root))

    def observe_session(self, *, include_marked: bool) -> None:
        self.observe()
        current = self._probe.started_at(self._root)
        original_session = self._started is not None and (
            current is None or current == self._started
        )
        for process in psutil.process_iter():
            try:
                if process.uids().real != self._uid:
                    continue
                started = process.create_time()
                same_session = original_session and _session_id(process.pid) == self._root
                if same_session or (include_marked and self._owns_residue(process, started)):
                    self._known[process.pid] = started
            except (psutil.Error, OSError, NotImplementedError):
                continue

    def _owns_residue(self, process: psutil.Process, started: float) -> bool:
        return (
            self._started is not None
            and started >= self._started
            and self._pipe_peers.holds_writer(process.pid)
        ) or process_environment(process).get(self._marker[0]) == self._marker[1]

    def close(self) -> None:
        self._pipe_peers.close()

    def _same_root(self) -> bool:
        return self._started is not None and self._probe.started_at(self._root) == self._started

    def _capture(self, pids: Iterable[int]) -> None:
        for pid in pids:
            started = self._probe.started_at(pid)
            if self._started is not None and started is not None and started >= self._started:
                self._known[pid] = started

    def owned(self) -> tuple[OwnedProcess, ...]:
        members: list[OwnedProcess] = []
        for pid, started in self._known.items():
            try:
                if not self._probe.is_alive(pid) or self._probe.started_at(pid) != started:
                    continue
                member = OwnedProcess.capture(psutil.Process(pid))
                if member.live() and self._probe.started_at(pid) == started:
                    members.append(member)
            except psutil.NoSuchProcess:
                continue
        return tuple(members)


def _session_id(pid: int) -> int | None:
    try:
        return os.getsid(pid)
    except OSError:
        return None
