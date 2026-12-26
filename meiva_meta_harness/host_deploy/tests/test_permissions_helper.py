from collections.abc import Sequence
from pathlib import Path

import pytest

from base.host.env.process_lifecycle import DeployOperation
from base.host.env.processes import ProcessHomes
from meiva_meta_harness.host.system.systemd_supervisor import SystemdSupervisor
from meiva_meta_harness.host_deploy import LaunchdSupervisor, converge_permissions_helper


class _Runner:
    def __init__(self, code: int, output: str, *, error: Exception | None = None) -> None:
        self.error = error
        self.reply = code, output
        self.calls: list[
            tuple[Sequence[str], dict[str, str] | None, Path | None, DeployOperation]
        ] = []

    def __call__(
        self,
        args: Sequence[str],
        env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        self.calls.append((args, env, cwd, operation))
        if self.error is not None:
            raise self.error
        return self.reply


def _converge(
    tmp_path: Path,
    run: _Runner,
    *,
    platform: str = "darwin",
    launchd: bool = True,
    custom: bool = False,
) -> dict[str, object] | str | None:
    homes = ProcessHomes(tmp_path / "user", tmp_path / "host", tmp_path / "data")
    agents = homes.user_home / "Library" / "LaunchAgents"
    return converge_permissions_helper(
        tmp_path / "release",
        homes=homes,
        agents_dir=tmp_path / "custom" if custom else agents,
        supervisor=LaunchdSupervisor(run, lambda _: None, lambda: 0.0)
        if launchd
        else SystemdSupervisor(),
        path_env="/opt/tools/bin",
        network={},
        run_subprocess=run,
        platform=platform,
    )


def test_only_standard_mac_launch_agents_run_the_helper(tmp_path: Path) -> None:
    run = _Runner(1, "unexpected")
    assert _converge(tmp_path, run, platform="linux") is None
    assert _converge(tmp_path, run, launchd=False) is None
    assert _converge(tmp_path, run, custom=True) is None
    assert run.calls == []


@pytest.mark.parametrize(
    "status", ["current", "rebuilt", "reloaded", "not_applicable", "skipped_unprovisioned"]
)
def test_helper_uses_release_and_deploy_homes(tmp_path: Path, status: str) -> None:
    run = _Runner(0, '{"status":"' + status + '","details":{"changed":false}}')
    assert _converge(tmp_path, run) == {"status": status, "details": {"changed": False}}
    [(args, env, cwd, operation)] = run.calls
    release = (tmp_path / "release").resolve()
    assert cwd == release and operation is DeployOperation.UV_PNPM
    assert args == [
        str(release / ".venv/bin/python"),
        "-I",
        "-B",
        "-X",
        "utf8",
        "-m",
        "meiva_meta_harness.desktop.permissions_helper",
        "converge",
        "--home",
        str(tmp_path / "data"),
        "--host-home",
        str(tmp_path / "host"),
        "--json",
    ]
    assert env is not None and env["PATH"] == "/opt/tools/bin"
    assert env["MEIVA_HOME"] == str(tmp_path / "data")
    assert env["MEIVA_NODE_HOME"] == str(tmp_path / "host")


@pytest.mark.parametrize(
    ("code", "output", "reason"),
    [
        (1, '{"status":"error","error":"build failed"}', "build failed"),
        (124, "python timed out", "timed out"),
        (0, "garbage", "invalid"),
        (0, '{"status":"unknown"}', "invalid"),
        (1, '{"status":"current"}', "exit=1"),
    ],
)
def test_helper_rejects_bad_results(tmp_path: Path, code: int, output: str, reason: str) -> None:
    result = _converge(tmp_path, _Runner(code, output))
    assert isinstance(result, str) and reason in result


def test_helper_returns_launch_errors(tmp_path: Path) -> None:
    run = _Runner(0, "", error=OSError("no interpreter"))
    assert _converge(tmp_path, run) == "no interpreter"
