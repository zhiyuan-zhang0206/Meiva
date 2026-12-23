"""The in-unit browser-mcp child the browser daemon always hosts."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

import meiva_meta_harness.desktop.browser.daemon as bd
from base.clock.tests.fakes import system_clock
from meiva_meta_harness.desktop.browser.mcp_companion import McpCompanion

_CHILD = Path(__file__).with_name("companion_child.py")


def _child(mode: str) -> list[str]:
    return [sys.executable, str(_CHILD), mode]


def test_a_dead_companion_never_reports_a_clean_exit(tmp_path: Path) -> None:
    companion = McpCompanion(_child("exit"), {})
    companion.start()
    assert companion._proc is not None
    _ = companion._proc.wait(timeout=10)
    assert companion.exit_code() == 1


def test_watch_chrome_exits_nonzero_and_cleans_up_when_the_companion_dies(tmp_path: Path) -> None:
    browser = subprocess.Popen(_child("sleep"))  # noqa: S603
    companion = McpCompanion(_child("exit"), {})
    try:
        with pytest.raises(SystemExit) as exc:
            bd.watch_chrome(
                tmp_path, browser, timers=system_clock(), poll_interval_s=0.01, companion=companion
            )
        assert exc.value.code == 1
        assert browser.poll() is None
    finally:
        browser.terminate()
        _ = browser.wait(timeout=5)


@pytest.mark.requires_host("linux")
def test_stop_terminates_a_running_companion(tmp_path: Path) -> None:
    companion = McpCompanion(_child("sleep"), {})
    companion.start()
    assert companion.exit_code() is None
    proc = companion._proc
    assert proc is not None
    companion.stop()
    assert proc.poll() is not None


@pytest.mark.requires_host("linux")
def test_stop_kills_a_companion_that_ignores_sigterm(tmp_path: Path) -> None:
    companion = McpCompanion(_child("stubborn"), {}, stop_timeout_s=0.3)
    companion.start()
    proc = companion._proc
    assert proc is not None
    time.sleep(0.5)
    companion.stop()
    assert proc.poll() == -9
