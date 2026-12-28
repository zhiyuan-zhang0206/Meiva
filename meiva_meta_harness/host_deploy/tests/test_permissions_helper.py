from collections.abc import Sequence
from pathlib import Path

import pytest

from base.host.env.process_lifecycle import DeployOperation
from base.host.env.processes import ProcessHomes
from meiva_meta_harness.host.system.systemd_supervisor import SystemdSupervisor
from meiva_meta_harness.host_deploy import (
    HostLayout,
    LaunchdSupervisor,
    converge_permissions_helper,
)


class _Runner:
    def __init__(
        self,
        code: int,
        response: str | None,
        *,
        output: str = "tool warning",
        error: Exception | None = None,
    ) -> None:
        self.response = response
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
        if self.response is not None:
            out = Path(args[args.index("--out") + 1])
            _ = out.write_text(self.response, encoding="utf-8")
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
    assert not (tmp_path / "host").exists()


@pytest.mark.parametrize(
    "status", ["current", "rebuilt", "reloaded", "not_applicable", "skipped_unprovisioned"]
)
@pytest.mark.parametrize("package", ["meiva_meta_harness", "mmhr"])
def test_helper_uses_release_and_deploy_homes(tmp_path: Path, status: str, package: str) -> None:
    (tmp_path / "release/.venv/lib/python3.12/site-packages" / package).mkdir(parents=True)
    run = _Runner(0, '{"status":"' + status + '","details":{"changed":false}}')
    assert _converge(tmp_path, run) == {"status": status, "details": {"changed": False}}
    [(args, env, cwd, operation)] = run.calls
    release = (tmp_path / "release").resolve()
    assert cwd == release and operation is DeployOperation.UV_PNPM
    out = Path(args[-1])
    assert out.parent.parent == HostLayout(tmp_path / "host").deploy_staging_dir
    assert out.parent.name.startswith(".helper-") and out.name == "helper.json"
    assert not out.parent.exists()
    assert args == [
        str(release / ".venv/bin/python"),
        "-I",
        "-B",
        "-X",
        "utf8",
        "-m",
        f"{package}.desktop.permissions_helper",
        "converge",
        "--home",
        str(tmp_path / "data"),
        "--host-home",
        str(tmp_path / "host"),
        "--out",
        str(out),
    ]
    assert env is not None and env["PATH"] == "/opt/tools/bin"
    assert env["MEIVA_HOME"] == str(tmp_path / "data")
    assert env["MEIVA_NODE_HOME"] == str(tmp_path / "host")


def test_helper_reads_failure_from_file_even_with_noisy_output(tmp_path: Path) -> None:
    run = _Runner(1, '{"status":"error","error":"build failed"}', output="log\nwarning")
    assert _converge(tmp_path, run) == "build failed"
    assert not Path(run.calls[0][0][-1]).parent.exists()


@pytest.mark.parametrize("response", [None, "garbage", '{"status":"unknown"}', "[]"])
def test_console_json_cannot_substitute_for_a_valid_result(
    tmp_path: Path, response: str | None
) -> None:
    run = _Runner(0, response, output='{"status":"current"}')
    assert _converge(tmp_path, run) == "invalid helper response"


@pytest.mark.parametrize("response", [None, "garbage", '{"status":"current"}'])
def test_failed_process_without_error_file_uses_last_line(
    tmp_path: Path, response: str | None
) -> None:
    run = _Runner(124, response, output="log\npython timed out\n")
    assert _converge(tmp_path, run) == "exit=124: python timed out"


def test_helper_returns_launch_errors(tmp_path: Path) -> None:
    run = _Runner(0, "", error=OSError("no interpreter"))
    assert _converge(tmp_path, run) == "no interpreter"
