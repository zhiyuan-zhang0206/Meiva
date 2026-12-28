from __future__ import annotations

import plistlib
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from stat import S_IMODE

import pytest
from pydantic import TypeAdapter

from base.host.env.credential_contract import FORBIDDEN_ENV_NAMES
from base.host.env.process_lifecycle import DeployOperation
from meiva_meta_harness.host.system.process_supervisor import ServiceState
from meiva_meta_harness.host.system.tests.fake_process_supervisor import FakeProcessSupervisor
from meiva_meta_harness.host_deploy.config import HostUnitConfig, LocalDeployConfig
from meiva_meta_harness.host_deploy.launchd import LaunchdSupervisor
from meiva_meta_harness.host_root.config import RootConfig, root_plist_label
from meiva_meta_harness.host_root.install import (
    RUST_ROOT_BINARY,
    check_aqua_gui_session,
    install_root,
    render_root_plist,
    render_root_systemd_unit,
    require_restartable_root,
    root_unit_status,
    staged_rust_root_binary,
    uninstall_root,
)


def _config(tmp_path: Path) -> RootConfig:
    host_home = tmp_path / "host"
    user_home = tmp_path / "user"
    meiva_home = user_home / ".meiva"
    agents_dir = user_home / "Library" / "LaunchAgents"
    deploy = LocalDeployConfig(
        python_bin=Path("/opt/toolchain/bin/python3.12"),
        uv_bin=Path("/opt/toolchain/bin/uv"),
        node_bin=Path("/opt/toolchain/bin/node"),
        pnpm_bin=Path("/opt/toolchain/bin/pnpm"),
        host_label="meiva.host.mini",
        web_label="meiva.web.mini",
        host=HostUnitConfig(browser_session_db=host_home / "state" / "sessions.sqlite3"),
    )
    return RootConfig(
        node="mini",
        host_home=host_home,
        user_home=user_home,
        meiva_home=meiva_home,
        config_path=host_home / "host.json",
        agents_dir=agents_dir,
        local_port=18281,
        bind_host="127.0.0.1",
        root_port=18283,
        deploy=deploy,
        credentials_file=None,
        memory_search_uri=None,
        meiva_harness_executable=None,
    )


def _manager_runner(code: int, output: str):
    def run(
        args: Sequence[str],
        _env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        del cwd, operation
        assert list(args) == ["launchctl", "managername"]
        return code, output

    return run


_PLIST_DICT = TypeAdapter(dict[str, object])
_ENV_DICT = TypeAdapter(dict[str, str])


def test_render_root_plist_pins_aqua_session_and_excludes_credentials(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    raw = render_root_plist(cfg, python_bin=Path("/opt/root/bin/python3.12"))
    parsed = _PLIST_DICT.validate_python(plistlib.loads(raw))
    assert parsed["Label"] == "meiva.root.mini"
    assert parsed["LimitLoadToSessionType"] == "Aqua"
    assert parsed["KeepAlive"] is True
    assert parsed["RunAtLoad"] is True
    assert parsed["ProgramArguments"] == [
        "/opt/root/bin/python3.12",
        "-I",
        "-B",
        "-m",
        "meiva_meta_harness.host_root",
        "--host-home",
        str(cfg.host_home),
    ]
    assert parsed["WorkingDirectory"] == str(cfg.host_home)
    assert not (
        set(_ENV_DICT.validate_python(parsed["EnvironmentVariables"])) & FORBIDDEN_ENV_NAMES
    )


def test_check_aqua_gui_session_rejects_ssh_and_non_aqua() -> None:
    with pytest.raises(RuntimeError, match="SSH session"):
        check_aqua_gui_session(
            platform="darwin",
            environ={"SSH_CONNECTION": "10.0.0.1 12345 10.0.0.2 22"},
            run_subprocess=_manager_runner(0, "Aqua\n"),
        )
    with pytest.raises(RuntimeError, match="SSH session"):
        check_aqua_gui_session(
            platform="darwin",
            environ={"SSH_TTY": "/dev/ttys001"},
            run_subprocess=_manager_runner(0, "Aqua\n"),
        )
    with pytest.raises(RuntimeError, match="Background"):
        check_aqua_gui_session(
            platform="darwin",
            environ={},
            run_subprocess=_manager_runner(0, "Background\n"),
        )
    with pytest.raises(RuntimeError, match="unavailable"):
        check_aqua_gui_session(
            platform="darwin",
            environ={},
            run_subprocess=_manager_runner(1, ""),
        )
    check_aqua_gui_session(
        platform="darwin",
        environ={},
        run_subprocess=_manager_runner(0, "Aqua\n"),
    )
    check_aqua_gui_session(
        platform="linux",
        environ={"SSH_CONNECTION": "1 2 3 4"},
        run_subprocess=_manager_runner(1, ""),
    )


def test_install_status_and_uninstall_root_macos(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    supervisor = FakeProcessSupervisor()
    with pytest.raises(RuntimeError, match="SSH session"):
        _ = install_root(
            cfg,
            platform="darwin",
            environ={"SSH_CONNECTION": "1 2 3 4"},
            run_subprocess=_manager_runner(0, "Aqua\n"),
            supervisor=supervisor,
            python_bin=Path("/opt/root/bin/python3.12"),
            uid=501,
        )
    assert supervisor.calls == []

    unit_path = install_root(
        cfg,
        platform="darwin",
        environ={},
        run_subprocess=_manager_runner(0, "Aqua\n"),
        supervisor=supervisor,
        python_bin=Path("/opt/root/bin/python3.12"),
        uid=501,
    )
    assert unit_path == cfg.agents_dir / f"{root_plist_label('mini')}.plist"
    assert S_IMODE(unit_path.stat().st_mode) == 0o600
    assert plistlib.loads(unit_path.read_bytes())["LimitLoadToSessionType"] == "Aqua"
    assert root_unit_status(cfg, platform="darwin", supervisor=supervisor, uid=501).state is (
        ServiceState.RUNNING
    )

    removed = uninstall_root(cfg, platform="darwin", supervisor=supervisor, uid=501)
    assert removed == unit_path
    assert not unit_path.exists()
    assert root_unit_status(cfg, platform="darwin", supervisor=supervisor, uid=501).state is (
        ServiceState.NOT_LOADED
    )


class _SlowExitLaunchd:
    """A loaded job whose process outlives `bootout`; bootstrap fails while it is still there."""

    def __init__(self) -> None:
        self.polls_until_exit = 3
        self.booted_out = False
        self.bootstrapped = False

    def __call__(
        self,
        args: Sequence[str],
        _env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        del cwd, operation
        match list(args)[:2]:
            case ["launchctl", "print"]:
                gone = self.booted_out and self.polls_until_exit <= 0
                return (113, "") if gone else (0, "\tstate = running\n\tpid = 7\n")
            case ["launchctl", "bootout"]:
                self.booted_out = True
            case ["kill", "-0"]:
                self.polls_until_exit -= 1
                return (0, "") if self.polls_until_exit > 0 else (1, "No such process")
            case ["launchctl", "bootstrap"]:
                if not self.booted_out or self.polls_until_exit > 0:
                    return 5, "Bootstrap failed: 5: Input/output error"
                self.bootstrapped = True
            case _:
                pass
        return 0, ""


def test_reinstall_over_a_running_root_waits_for_the_old_process(tmp_path: Path) -> None:
    launchd = _SlowExitLaunchd()
    waits: list[float] = []

    _ = install_root(
        _config(tmp_path),
        platform="darwin",
        environ={},
        run_subprocess=_manager_runner(0, "Aqua\n"),
        supervisor=LaunchdSupervisor(launchd, waits.append, lambda: sum(waits)),
        python_bin=Path("/opt/root/bin/python3.12"),
        uid=501,
    )

    assert launchd.bootstrapped
    assert waits


def test_render_root_plist_preserves_symlinked_parent_and_rejects_relative(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    rel_dir = cfg.host_home / "releases" / "rel-1" / ".venv" / "bin"
    rel_dir.mkdir(parents=True)
    real_py = rel_dir / "python"
    _ = real_py.write_text("", encoding="utf-8")
    current = cfg.host_home / "current"
    current.symlink_to(cfg.host_home / "releases" / "rel-1")

    raw = render_root_plist(cfg, python_bin=current / ".venv" / "bin" / "python")
    parsed = _PLIST_DICT.validate_python(plistlib.loads(raw))
    prog_args = TypeAdapter(list[str]).validate_python(parsed["ProgramArguments"])
    assert prog_args[0] == str(current / ".venv" / "bin" / "python")

    with pytest.raises(ValueError, match="absolute path"):
        _ = render_root_plist(cfg, python_bin=Path("relative/python"))


def test_render_root_units_support_rust_binary_and_validate_args(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    rel_rust = cfg.host_home / "releases" / "rel-1" / "rust-bin"
    rel_rust.mkdir(parents=True)
    real_bin = rel_rust / RUST_ROOT_BINARY
    _ = real_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    real_bin.chmod(0o755)
    current = cfg.host_home / "current"
    current.symlink_to(cfg.host_home / "releases" / "rel-1")

    expected = current / "rust-bin" / RUST_ROOT_BINARY
    assert staged_rust_root_binary(cfg.host_home) == expected

    plist_raw = render_root_plist(cfg, root_bin=expected)
    parsed = _PLIST_DICT.validate_python(plistlib.loads(plist_raw))
    assert parsed["LimitLoadToSessionType"] == "Aqua"
    assert parsed["ProgramArguments"] == [str(expected), "--host-home", str(cfg.host_home)]
    assert parsed["WorkingDirectory"] == str(cfg.host_home)
    assert not (
        set(_ENV_DICT.validate_python(parsed["EnvironmentVariables"])) & FORBIDDEN_ENV_NAMES
    )

    systemd_unit = render_root_systemd_unit(cfg, root_bin=expected)
    assert f"ExecStart={expected} --host-home {cfg.host_home}" in systemd_unit
    assert "-m meiva_meta_harness.host_root" not in systemd_unit

    real_bin.chmod(0o644)
    assert staged_rust_root_binary(cfg.host_home) is None

    with pytest.raises(ValueError, match="not both"):
        _ = render_root_plist(cfg, python_bin=Path("/opt/py"), root_bin=expected)
    with pytest.raises(ValueError, match="must be provided"):
        _ = render_root_plist(cfg)
    with pytest.raises(ValueError, match="absolute path"):
        _ = render_root_plist(cfg, root_bin=Path("rust-bin/meiva-host-root"))


@pytest.mark.parametrize("package", ["meiva_meta_harness", "mmhr"])
def test_a_python_root_is_installed_under_the_package_of_its_release(
    tmp_path: Path, package: str
) -> None:
    cfg = _config(tmp_path)
    venv = cfg.host_home / "releases" / "rel-1" / ".venv"
    (venv / "lib/python3.12/site-packages" / package).mkdir(parents=True)
    current = cfg.host_home / "current"
    current.symlink_to(cfg.host_home / "releases" / "rel-1")

    unit = render_root_systemd_unit(cfg, python_bin=current / ".venv/bin/python")

    assert f"/current/.venv/bin/python -I -B -m {package}.host_root --host-home " in unit


def test_a_proxy_url_reaches_the_systemd_root_as_it_is_in_host_json(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    proxy = 'http://user:p%40ss"\\@proxy.invalid:8080'
    cfg = replace(cfg, deploy=cfg.deploy.model_copy(update={"env": {"HTTPS_PROXY": proxy}}))
    unit = render_root_systemd_unit(cfg, root_bin=Path("/current/rust-bin/meiva-host-root"))
    # In a quoted assignment, systemd reads `%%` as `%` and takes the character after a backslash.
    escaped = 'http://user:p%%40ss\\"\\\\@proxy.invalid:8080'
    assert f'Environment="HTTPS_PROXY={escaped}"' in unit.splitlines()


def _install_root_unit(cfg: RootConfig, arguments: list[str]) -> None:
    cfg.agents_dir.mkdir(parents=True, exist_ok=True)
    unit = cfg.agents_dir / f"{root_plist_label(cfg.node)}.plist"
    _ = unit.write_bytes(plistlib.dumps({"ProgramArguments": arguments}))


def test_a_root_that_the_release_could_not_start_again_refuses_it(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    old, new = tmp_path / "old", tmp_path / "new"
    (old / "meiva_meta_harness").mkdir(parents=True)
    (new / "mmhr").mkdir(parents=True)
    require_restartable_root(cfg, new)

    _install_root_unit(cfg, ["/py", "-I", "-B", "-m", "meiva_meta_harness.host_root"])
    require_restartable_root(cfg, old)
    with pytest.raises(RuntimeError, match="Run `meiva root install`"):
        require_restartable_root(cfg, new)

    _install_root_unit(cfg, ["/current/rust-bin/meiva-host-root", "--host-home", "/host"])
    require_restartable_root(cfg, new)
    require_restartable_root(cfg, old)
