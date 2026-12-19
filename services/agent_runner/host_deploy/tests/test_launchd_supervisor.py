from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from pathlib import Path

from base.host.system.process_supervisor import (
    ProcessStatus,
    ServiceRef,
    ServiceState,
    UnitSpec,
)
from services.agent_runner.host_deploy.launchd import (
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
        self, args: Sequence[str], _env: dict[str, str] | None, /, *, cwd: Path | None = None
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

    class _Phase:
        def __init__(self, name: str) -> None:
            phases.append(name)

        def __enter__(self) -> None:
            return None

        def __exit__(self, *_args: object) -> None:
            return None

    def _scope(name: str) -> AbstractContextManager[object]:
        return _Phase(name)

    restart_cmds = _Commands(
        (0, "\tstate = running\n\tpid = 123\n"),
        (0, ""),
        (0, "\tstate = running\n\tpid = 123\n"),
        (0, "\tstate = not running\n"),
        (0, ""),
    )
    LaunchdSupervisor(restart_cmds, ticker.sleep, ticker.monotonic).restart(
        _SERVICE, timeout_s=30.0, phase=_scope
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
