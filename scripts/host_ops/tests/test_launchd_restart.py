from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path

import pytest

from scripts.host_ops.host_deploy.launchd import (
    graceful_restart_launchd_service,
    parse_launchctl_pid,
)
from services.agent_runner.host_deploy import parse_launchctl_arguments


def test_parse_launchctl_pid_cases() -> None:
    running = "gui/501/io.meiva.host.mini = {\n\tstate = running\n\tpid = 4242\n}\n"
    assert parse_launchctl_pid(running) == 4242
    assert parse_launchctl_pid("\tstate = not running\n\tpid = 4242\n") is None
    assert parse_launchctl_pid("\tstate = waiting\n") is None
    assert parse_launchctl_pid("\tpid = 0\n") is None
    assert parse_launchctl_pid("") is None


def test_parse_launchctl_arguments_reads_only_the_loaded_arguments_block() -> None:
    printed = (
        "gui/501/io.meiva.host.mini = {\n\tactive count = 1\n\tstate = running\n\n"
        "\tprogram = /py\n\targuments = {\n\t\t/py\n\t\t/h/bin/node_entry.py\n"
        "\t\t--browser-origin\n\t\thttp://localhost:8290\n\t}\n\n"
        "\tenvironment = {\n\t\tMEIVA_HOME => /h\n\t}\n}\n"
    )
    assert parse_launchctl_arguments(printed) == (
        "/py",
        "/h/bin/node_entry.py",
        "--browser-origin",
        "http://localhost:8290",
    )
    assert parse_launchctl_arguments("gui/501/x = {\n\tstate = waiting\n}\n") is None


def test_graceful_restart_running_pid_exits_cleanly_then_kickstarts() -> None:
    calls: list[list[str]] = []
    sleeps: list[float] = []
    mono = [0.0]
    print_outputs = iter(
        [
            (0, "\tstate = running\n\tpid = 12345\n"),
            (0, "\tstate = running\n\tpid = 12345\n"),
            (0, "\tstate = not running\n"),
        ]
    )

    def fake_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        calls.append(list(args))
        if args[:2] == ["launchctl", "print"]:
            return next(print_outputs)
        return 0, ""

    def fake_sleep(secs: float) -> None:
        sleeps.append(secs)
        mono[0] += secs

    graceful_restart_launchd_service(
        "gui/501/io.meiva.host.mini",
        run_subprocess=fake_run,
        sleep=fake_sleep,
        monotonic=lambda: mono[0],
        graceful_timeout_s=30.0,
        poll_s=0.25,
    )

    assert calls == [
        ["launchctl", "print", "gui/501/io.meiva.host.mini"],
        ["launchctl", "kill", "SIGTERM", "gui/501/io.meiva.host.mini"],
        ["launchctl", "print", "gui/501/io.meiva.host.mini"],
        ["launchctl", "print", "gui/501/io.meiva.host.mini"],
        ["launchctl", "kickstart", "gui/501/io.meiva.host.mini"],
    ]
    assert sleeps == [0.25]
    assert not any("-k" in cmd for cmd in calls)


def test_graceful_restart_skips_kickstart_when_keepalive_respawns_new_pid() -> None:
    calls: list[list[str]] = []
    mono = [0.0]
    print_outputs = iter(
        [
            (0, "\tstate = running\n\tpid = 12345\n"),
            (0, "\tstate = running\n\tpid = 67890\n"),
        ]
    )

    def fake_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        calls.append(list(args))
        if args[:2] == ["launchctl", "print"]:
            return next(print_outputs)
        return 0, ""

    graceful_restart_launchd_service(
        "gui/501/io.meiva.host.mini",
        run_subprocess=fake_run,
        sleep=lambda secs: mono.__setitem__(0, mono[0] + secs),
        monotonic=lambda: mono[0],
        graceful_timeout_s=30.0,
    )

    assert calls == [
        ["launchctl", "print", "gui/501/io.meiva.host.mini"],
        ["launchctl", "kill", "SIGTERM", "gui/501/io.meiva.host.mini"],
        ["launchctl", "print", "gui/501/io.meiva.host.mini"],
    ]
    assert not any("kickstart" in cmd for cmd in calls)


def test_graceful_restart_falls_back_to_kickstart_k_after_timeout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[list[str]] = []
    sleeps: list[float] = []
    mono = [0.0]

    def fake_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        calls.append(list(args))
        if args[:2] == ["launchctl", "print"]:
            return 0, "\tstate = running\n\tpid = 12345\n"
        return 0, ""

    def fake_sleep(secs: float) -> None:
        sleeps.append(secs)
        mono[0] += secs

    with caplog.at_level(logging.WARNING):
        graceful_restart_launchd_service(
            "gui/501/io.meiva.host.mini",
            run_subprocess=fake_run,
            sleep=fake_sleep,
            monotonic=lambda: mono[0],
            graceful_timeout_s=0.5,
            poll_s=0.25,
        )

    assert calls[0] == ["launchctl", "print", "gui/501/io.meiva.host.mini"]
    assert calls[1] == ["launchctl", "kill", "SIGTERM", "gui/501/io.meiva.host.mini"]
    assert calls[-1] == ["launchctl", "kickstart", "-k", "gui/501/io.meiva.host.mini"]
    assert len(sleeps) == 2
    assert any("falling back to launchctl kickstart -k" in rec.message for rec in caplog.records)


def test_graceful_restart_stopped_service_kickstarts_without_k() -> None:
    calls: list[list[str]] = []
    mono = [0.0]

    def fake_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        calls.append(list(args))
        if args[:2] == ["launchctl", "print"]:
            return 113, "Could not find service"
        return 0, ""

    graceful_restart_launchd_service(
        "gui/501/io.meiva.host.mini",
        run_subprocess=fake_run,
        sleep=lambda secs: mono.__setitem__(0, mono[0] + secs),
        monotonic=lambda: mono[0],
    )

    assert calls == [
        ["launchctl", "print", "gui/501/io.meiva.host.mini"],
        ["launchctl", "kickstart", "gui/501/io.meiva.host.mini"],
    ]


def test_graceful_restart_raises_when_kickstart_fails() -> None:
    def fake_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        if args[:2] == ["launchctl", "print"]:
            return 0, "\tstate = not running\n"
        return 1, "Operation not permitted"

    with pytest.raises(RuntimeError, match="Operation not permitted"):
        graceful_restart_launchd_service(
            "gui/501/io.meiva.host.mini",
            run_subprocess=fake_run,
            sleep=lambda _secs: None,
            monotonic=lambda: 0.0,
        )
