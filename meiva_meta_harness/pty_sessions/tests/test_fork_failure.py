from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from meiva_meta_harness.pty_sessions import session

_SIGNALS_CHILD = Path(__file__).with_name("child_fork_signals.py")
_REFUSED_CHILD = Path(__file__).with_name("child_fork_refused.py")


def test_a_failed_shell_start_reports_its_cause_on_the_pty(tmp_path: Path) -> None:
    pid, master = session.fork_shell(str(tmp_path / "missing"), {}, 80, 24)
    out = b""
    try:
        with contextlib.suppress(OSError):
            while chunk := os.read(master, 4096):
                out += chunk
    finally:
        os.close(master)
    _, status = os.waitpid(pid, 0)

    assert os.WEXITSTATUS(status) == 127
    assert b"could not start the login shell" in out
    assert b"FileNotFoundError" in out


@pytest.mark.parametrize("sender", ["process", "terminal"])
def test_a_signal_to_a_shell_that_is_still_starting_does_not_stop_the_service(
    tmp_path: Path, sender: str
) -> None:
    """Until it execs, the child is a copy of the service, handlers and wakeup socket included."""
    result = subprocess.run(  # noqa: S603 — fixed interpreter and test child script
        [sys.executable, str(_SIGNALS_CHILD), str(tmp_path), sender],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (result.returncode, result.stdout) == (0, "0\n"), result.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="the process limit does not hold root")
def test_a_refused_fork_leaves_no_descriptor_open(tmp_path: Path) -> None:
    result = subprocess.run(  # noqa: S603 — fixed interpreter and test child script
        [sys.executable, str(_REFUSED_CHILD), str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["refused EAGAIN"] * 5 + ["leaked 0"]
