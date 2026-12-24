from __future__ import annotations

import logging
import stat
from collections.abc import Callable, Sequence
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
    loopback_ports,
    parse_launchctl_pid,
    process_release,
)

_SERVICE = ServiceRef("meiva.host.mini", 501)
_TARGET = "gui/501/meiva.host.mini"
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


def test_parse_launchctl_outputs() -> None:
    running = "gui/501/meiva.host.mini = {\n\tstate = running\n\tpid = 4242\n}\n"
    assert parse_launchctl_pid(running) == 4242
    assert parse_launchctl_pid("\tstate = not running\n\tpid = 4242\n") is None
    assert parse_launchctl_pid("\tstate = waiting\n") is None
    assert parse_launchctl_pid("\tpid = 0\n") is None
    assert parse_launchctl_pid("") is None


def test_launchd_supervisor_status_command_lines() -> None:
    ticker = _Ticker()
    cmds = _Commands((113, ""))
    supervisor = LaunchdSupervisor(cmds, ticker.sleep, ticker.monotonic)
    assert supervisor.status(ServiceRef("meiva.host.other", 501)) == ProcessStatus(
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

    restart_cmds = _Commands(
        (0, "\tstate = running\n\tpid = 123\n"),
        (0, ""),
        (0, "\tstate = running\n\tpid = 123\n"),
        (0, "\tstate = not running\n"),
        (0, ""),
    )
    LaunchdSupervisor(restart_cmds, ticker.sleep, ticker.monotonic).restart(
        _SERVICE, timeout_s=30.0
    )
    assert restart_cmds.calls == [
        ["launchctl", "print", _TARGET],
        ["launchctl", "kill", "SIGTERM", _TARGET],
        ["launchctl", "print", _TARGET],
        ["launchctl", "print", _TARGET],
        ["launchctl", "kickstart", _TARGET],
    ]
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
    unit_path = tmp_path / "meiva.host.mini.plist"
    bootstrap_cmds = _Commands((113, ""), (0, ""))
    LaunchdSupervisor(bootstrap_cmds, ticker.sleep, ticker.monotonic).start(
        _SERVICE, unit_path=unit_path
    )
    assert bootstrap_cmds.calls == [
        ["launchctl", "print", _TARGET],
        ["launchctl", "bootstrap", "gui/501", str(unit_path)],
    ]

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


def test_launchd_supervisor_reload_times_out_and_raises_after_bootstrap_exhaustion(
    tmp_path: Path,
) -> None:
    ticker = _Ticker()
    unit_path = tmp_path / "meiva.host.mini.plist"
    _ = unit_path.write_bytes(b"<old/>")
    timeout_cmds = _Commands(
        (0, "\tstate = running\n\tpid = 7\n"),
        (0, ""),
        (0, ""),
    )
    with pytest.raises(TimeoutError, match="still runs after bootout"):
        _ = LaunchdSupervisor(timeout_cmds, ticker.sleep, ticker.monotonic).reload(
            UnitSpec(_SERVICE, unit_path, b"<new/>"), timeout_s=0.0
        )
    assert timeout_cmds.calls == [
        ["launchctl", "print", _TARGET],
        ["launchctl", "bootout", _TARGET],
        ["kill", "-0", "7"],
    ]
    # The old process may still run, so the definition is still the old one.
    assert unit_path.read_bytes() == b"<old/>"

    exhaust_ticker = _Ticker()
    exhaust_cmds = _Commands(
        (113, ""),
        *((1, "bootstrap busy") for _ in range(10)),
    )
    with pytest.raises(RuntimeError, match=r"launchctl bootstrap failed.*bootstrap busy"):
        _ = LaunchdSupervisor(exhaust_cmds, exhaust_ticker.sleep, exhaust_ticker.monotonic).reload(
            UnitSpec(_SERVICE, unit_path, b"<new/>"), timeout_s=1.0
        )
    assert exhaust_ticker.sleeps == [1.0] * 9
    assert exhaust_cmds.calls[-1] == [
        "launchctl",
        "bootstrap",
        "gui/501",
        str(unit_path),
    ]
    assert len(exhaust_cmds.calls) == 11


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
        (0, ""),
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
    with pytest.raises(TimeoutError, match="still runs after bootout"):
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
    unit_path = tmp_path / "meiva.host.mini.plist"
    _ = unit_path.write_bytes(b"<plist/>")
    stop_cmds = _Commands(
        (0, "\tstate = running\n\tpid = 9\n"),
        (36, "Boot-out failed: 36: Operation now in progress"),
        (0, ""),
        (1, ""),
        (0, "\tstate = not running\n"),
        (1, ""),
        (113, ""),
    )
    LaunchdSupervisor(stop_cmds, ticker.sleep, ticker.monotonic).stop(_SERVICE, timeout_s=2.0)
    assert stop_cmds.calls == [
        ["launchctl", "print", _TARGET],
        ["launchctl", "bootout", _TARGET],
        ["kill", "-0", "9"],
        # The process is gone; launchd still has the job, and then no longer.
        ["kill", "-0", "9"],
        ["launchctl", "print", _TARGET],
        ["kill", "-0", "9"],
        ["launchctl", "print", _TARGET],
    ]
    reload_cmds = _Commands(
        (0, "\tstate = running\n\tpid = 7\n"),
        (0, ""),
        (1, ""),
        (113, ""),
        (1, "busy"),
        (0, ""),
        (0, ""),
    )
    old_pid = LaunchdSupervisor(reload_cmds, ticker.sleep, ticker.monotonic).reload(
        UnitSpec(_SERVICE, unit_path, b"<new/>"), timeout_s=2.0
    )
    assert old_pid == 7
    assert unit_path.read_bytes() == b"<new/>"
    assert stat.S_IMODE(unit_path.stat().st_mode) == 0o600
    assert reload_cmds.calls == [
        ["launchctl", "print", _TARGET],
        ["launchctl", "bootout", _TARGET],
        ["kill", "-0", "7"],
        ["launchctl", "print", _TARGET],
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
    unit_path = tmp_path / "meiva.host.mini.plist"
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


def test_a_process_tells_its_release_and_its_ports(tmp_path: Path) -> None:
    releases = tmp_path.resolve() / "releases"
    sidecar = _Commands((0, f"{releases}/rel-1/.venv/bin/python -m x\n"), (0, "n/home\n"))
    assert process_release(7, releases, sidecar) == "rel-1"
    web = _Commands((0, "next-server\n"), (0, f"p7\nfcwd\nn{releases}/rel-2/ui/web\n"))
    assert process_release(7, releases, web) == "rel-2"
    launching = _Commands((0, "/toolchain/python /home/bin/node_entry.py\n"), (0, "n/home\n"))
    assert process_release(7, releases, launching) is None

    listening = "p7\nf10\nn127.0.0.1:8280\nf11\nn127.0.0.1:18281\nf15\nn192.0.2.1:18282\n"
    assert loopback_ports(7, _Commands((0, listening))) == (8280, 18281)
    assert loopback_ports(7, _Commands((1, ""))) == ()
