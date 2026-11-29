from __future__ import annotations

import os
import selectors
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from base.native_process.os_platform import is_linux
from services.backup.dump_lines import beat_line, started_line

__all__ = [
    "PipeProgress",
    "PipeResult",
    "PipeStage",
    "is_openssl_pipe_close",
    "low_priority_argv",
    "low_priority_command",
    "pg_restore_argv",
    "run_pipe",
]

_POLL_SLICE_S = 0.05
_UPSTREAM_STOP_WAIT_S = 1.0


@dataclass(frozen=True)
class PipeStage:
    argv: Sequence[str]
    env: Mapping[str, str]


@dataclass(frozen=True)
class PipeProgress:
    label: str
    sink: Callable[[str], None]
    size_path: Path | None = None
    interval_s: float = 60.0


@dataclass(frozen=True)
class PipeResult:
    upstream_returncode: int
    downstream_returncode: int
    upstream_stderr: bytes
    downstream_stderr: bytes
    downstream_failed_first: bool


def pg_restore_argv(pg_restore: str, db_url: str, raw_dump: Path | None = None) -> list[str]:
    argv = [
        pg_restore,
        "--format=custom",
        "--clean",
        "--if-exists",
        "--single-transaction",
        "--dbname",
        db_url,
    ]
    if raw_dump is not None:
        argv.append(str(raw_dump))
    return argv


def low_priority_argv(
    argv: Sequence[str], *, ionice: str | None = None, nice: str | None = None
) -> list[str]:
    prefix: list[str] = []
    if ionice is not None:
        prefix.extend((ionice, "-c", "3", "-t"))
    if nice is not None:
        prefix.extend((nice, "-n", "19"))
    return [*prefix, *argv]


def low_priority_command(
    argv: Sequence[str],
    *,
    linux: bool | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> list[str]:
    on_linux = is_linux() if linux is None else linux
    ionice = which("ionice") if on_linux else None
    nice = which("nice")
    return low_priority_argv(argv, ionice=ionice, nice=nice)


def is_openssl_pipe_close(returncode: int, stderr: bytes) -> bool:
    return returncode == -signal.SIGPIPE or (
        returncode != 0 and b"error writing output file" in stderr
    )


def _written_bytes(size_path: Path | None) -> int | None:
    if size_path is None:
        return None
    try:
        return size_path.stat().st_size
    except OSError:
        return None


def _kill_and_reap(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        with suppress(OSError):
            proc.kill()
    with suppress(OSError):
        proc.wait()


def _kill_and_reap_both(
    up: subprocess.Popen[bytes],
    down: subprocess.Popen[bytes],
) -> None:
    for proc in (up, down):
        if proc.poll() is None:
            with suppress(OSError):
                proc.kill()
    for proc in (up, down):
        with suppress(OSError):
            proc.wait()


def _drain_ready(
    sel: selectors.BaseSelector,
    buffers: dict[int, bytearray],
    *,
    timeout: float,
) -> None:
    for key, _ in sel.select(timeout=timeout):
        try:
            chunk = os.read(key.fd, 65536)
        except OSError:
            chunk = b""
        if not chunk:
            sel.unregister(key.fileobj)
        else:
            buffers[key.fd].extend(chunk)


def _drain_after_exit(sel: selectors.BaseSelector, buffers: dict[int, bytearray]) -> None:
    while sel.get_map():
        events = sel.select(timeout=0)
        if not events:
            break
        for key, _ in events:
            try:
                chunk = os.read(key.fd, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                sel.unregister(key.fileobj)
            else:
                buffers[key.fd].extend(chunk)


def run_pipe(
    upstream: PipeStage,
    downstream: PipeStage,
    *,
    timeout_s: float,
    progress: PipeProgress | None = None,
    selector_factory: Callable[[], selectors.BaseSelector] = selectors.DefaultSelector,
    popen: type[subprocess.Popen[bytes]] = subprocess.Popen,
) -> PipeResult:
    started = time.monotonic()
    deadline = started + timeout_s
    if progress is not None:
        progress.sink(started_line(progress.label, timeout_s))

    up_argv = list(upstream.argv)
    down_argv = list(downstream.argv)
    up = popen(
        up_argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(upstream.env),
    )
    down: subprocess.Popen[bytes] | None = None
    sel: selectors.BaseSelector | None = None
    try:
        assert up.stdout is not None  # noqa: S101
        down = popen(
            down_argv,
            stdin=up.stdout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=dict(downstream.env),
        )
        up.stdout.close()
        assert up.stderr is not None and down.stderr is not None  # noqa: S101
        up_err = bytearray()
        down_err = bytearray()
        buffers: dict[int, bytearray] = {
            up.stderr.fileno(): up_err,
            down.stderr.fileno(): down_err,
        }
        sel = selector_factory()
        sel.register(up.stderr, selectors.EVENT_READ)
        sel.register(down.stderr, selectors.EVENT_READ)
        first_failed = _wait_both(
            up,
            down,
            sel=sel,
            buffers=buffers,
            bounds=_WaitBounds(
                started=started,
                deadline=deadline,
                timeout_s=timeout_s,
                cmd=[*up_argv, "|", *down_argv],
                progress=progress,
            ),
        )
        _drain_after_exit(sel, buffers)
        return PipeResult(
            upstream_returncode=up.wait(),
            downstream_returncode=down.wait(),
            upstream_stderr=bytes(up_err),
            downstream_stderr=bytes(down_err),
            downstream_failed_first=first_failed == "down",
        )
    finally:
        if up.stdout is not None:
            with suppress(OSError):
                up.stdout.close()
        if sel is not None:
            with suppress(OSError):
                sel.close()
        for stream in (up.stderr, down.stderr if down is not None else None):
            if stream is not None:
                with suppress(OSError):
                    stream.close()
        if down is None:
            _kill_and_reap(up)
        else:
            _kill_and_reap_both(up, down)


@dataclass(frozen=True)
class _WaitBounds:
    started: float
    deadline: float
    timeout_s: float
    cmd: list[str]
    progress: PipeProgress | None


def _record_first_failure(
    first_failed: Literal["up", "down"] | None,
    up_rc: int | None,
    down_rc: int | None,
) -> Literal["up", "down"] | None:
    if first_failed is not None:
        return first_failed
    if down_rc is not None and down_rc != 0 and up_rc is None:
        return "down"
    if up_rc is not None and up_rc != 0 and down_rc is None:
        return "up"
    return None


def _maybe_stop_upstream(
    up: subprocess.Popen[bytes],
    *,
    up_rc: int | None,
    down_rc: int | None,
    down_failed_at: float | None,
    now: float,
) -> float | None:
    if down_rc is None or down_rc == 0 or up_rc is not None:
        return down_failed_at
    if down_failed_at is None:
        return now
    if now - down_failed_at >= _UPSTREAM_STOP_WAIT_S:
        with suppress(OSError):
            up.kill()
    return down_failed_at


def _maybe_emit_beat(
    progress: PipeProgress | None,
    *,
    started: float,
    next_beat: float | None,
    now: float,
) -> float | None:
    if progress is None or next_beat is None or now < next_beat:
        return next_beat
    progress.sink(beat_line(progress.label, now - started, _written_bytes(progress.size_path)))
    return now + progress.interval_s


def _wait_slice(
    up: subprocess.Popen[bytes],
    down: subprocess.Popen[bytes],
    *,
    up_rc: int | None,
    sel: selectors.BaseSelector,
    buffers: dict[int, bytearray],
    step_s: float,
) -> None:
    if sel.get_map():
        _drain_ready(sel, buffers, timeout=step_s)
        return
    alive = up if up_rc is None else down
    with suppress(subprocess.TimeoutExpired):
        alive.wait(timeout=step_s)


def _wait_both(
    up: subprocess.Popen[bytes],
    down: subprocess.Popen[bytes],
    *,
    sel: selectors.BaseSelector,
    buffers: dict[int, bytearray],
    bounds: _WaitBounds,
) -> Literal["up", "down"] | None:
    first_failed: Literal["up", "down"] | None = None
    down_failed_at: float | None = None
    next_beat = bounds.started + bounds.progress.interval_s if bounds.progress is not None else None

    while True:
        up_rc = up.poll()
        down_rc = down.poll()
        first_failed = _record_first_failure(first_failed, up_rc, down_rc)
        if up_rc is not None and down_rc is not None:
            return first_failed

        now = time.monotonic()
        down_failed_at = _maybe_stop_upstream(
            up, up_rc=up_rc, down_rc=down_rc, down_failed_at=down_failed_at, now=now
        )
        remaining = bounds.deadline - now
        if remaining <= 0:
            stderr_combined = b"".join(bytes(buf) for buf in buffers.values())
            raise subprocess.TimeoutExpired(bounds.cmd, bounds.timeout_s, stderr=stderr_combined)

        next_beat = _maybe_emit_beat(
            bounds.progress, started=bounds.started, next_beat=next_beat, now=now
        )
        step_s = min(_POLL_SLICE_S, remaining)
        if next_beat is not None:
            step_s = min(step_s, max(0.0, next_beat - now))
        _wait_slice(up, down, up_rc=up_rc, sel=sel, buffers=buffers, step_s=step_s)
