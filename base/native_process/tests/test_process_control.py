"""The system `ProcessControl` against a real child."""

from __future__ import annotations

import signal
import subprocess
from collections.abc import Iterator

import pytest

from base.native_process.process_control import SYSTEM_PROCESS_CONTROL


@pytest.fixture
def child() -> Iterator[subprocess.Popen[bytes]]:
    """A sleeping child that leads a process group of its own."""
    process = subprocess.Popen(["sleep", "60"], process_group=0)
    try:
        yield process
    finally:
        if process.returncode is None:
            process.kill()
        process.wait(timeout=5)


def test_system_group_signal_ends_the_child(child: subprocess.Popen[bytes]) -> None:
    SYSTEM_PROCESS_CONTROL.killpg(child.pid, signal.SIGTERM)
    assert child.wait(timeout=5) == -signal.SIGTERM
