# meiva:note
# The installer renders one launchd plist per host and runs one shell script. The script runs for
# real against a temp home with a fake launchctl that stands in for the keeper's first pass, so the
# install, the unload-on-silence rollback and the no-op re-run are exercised, not described.
from __future__ import annotations

import os
import plistlib
import shlex
import stat
import subprocess
from pathlib import Path

from scripts.host_ops.host_deploy.fleet_config import FleetHostTarget
from scripts.host_ops.host_deploy.tailscale_keeper import keeper_label, plan_target, run

_LABEL = keeper_label("mini")


def _target(tmp_path: Path) -> FleetHostTarget:
    return FleetHostTarget(
        name="mini",
        ssh_target=None,
        host_home=str(tmp_path / "host"),
        python_bin="/opt/py/bin/python3",
        uv_bin="/opt/uv/bin/uv",
        node_bin="/opt/node/bin/node",
        pnpm_bin="/opt/pnpm/bin/pnpm",
        host_label="io.meiva.host.mini",
        web_label=None,
        node_name="mini",
    )


class _LocalOps:
    """A host connection that is this machine: files are local, scripts run under a fake PATH."""

    def __init__(self, home: Path, fake: Path) -> None:
        self.home, self.fake = home, fake

    def user_home(self) -> str:
        return str(self.home)

    def read(self, path: str) -> bytes | None:
        target = Path(path)
        return target.read_bytes() if target.is_file() else None

    def write(self, path: str, data: bytes) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        _ = target.write_bytes(data)

    def sh(self, script: str, stdin: bytes = b"") -> tuple[int, bytes]:
        env = {**os.environ, "PATH": f"{self.fake}:{os.environ['PATH']}"}
        done = subprocess.run(  # noqa: S603
            ["sh", "-c", script], input=stdin, capture_output=True, env=env, check=False
        )
        return done.returncode, done.stdout


def _fake_launchctl(tmp_path: Path, *, keeper_reports: bool) -> tuple[Path, Path]:
    fake = tmp_path / "fakebin"
    fake.mkdir()
    log = tmp_path / "launchctl.log"
    state = tmp_path / "host" / "run" / "tailscale-state.json"
    kick = f"mkdir -p {shlex.quote(str(state.parent))}; echo '{{}}' > {shlex.quote(str(state))}"
    _ = (fake / "launchctl").write_text(
        f'#!/bin/sh\necho "$@" >> {shlex.quote(str(log))}\n'
        f'case "$1" in kickstart) {kick if keeper_reports else ":"};; esac\nexit 0\n'
    )
    _ = (fake / "sleep").write_text("#!/bin/sh\nexit 0\n")
    for tool in fake.iterdir():
        tool.chmod(0o755)
    return fake, log


def test_the_plist_runs_the_keeper_every_thirty_seconds_in_the_gui_session(tmp_path: Path) -> None:
    target = _target(tmp_path)
    plan = plan_target(_LocalOps(tmp_path, tmp_path), target)
    payload = plistlib.loads(plan.plist)
    assert plan.label == _LABEL == payload["Label"]
    assert payload["StartInterval"] == 30 and payload["RunAtLoad"] is True
    assert "KeepAlive" not in payload
    assert payload["Umask"] == 63
    assert payload["ProgramArguments"] == [
        f"{target.host_home}/current/.venv/bin/python",
        "-m",
        "services.agent_runner.tailscale_keeper.keeper",
    ]
    assert payload["EnvironmentVariables"]["MEIVA_HOME"] == target.host_home
    assert plan.changed


def test_apply_installs_loads_and_a_second_run_changes_nothing(tmp_path: Path) -> None:
    target = _target(tmp_path)
    fake, log = _fake_launchctl(tmp_path, keeper_reports=True)
    ops = _LocalOps(tmp_path, fake)
    first = run([target], apply=True, rid="r1", ops_factory=lambda _t, _c: ops)
    assert first["ok"] is True
    installed = tmp_path / "Library" / "LaunchAgents" / f"{_LABEL}.plist"
    assert installed.is_file()
    assert stat.S_IMODE(installed.stat().st_mode) == 0o600
    calls = log.read_text()
    assert f"bootstrap gui/{os.getuid()} {installed}" in calls
    assert f"kickstart -k gui/{os.getuid()}/{_LABEL}" in calls
    second = run([target], apply=True, rid="r2", ops_factory=lambda _t, _c: ops)
    assert second["ok"] is True and second["targets"][0]["changed"] is False  # pyright: ignore[reportIndexIssue, reportArgumentType]


def test_a_keeper_that_never_reports_is_unloaded_and_removed(tmp_path: Path) -> None:
    target = _target(tmp_path)
    fake, log = _fake_launchctl(tmp_path, keeper_reports=False)
    ops = _LocalOps(tmp_path, fake)
    report = run([target], apply=True, rid="r1", ops_factory=lambda _t, _c: ops)
    assert report["ok"] is False
    assert not (tmp_path / "Library" / "LaunchAgents" / f"{_LABEL}.plist").exists()
    assert log.read_text().strip().splitlines()[-1] == f"bootout gui/{os.getuid()}/{_LABEL}"
