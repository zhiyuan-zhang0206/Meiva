"""Real-process behavior of the in-unit browser-mcp child, proven against real POSIX signals and pids on the Linux lane."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import psutil
import pytest

from services.desktop.browser.mcp_companion import McpCompanion

pytestmark = pytest.mark.requires_host("linux")


def _sleeper(tmp_path: Path, body: str) -> list[str]:
    script = tmp_path / "child.py"
    _ = script.write_text(body, encoding="utf-8")
    return [sys.executable, str(script)]


def test_stop_terminates_a_running_companion(tmp_path: Path) -> None:
    companion = McpCompanion(_sleeper(tmp_path, "import time\ntime.sleep(60)\n"))
    companion.start()
    assert companion.exit_code() is None
    proc = companion._proc
    assert proc is not None
    companion.stop()
    assert proc.poll() is not None


def test_stop_kills_a_companion_that_ignores_sigterm(tmp_path: Path) -> None:
    body = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    companion = McpCompanion(_sleeper(tmp_path, body), stop_timeout_s=0.3)
    companion.start()
    proc = companion._proc
    assert proc is not None
    time.sleep(0.5)
    companion.stop()
    assert proc.poll() == -9


def test_stop_leaves_no_companion_process_behind(tmp_path: Path) -> None:
    companion = McpCompanion(_sleeper(tmp_path, "import time\ntime.sleep(60)\n"))
    companion.start()
    proc = companion._proc
    assert proc is not None
    assert psutil.Process(proc.pid).is_running()
    companion.stop()
    assert not psutil.pid_exists(proc.pid)
