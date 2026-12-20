from __future__ import annotations

import logging
import stat
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from pathlib import Path

import pytest

from base.host.env.process_lifecycle import DeployOperation
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessStatus,
    ServiceRef,
    ServiceState,
    UnitSpec,
)
from meiva_meta_harness.host_deploy.launchd import (
    LaunchdSupervisor,
    parse_launchctl_arguments,
    parse_launchctl_pid,
)

_SERVICE = ServiceRef("io.meiva.host.mini", 501)
_TARGET = "gui/501/io.meiva.host.mini"
_Response = tuple[int, str]


class _Commands:
    def __init__(self, *responses: _Response | Callable[[list[str]], _Response]) -> None:
        self.calls: list[list[str]] = []
        self._responses = iter(responses)

    def __call__(
        self,
        args: Sequence[str],
        _env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        call = list(args)
        self.calls.append(call)
        response = next(self._responses)
        return response(call) if callable(response) else response


class _Ticker:
    def __init__(self) -> None:
        self.value = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.value += seconds


def _phase_scope(phases: list[str]) -> Callable[[str], AbstractContextManager[object]]:
    class _Phase:
        def __init__(self, name: str) -> None:
            phases.append(name)

        def __enter__(self) -> None:
            return None

        def __exit__(self, *_args: object) -> None:
            return None

    return _Phase


def test_parse_launchctl_outputs() -> None:
    running = "gui/501/io.meiva.host.mini = {\n\tstate = running\n\tpid = 4242\n}\n"
    assert parse_launchctl_pid(running) == 4242
    assert parse_launchctl_pid("\tstate = not running\n\tpid = 4242\n") is None
    assert parse_launchctl_pid("\tstate = waiting\n") is None
    assert parse_launchctl_pid("\tpid = 0\n") is None
    assert parse_launchctl_pid("") is None
    printed = (
        "gui/501/io.meiva.host.mini = {\n\tstate = running\n\n"
        "\targuments = {\n\t\t/py\n\t\t/h/bin/node_entry.py\n\t}\n}\n"
    )
    assert parse_launchctl_arguments(printed) == ("/py", "/h/bin/node_entry.py")
    assert parse_launchctl_arguments("gui/501/x = {\n\tstate = waiting\n}\n") is None


def test_launchd_supervisor_install_and_status_command_lines(tmp_path: Path) -> None:
    ticker = _Ticker()
    unit_path = tmp_path / "io.meiva.host.mini.plist"
    cmds = _Commands((0, ""), (0, ""), (113, ""))
    supervisor = LaunchdSupervisor(cmds, ticker.sleep, ticker.monotonic)
    supervisor.install(UnitSpec(_SERVICE, unit_path, b"<plist/>"), start=True)
    assert unit_path.read_bytes() == b"<plist/>"
    assert cmds.calls == [
        ["launchctl", "bootout", _TARGET],
        ["launchctl", "bootstrap", "gui/501", str(unit_path)],
    ]
    assert supervisor.status(ServiceRef("io.meiva.host.other", 501)) == ProcessStatus(
        ServiceState.NOT_LOADED
    )
    status_cmds = _Commands(
        (1, "boom"),
        (0, "\tstate = not running\n"),
        (0, "\tstate = running\n\tpid = 4242\n"),
    )
    status_supervisor = LaunchdSupervisor(status_cmds, ticker.sleep, ticker.monotonic)
    assert status_supervisor.status(_SERVICE) == ProcessStatus(ServiceState.UNKNOWN)
    assert status_supervisor.status(_SERVICE) == ProcessStatus(ServiceState.STOPPED)
    assert status_supervisor.status(_SERVICE) == ProcessStatus(ServiceState.RUNNING, 4242)


def test_launchd_supervisor_restart_command_lines() -> None:
    ticker = _Ticker()
    phases: list[str] = []

    restart_cmds = _Commands(
        (0, "\tstate = running\n\tpid = 123\n"),
        (0, ""),
        (0, "\tstate = running\n\tpid = 123\n"),
        (0, "\tstate = not running\n"),
        (0, ""),
    )
    LaunchdSupervisor(restart_cmds, ticker.sleep, ticker.monotonic).restart(
        _SERVICE, timeout_s=30.0, phase=_phase_scope(phases)
    )
    assert restart_cmds.calls == [
        ["launchctl", "print", _TARGET],
        ["launchctl", "kill", "SIGTERM", _TARGET],
        ["launchctl", "print", _TARGET],
        ["launchctl", "print", _TARGET],
        ["launchctl", "kickstart", _TARGET],
    ]
    assert phases == ["bootout", "bootstrap"]
    respawn = _Commands(
        (0, "\tstate = running\n\tpid = 1\n"),
        (0, ""),
        (0, "\tstate = running\n\tpid = 2\n"),
    )
    LaunchdSupervisor(respawn, ticker.sleep, ticker.monotonic).restart(_SERVICE, timeout_s=1.0)
    assert respawn.calls[-1] == ["launchctl", "print", _TARGET]
    timeout = _Commands(
        (0, "\tstate = running\n\tpid = 1\n"),
        (0, ""),
        lambda _args: (0, "\tstate = running\n\tpid = 1\n"),
        (0, ""),
        (0, "\tstate = running\n\tpid = 1\n"),
        (0, ""),
        (0, ""),
    )
    LaunchdSupervisor(timeout, ticker.sleep, ticker.monotonic).restart(_SERVICE, timeout_s=0.0)
    assert timeout.calls[-1] == ["launchctl", "kickstart", "-k", _TARGET]


def test_launchd_supervisor_start_bootstraps_kickstarts_or_keeps_running(
    tmp_path: Path,
) -> None:
    ticker = _Ticker()
    unit_path = tmp_path / "io.meiva.host.mini.plist"
    phases: list[str] = []
    bootstrap_cmds = _Commands((113, ""), (0, ""))
    LaunchdSupervisor(bootstrap_cmds, ticker.sleep, ticker.monotonic).start(
        _SERVICE, unit_path=unit_path, phase=_phase_scope(phases)
    )
    assert bootstrap_cmds.calls == [
        ["launchctl", "print", _TARGET],
        ["launchctl", "bootstrap", "gui/501", str(unit_path)],
    ]
    assert phases == ["bootstrap"]

    stopped_cmds = _Commands((0, "\tstate = not running\n"), (0, ""))
    LaunchdSupervisor(stopped_cmds, ticker.sleep, ticker.monotonic).start(_SERVICE)
    assert stopped_cmds.calls == [
        ["launchctl", "print", _TARGET],
        ["launchctl", "kickstart", _TARGET],
    ]

    running_cmds = _Commands((0, "\tstate = running\n\tpid = 5\n"))
    LaunchdSupervisor(running_cmds, ticker.sleep, ticker.monotonic).start(
        _SERVICE, unit_path=unit_path
    )
    assert running_cmds.calls == [["launchctl", "print", _TARGET]]


def test_launchd_supervisor_install_rewrites_mode_and_skips_bootout_without_replace(
    tmp_path: Path,
) -> None:
    ticker = _Ticker()
    unit_path = tmp_path / "io.meiva.host.mini.plist"
    _ = unit_path.write_bytes(b"<plist/>")
    unit_path.chmod(0o644)
    unit = UnitSpec(_SERVICE, unit_path, b"<plist/>", mode=0o600)

    write_only_cmds = _Commands()
    supervisor = LaunchdSupervisor(write_only_cmds, ticker.sleep, ticker.monotonic)
    supervisor.install(unit)
    assert stat.S_IMODE(unit_path.stat().st_mode) == 0o600
    assert write_only_cmds.calls == []

    skip_bootout_cmds = _Commands((0, ""))
    LaunchdSupervisor(skip_bootout_cmds, ticker.sleep, ticker.monotonic).install(
        unit, start=True, replace_loaded=False
    )
    assert skip_bootout_cmds.calls == [["launchctl", "bootstrap", "gui/501", str(unit_path)]]


def test_launchd_supervisor_reload_times_out_and_raises_after_bootstrap_exhaustion(
    tmp_path: Path,
) -> None:
    ticker = _Ticker()
    unit_path = tmp_path / "io.meiva.host.mini.plist"
    timeout_cmds = _Commands(
        (0, "\tstate = running\n\tpid = 7\n"),
        (0, ""),
        (0, ""),
    )
    with pytest.raises(TimeoutError, match="still runs after bootout"):
        _ = LaunchdSupervisor(timeout_cmds, ticker.sleep, ticker.monotonic).reload(
            _SERVICE, unit_path=unit_path, timeout_s=0.0
        )
    assert timeout_cmds.calls == [
        ["launchctl", "print", _TARGET],
        ["launchctl", "bootout", _TARGET],
        ["kill", "-0", "7"],
    ]

    exhaust_ticker = _Ticker()
    exhaust_cmds = _Commands(
        (113, ""),
        (0, ""),
        *((1, "bootstrap busy") for _ in range(10)),
    )
    with pytest.raises(RuntimeError, match=r"launchctl bootstrap failed.*bootstrap busy"):
        _ = LaunchdSupervisor(exhaust_cmds, exhaust_ticker.sleep, exhaust_ticker.monotonic).reload(
            _SERVICE, unit_path=unit_path, timeout_s=1.0
        )
    assert exhaust_ticker.sleeps == [1.0] * 9
    assert exhaust_cmds.calls[-1] == [
        "launchctl",
        "bootstrap",
        "gui/501",
        str(unit_path),
    ]
    assert len(exhaust_cmds.calls) == 12


def test_launchd_supervisor_stop_reports_errors_and_timeout() -> None:
    ticker = _Ticker()
    print_failure = _Commands((1, "not permitted"))
    with pytest.raises(RuntimeError, match=r"launchctl print failed.*not permitted"):
        LaunchdSupervisor(print_failure, ticker.sleep, ticker.monotonic).stop(
            _SERVICE, timeout_s=1.0
        )

    bootout_failure = _Commands(
        (0, "\tstate = running\n\tpid = 9\n"),
        (1, "denied"),
    )
    with pytest.raises(RuntimeError, match=r"launchctl bootout failed.*denied"):
        LaunchdSupervisor(bootout_failure, ticker.sleep, ticker.monotonic).stop(
            _SERVICE, timeout_s=1.0
        )

    stop_timeout = _Commands(
        (0, "\tstate = running\n\tpid = 9\n"),
        (0, ""),
        (0, ""),
    )
    with pytest.raises(TimeoutError, match="did not exit after bootout"):
        LaunchdSupervisor(stop_timeout, ticker.sleep, ticker.monotonic).stop(
            _SERVICE, timeout_s=0.0
        )
    assert stop_timeout.calls == [
        ["launchctl", "print", _TARGET],
        ["launchctl", "bootout", _TARGET],
        ["kill", "-0", "9"],
    ]


def test_launchd_supervisor_kickstart_failure_and_restart_timeout_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ticker = _Ticker()
    kickstart_failure = _Commands(
        (0, "\tstate = not running\n"),
        (1, "Operation not permitted"),
    )
    with pytest.raises(RuntimeError, match=r"launchctl kickstart failed.*Operation not permitted"):
        LaunchdSupervisor(kickstart_failure, ticker.sleep, ticker.monotonic).start(_SERVICE)
    assert kickstart_failure.calls == [
        ["launchctl", "print", _TARGET],
        ["launchctl", "kickstart", _TARGET],
    ]

    timeout_ticker = _Ticker()
    timeout_cmds = _Commands(
        (0, "\tstate = running\n\tpid = 1\n"),
        (0, ""),
        lambda _args: (0, "\tstate = running\n\tpid = 1\n"),
        lambda _args: (0, "\tstate = running\n\tpid = 1\n"),
        lambda _args: (0, "\tstate = running\n\tpid = 1\n"),
        (0, ""),
    )
    with caplog.at_level(logging.WARNING):
        LaunchdSupervisor(timeout_cmds, timeout_ticker.sleep, timeout_ticker.monotonic).restart(
            _SERVICE, timeout_s=0.5
        )
    assert timeout_ticker.sleeps == [0.25, 0.25]
    assert any(
        "falling back to launchctl kickstart -k" in record.message for record in caplog.records
    )
    assert timeout_cmds.calls[-1] == ["launchctl", "kickstart", "-k", _TARGET]


def test_launchd_supervisor_stop_reload_and_remove_command_lines(tmp_path: Path) -> None:
    ticker = _Ticker()
    unit_path = tmp_path / "io.meiva.host.mini.plist"
    _ = unit_path.write_bytes(b"<plist/>")
    stop_cmds = _Commands(
        (0, "\tstate = running\n\tpid = 9\n"),
        (0, ""),
        (0, ""),
        lambda _args: (1, ""),
    )
    LaunchdSupervisor(stop_cmds, ticker.sleep, ticker.monotonic).stop(_SERVICE, timeout_s=2.0)
    assert stop_cmds.calls == [
        ["launchctl", "print", _TARGET],
        ["launchctl", "bootout", _TARGET],
        ["kill", "-0", "9"],
        ["kill", "-0", "9"],
    ]
    reload_cmds = _Commands(
        (0, "\tstate = running\n\tpid = 7\n"),
        (0, ""),
        (1, ""),
        (1, "busy"),
        (0, ""),
        (0, ""),
    )
    old_pid = LaunchdSupervisor(reload_cmds, ticker.sleep, ticker.monotonic).reload(
        _SERVICE, unit_path=unit_path, timeout_s=2.0
    )
    assert old_pid == 7
    assert reload_cmds.calls == [
        ["launchctl", "print", _TARGET],
        ["launchctl", "bootout", _TARGET],
        ["kill", "-0", "7"],
        ["launchctl", "bootstrap", "gui/501", str(unit_path)],
        ["launchctl", "bootstrap", "gui/501", str(unit_path)],
        ["launchctl", "kickstart", _TARGET],
    ]
    remove_cmds = _Commands((0, ""))
    LaunchdSupervisor(remove_cmds, ticker.sleep, ticker.monotonic).remove(
        _SERVICE, unit_path=unit_path
    )
    assert remove_cmds.calls == [["launchctl", "bootout", _TARGET]]
    assert not unit_path.exists()


def test_launchd_supervisor_remove_unlinks_unit_before_bootout(tmp_path: Path) -> None:
    ticker = _Ticker()
    unit_path = tmp_path / "io.meiva.host.mini.plist"
    _ = unit_path.write_bytes(b"<plist/>")

    def _expect_removed(args: list[str]) -> _Response:
        assert args == ["launchctl", "bootout", _TARGET]
        assert not unit_path.exists()
        return 0, ""

    remove_cmds = _Commands(_expect_removed)
    LaunchdSupervisor(remove_cmds, ticker.sleep, ticker.monotonic).remove(
        _SERVICE, unit_path=unit_path
    )
    assert remove_cmds.calls == [["launchctl", "bootout", _TARGET]]
    assert not unit_path.exists()
