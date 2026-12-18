"""Unit tests for base.native_process.os_platform — host detection + the disk-path probe.

The primary-disk-path probe samples the macOS data volume or the POSIX root.
"""

from __future__ import annotations

import io
import resource
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from base.native_process.os_platform import (
    DAEMON_FD_LIMIT,
    Platform,
    ensure_line_buffered_stdio,
    primary_disk_path,
    pty_max,
)

_CHILD = Path(__file__).with_name("_os_platform_child.py")


def test_cold_import_does_not_probe_uname() -> None:
    result = subprocess.run(  # noqa: S603 -- fixed argv, the venv interpreter runs the child script
        [
            ".venv/bin/python",
            "-I",
            str(_CHILD),
            "cold_import_does_not_probe_uname",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


class TestPrimaryDiskPath:
    def test_macos_data_volume(self) -> None:
        assert primary_disk_path(macos=True) == "/System/Volumes/Data"

    def test_plain_posix_root(self) -> None:
        assert primary_disk_path(macos=False) == "/"


class TestPtyMax:
    def test_non_macos_returns_none(self) -> None:
        """Off macOS the PTY ceiling does not bind (Linux `kernel.pty.max` is far
        higher), so callers get None and skip the check."""
        assert pty_max(macos=False) is None

    @pytest.mark.requires_host("darwin")
    def test_macos_reads_positive_ceiling(self) -> None:
        """On macOS it returns the live `kern.tty.ptmx_max` — a positive int
        (511 by default)."""
        value = pty_max()
        assert isinstance(value, int)
        assert value > 0


def test_a_daemon_started_at_launchds_256_files_raises_its_own_limit() -> None:
    """The 2026-12-18 company-air host ran at launchd's 256-descriptor soft limit until SQLite
    could no longer open a database. A fresh process lowered to 256 must end at the daemon
    target (or the hard limit below it), and a later smaller request must not lower it."""
    _soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = DAEMON_FD_LIMIT if hard == resource.RLIM_INFINITY else min(DAEMON_FD_LIMIT, hard)
    repo_root = str(Path(__file__).resolve().parents[3])
    result = subprocess.run(  # noqa: S603 — this interpreter, a fixed child script
        [sys.executable, str(_CHILD), "raises_launchd_fd_limit", repo_root],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == [str(target)] * 3


class TestEnsureLineBufferedStdio:
    def test_pipe_stdout_streams_before_exit(self) -> None:
        """The regression: a CLI whose stdout is a PIPE block-buffers its own
        `print()` output, so a detached `meiva ... | tee` log shows the parent's lines
        only at exit — after the unbuffered output of every child it spawned. Run a
        child that prints and then blocks, and assert the line is readable while it
        is still alive."""
        repo_root = str(Path(__file__).resolve().parents[3])
        proc = subprocess.Popen(  # noqa: S603 — this interpreter, a fixed child script
            [sys.executable, str(_CHILD), "pipe_stdout_streams_before_exit", repo_root],
            stdout=subprocess.PIPE,
            text=True,
        )
        # The read must be TIME-bounded, not just eventual: without the fix the line
        # does arrive — at exit, 30s later, which is exactly the bug (the parent's
        # lines land after everything its children streamed). A plain blocking
        # readline would therefore pass on the broken build, just slowly.
        assert proc.stdout is not None
        got: list[str] = []
        reader = threading.Thread(target=lambda: got.append(proc.stdout.readline()))  # type: ignore[union-attr]
        reader.daemon = True
        reader.start()
        reader.join(timeout=10.0)
        proc.kill()
        proc.wait(timeout=10)
        assert got, "the child's line did not reach the pipe while it was still running"
        assert got[0].strip() == "[update] header"

    def test_idempotent_and_survives_a_stream_without_reconfigure(self) -> None:
        """Buffering is a nicety: a replaced stdout (pytest capture, a StringIO under
        redirect_stdout) must never take the command down."""
        stream = io.StringIO()
        ensure_line_buffered_stdio(streams=(stream, sys.stderr))
        ensure_line_buffered_stdio(streams=(stream, sys.stderr))


# -- Platform: the facts a Host reports, validated at construction --


@pytest.mark.parametrize(
    ("sys_platform", "system"),
    [("darwin", "darwin"), ("linux", "linux"), ("linux2", "linux")],
)
def test_a_supported_sys_platform_reduces_to_linux_or_darwin(
    sys_platform: str, system: str
) -> None:
    built = Platform.from_sys_platform(sys_platform, machine="arm64", executable="/usr/bin/python")
    assert built.system == system
    assert built == replace(Platform("linux", "arm64", "/usr/bin/python"), system=system)


@pytest.mark.parametrize("sys_platform", ["win32", "cygwin", "freebsd14", ""])
def test_an_unsupported_sys_platform_is_refused(sys_platform: str) -> None:
    with pytest.raises(ValueError, match="unsupported platform"):
        Platform.from_sys_platform(sys_platform, machine="x86_64", executable="/usr/bin/python")


@pytest.mark.parametrize(
    ("system", "machine", "executable", "message"),
    [
        ("windows", "x86_64", "/usr/bin/python", "system"),
        ("linux", "", "/usr/bin/python", "machine"),
        ("linux", "x86_64", "", "executable"),
    ],
)
def test_a_platform_rejects_values_it_cannot_describe(
    system: str, machine: str, executable: str, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        replace(
            Platform("linux", "arm64", "/usr/bin/python"),
            system=system,
            machine=machine,
            executable=executable,
        )
