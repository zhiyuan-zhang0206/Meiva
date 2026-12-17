from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from services.agent_runner.tailscale_keeper import keeper
from services.agent_runner.tailscale_keeper.keeper import CommandResult


class _Runner:
    def __init__(self, status: CommandResult) -> None:
        self.status = status
        self.calls: list[list[str]] = []

    def __call__(self, cmd: Sequence[str], timeout_s: float) -> CommandResult:
        _ = timeout_s
        self.calls.append(list(cmd))
        if "status" in cmd:
            return self.status
        return CommandResult(0, "", "")


def _which(path: str | None) -> Callable[[str], str | None]:
    def which(name: str) -> str | None:
        return path if name == "tailscale" else None

    return which


def _status(state: str, rc: int = 0) -> CommandResult:
    return CommandResult(rc, json.dumps({"BackendState": state}), "")


def test_a_running_backend_is_left_alone() -> None:
    runner = _Runner(_status("Running"))
    seen = keeper.reconcile_once(which=_which("/bin/ts"), is_darwin=True, runner=runner)
    assert seen == (True, "Running")
    assert runner.calls == [["/bin/ts", "status", "--json"]]


def test_a_stopped_backend_is_brought_up() -> None:
    runner = _Runner(_status("Stopped"))
    seen = keeper.reconcile_once(which=_which("/bin/ts"), is_darwin=True, runner=runner)
    assert seen == (True, "Stopped")
    assert runner.calls == [["/bin/ts", "status", "--json"], ["/bin/ts", "up"]]


def test_an_unreachable_daemon_on_macos_opens_the_app_first() -> None:
    runner = _Runner(CommandResult(1, "", "not running"))
    _ = keeper.reconcile_once(
        which=_which("/bin/ts"), is_darwin=True, runner=runner, app_exists=True
    )
    assert [c[0] for c in runner.calls] == ["/bin/ts", "open", "/bin/ts"]
    assert runner.calls[1] == ["open", "-g", "-a", "Tailscale"]


def test_a_missing_cli_does_nothing_and_does_not_fail(tmp_path: Path) -> None:
    runner = _Runner(_status("Running"))
    seen = keeper.reconcile_once(which=_which(None), is_darwin=True, runner=runner, fallbacks=())
    assert seen == (False, None)
    assert runner.calls == []


def test_a_pass_on_a_host_without_the_cli_records_it_and_runs_nothing(tmp_path: Path) -> None:
    runner = _Runner(_status("Running"))
    keeper.run_pass(
        tmp_path,
        which=_which(None),
        is_darwin=True,
        app_exists=True,
        now=500.0,
        fallbacks=(),
        runner=runner,
    )
    assert runner.calls == []
    assert json.loads(keeper.state_path(tmp_path).read_text())["cli"] is False
    assert keeper.health_field(tmp_path, now=500.0) == {"state": "absent", "checked_at": 500.0}


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        ({"cli": True, "backend_state": "Running", "checked_at": 100.0}, "ok"),
        ({"cli": True, "backend_state": "Stopped", "checked_at": 100.0}, "degraded"),
        ({"cli": True, "backend_state": None, "checked_at": 100.0}, "degraded"),
        ({"cli": True, "backend_state": "Running", "checked_at": 1.0}, "unknown"),
    ],
)
def test_health_field_states(tmp_path: Path, record: dict[str, object], expected: str) -> None:
    path = keeper.state_path(tmp_path)
    path.parent.mkdir(parents=True)
    _ = path.write_text(json.dumps(record))
    assert keeper.health_field(tmp_path, now=110.0)["state"] == expected


def test_health_field_without_a_state_file_is_unknown(tmp_path: Path) -> None:
    assert keeper.health_field(tmp_path, now=1.0)["state"] == "unknown"


def test_a_degraded_tailscale_is_visible_without_failing_healthz(tmp_path: Path) -> None:
    from base.daemon import health_schema

    path = keeper.state_path(tmp_path)
    path.parent.mkdir(parents=True)
    _ = path.write_text(json.dumps({"cli": True, "backend_state": "Stopped", "checked_at": 100.0}))
    status, body = health_schema.render(
        {"name": "agent_host"},
        [],
        extra={"tailscale": keeper.health_field(tmp_path, now=101.0)},
    )
    assert status == 200  # a tailnet outage must not roll back a deploy that probes /healthz
    assert json.loads(body)["tailscale"]["state"] == "degraded"
