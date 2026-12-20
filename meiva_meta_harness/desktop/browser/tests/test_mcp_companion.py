"""The in-unit browser-mcp child the browser daemon always hosts."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest
from loguru import logger

import meiva_meta_harness.desktop.browser.daemon as bd
from base.clock.tests.fakes import system_clock
from meiva_meta_harness.desktop.browser.mcp_companion import McpCompanion, companion_argv
from meiva_meta_harness.desktop.browser.mcp_daemon import parse_args as parse_mcp_args

_CHILD = Path(__file__).with_name("companion_child.py")


def _child(mode: str) -> list[str]:
    return [sys.executable, str(_CHILD), mode]


def test_companion_argv_targets_the_browser_daemons_mcp_child_with_the_explicit_socket(
    tmp_path: Path,
) -> None:
    argv = companion_argv(
        python=sys.executable,
        home=tmp_path,
        cdp_port=9333,
        socket=tmp_path / "m.sock",
        launch=["--machine-name", "desk"],
    )
    assert argv[1:3] == ["-m", "meiva_meta_harness.desktop.browser.mcp_daemon"]
    parsed = parse_mcp_args(argv[3:])
    assert (parsed.home, parsed.cdp_port, parsed.socket) == (tmp_path, 9333, tmp_path / "m.sock")


def test_companion_argv_hands_on_the_units_launch_flags(tmp_path: Path) -> None:
    argv = companion_argv(
        python=sys.executable,
        home=tmp_path,
        cdp_port=9222,
        socket=tmp_path / "m.sock",
        launch=["--machine-name", "desk"],
    )
    parsed = parse_mcp_args(argv[3:])
    assert parsed.machine_name == "desk"


def test_mcp_entry_keeps_its_default_socket_without_the_flag() -> None:
    assert parse_mcp_args(["--machine-name", "desk"]).socket is None


def test_browser_daemon_requires_a_non_blank_machine_name() -> None:
    assert bd.parse_args(["--machine-name", " desk "]).launch.name == "desk"
    with pytest.raises(SystemExit):
        _ = bd.parse_args([])
    with pytest.raises(SystemExit):
        _ = bd.parse_args(["--machine-name", "   "])


def test_browser_daemon_refuses_the_retired_mcp_socket_flag(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        _ = bd.parse_args(["--machine-name", "desk", "--mcp-socket", str(tmp_path / "x.sock")])


def test_a_dead_companion_never_reports_a_clean_exit(tmp_path: Path) -> None:
    companion = McpCompanion(_child("exit"), {})
    companion.start()
    assert companion._proc is not None
    _ = companion._proc.wait(timeout=10)
    assert companion.exit_code() == 1


def test_start_logs_the_companion_socket(tmp_path: Path) -> None:
    sock = tmp_path / "m.sock"
    companion = McpCompanion(
        [sys.executable, str(_CHILD), "exit", "--socket", str(sock), "--machine-name", "desk"],
        {},
    )
    messages: list[str] = []
    sink_id = logger.add(messages.append, level="INFO", format="{message}")
    try:
        companion.start()
        assert companion._proc is not None
        _ = companion._proc.wait(timeout=10)
    finally:
        logger.remove(sink_id)
    assert any(f"--socket {sock}" in message for message in messages)
    assert not any("desk" in message for message in messages)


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


@pytest.mark.requires_host("linux")
def test_stop_leaves_no_companion_process_behind(tmp_path: Path) -> None:
    companion = McpCompanion(_child("sleep"), {})
    companion.start()
    proc = companion._proc
    assert proc is not None
    assert psutil.Process(proc.pid).is_running()
    companion.stop()
    assert not psutil.pid_exists(proc.pid)
