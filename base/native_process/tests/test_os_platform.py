"""Unit tests for base.native_process.os_platform — host detection + the disk-path probe.

The primary-disk-path probe samples the macOS data volume or the POSIX root.
"""

from __future__ import annotations

import resource
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from base.native_process.os_platform import (
    DAEMON_FD_LIMIT,
    Platform,
)

_CHILD = Path(__file__).with_name("_os_platform_child.py")


def test_a_daemon_started_at_launchds_256_files_raises_its_own_limit() -> None:
    """A host ran at launchd's 256-descriptor soft limit until SQLite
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


# -- Platform: the facts a Host reports, validated at construction --


@pytest.mark.parametrize("sys_platform", ["win32", "freebsd14"])
def test_an_unsupported_sys_platform_is_refused(sys_platform: str) -> None:
    with pytest.raises(ValueError, match="unsupported platform"):
        Platform.from_sys_platform(sys_platform, machine="x86_64", executable="/usr/bin/python")
