"""macOS Aqua LaunchAgent and Linux systemd --user installer for `meiva-root`."""

from __future__ import annotations

import os
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from base.host.env.process_lifecycle import INTERACTIVE_UNIT_KEYS, DeployOperation, ProcessKind
from base.host.env.processes import ProcessHomes, process_environment
from base.host.system.launchd import render_unit_plist
from base.native_process.stop_timing import STOP_UNIT_GRACE_S
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessStatus,
    ProcessSupervisor,
    ServiceRef,
    UnitSpec,
)
from meiva_meta_harness.host_deploy import (
    RUST_BIN_DIR,
    HostLayout,
    SubprocessRunner,
)

from .config import RootConfig, root_plist_label, root_systemd_unit_name

RUST_ROOT_BINARY: Final[str] = "meiva-host-root"

ROOT_UNIT_LIFECYCLE: Mapping[str, object] = {
    "LimitLoadToSessionType": "Aqua",
    "KeepAlive": True,
    "RunAtLoad": True,
    "ThrottleInterval": 5,
    "ExitTimeOut": int(STOP_UNIT_GRACE_S),
    **INTERACTIVE_UNIT_KEYS,
}


def _normalize_binary_path(binary: Path, *, name: str) -> Path:
    if not binary.is_absolute():
        raise ValueError(f"{name} must be an absolute path: {binary}")
    return Path(os.path.normpath(str(binary)))


def staged_rust_root_binary(host_home: Path) -> Path | None:
    """Return `<host_home>/current/rust-bin/meiva-host-root` when staged and executable."""
    candidate = HostLayout(host_home).current_link / RUST_BIN_DIR / RUST_ROOT_BINARY
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    return None


def root_unit_path(config: RootConfig, *, platform: str) -> Path:
    """Return the installed LaunchAgent plist path (macOS) or systemd user unit path (Linux)."""
    if platform == "darwin":
        return config.agents_dir / f"{root_plist_label(config.node)}.plist"
    if platform == "linux":
        return (
            config.user_home / ".config" / "systemd" / "user" / root_systemd_unit_name(config.node)
        )
    raise ValueError(f"unsupported host platform {platform!r}: expected 'darwin' or 'linux'")


def check_aqua_gui_session(
    *,
    platform: str,
    environ: Mapping[str, str],
    run_subprocess: SubprocessRunner,
    command: str = "meiva root install",
) -> None:
    """Fail closed on macOS when installing outside an Aqua GUI session (e.g., over SSH)."""
    if platform != "darwin":
        return
    if environ.get("SSH_CONNECTION") or environ.get("SSH_TTY"):
        raise RuntimeError(
            f"Refusing `{command}` from an SSH session: SSH runs in macOS "
            "Background domain, which breaks Aqua GUI session and TCC attribution. "
            "Run it from Terminal inside the logged-in GUI session."
        )
    code, output = run_subprocess(
        ["launchctl", "managername"], None, operation=DeployOperation.PREFLIGHT
    )
    manager = output.strip()
    if code != 0 or manager != "Aqua":
        raise RuntimeError(
            f"Refusing `{command}` outside the macOS Aqua GUI session "
            f"(launchctl managername={manager or 'unavailable'!r}, exit={code}). "
            "Run it from Terminal inside the logged-in GUI session."
        )


def _program_arguments(
    config: RootConfig,
    *,
    root_bin: Path,
    bootstrap_python: Path | None,
) -> tuple[str, ...]:
    arguments = (
        str(_normalize_binary_path(root_bin, name="root_bin")),
        "--host-home",
        str(config.host_home),
    )
    if bootstrap_python is None:
        return arguments
    return (
        *arguments,
        "--bootstrap-python",
        str(_normalize_binary_path(bootstrap_python, name="bootstrap_python")),
    )


def _root_environment(config: RootConfig) -> dict[str, str]:
    homes = ProcessHomes(config.user_home, config.host_home, config.meiva_home)
    return process_environment(
        ProcessKind.DEPLOY,
        environ={**config.deploy.env, "PATH": config.deploy.extra_path},
        homes=homes,
    )


def render_root_plist(
    config: RootConfig,
    *,
    root_bin: Path,
    bootstrap_python: Path | None = None,
) -> bytes:
    """Render `meiva.root.<node>.plist` pinned to `LimitLoadToSessionType = Aqua`."""
    label = root_plist_label(config.node)
    logs_dir = config.host_home / "logs"
    return render_unit_plist(
        label=label,
        program_arguments=_program_arguments(
            config, root_bin=root_bin, bootstrap_python=bootstrap_python
        ),
        working_directory=config.host_home,
        stdout_path=logs_dir / "meiva-root.out.log",
        stderr_path=logs_dir / "meiva-root.err.log",
        environment=_root_environment(config),
        lifecycle=ROOT_UNIT_LIFECYCLE,
    )


def _require_single_line(fields: Mapping[str, str]) -> None:
    """systemd ends a line of a unit at each of these characters, and reads the rest as another."""
    for name, value in fields.items():
        if any(end in value for end in "\0\r\n"):
            raise ValueError(f"{name} must not contain a line break or NUL in a systemd unit")


def _systemd_environment(key: str, value: str) -> str:
    """One `Environment=` line. systemd expands `%` there, which a proxy URL has in its password."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'Environment="{key}={escaped}"'


def render_root_systemd_unit(
    config: RootConfig,
    *,
    root_bin: Path,
    bootstrap_python: Path | None = None,
) -> str:
    """Render the `systemd --user` unit file for a Linux node's `meiva-root` daemon."""
    arguments = _program_arguments(config, root_bin=root_bin, bootstrap_python=bootstrap_python)
    environment = _root_environment(config)
    _require_single_line(
        {
            "the host name": config.node,
            "the host home": str(config.host_home),
            "the root command": "".join(arguments),
            "a variable name": "".join(environment),
            **environment,
        }
    )
    exec_start = shlex.join(arguments)
    env_lines = "\n".join(
        _systemd_environment(key, value) for key, value in sorted(environment.items())
    )
    return (
        "[Unit]\n"
        f"Description=Meiva resident host supervisor ({config.node})\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={config.host_home}\n"
        f"ExecStart={exec_start}\n"
        f"{env_lines}\n"
        "Restart=always\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def install_root(
    config: RootConfig,
    *,
    platform: str,
    environ: Mapping[str, str],
    run_subprocess: SubprocessRunner,
    supervisor: ProcessSupervisor,
    root_bin: Path,
    bootstrap_python: Path | None = None,
    uid: int,
    allow_non_aqua: bool = False,
) -> Path:
    """Install and start the resident `meiva-root` supervisor unit."""
    if not allow_non_aqua:
        check_aqua_gui_session(platform=platform, environ=environ, run_subprocess=run_subprocess)
    path = root_unit_path(config, platform=platform)
    path.parent.mkdir(parents=True, exist_ok=True)
    (config.host_home / "logs").mkdir(parents=True, exist_ok=True)
    if platform == "darwin":
        content = render_root_plist(config, root_bin=root_bin, bootstrap_python=bootstrap_python)
        label = root_plist_label(config.node)
        mode = 0o600
    else:
        content = render_root_systemd_unit(
            config, root_bin=root_bin, bootstrap_python=bootstrap_python
        ).encode("utf-8")
        label = root_systemd_unit_name(config.node)
        mode = 0o644
    unit = UnitSpec(ServiceRef(label, uid), path, content, mode=mode)
    _ = supervisor.reload(unit)
    return path


def uninstall_root(
    config: RootConfig,
    *,
    platform: str,
    supervisor: ProcessSupervisor,
    uid: int,
) -> Path:
    """Remove the installed `meiva-root` unit definition and unload its service."""
    path = root_unit_path(config, platform=platform)
    label = (
        root_plist_label(config.node)
        if platform == "darwin"
        else root_systemd_unit_name(config.node)
    )
    supervisor.remove(ServiceRef(label, uid), unit_path=path)
    return path


def root_unit_status(
    config: RootConfig,
    *,
    platform: str,
    supervisor: ProcessSupervisor,
    uid: int,
) -> ProcessStatus:
    """Query the installed `meiva-root` unit's supervisor status."""
    label = (
        root_plist_label(config.node)
        if platform == "darwin"
        else root_systemd_unit_name(config.node)
    )
    return supervisor.status(ServiceRef(label, uid))


__all__ = [
    "ROOT_UNIT_LIFECYCLE",
    "RUST_ROOT_BINARY",
    "check_aqua_gui_session",
    "install_root",
    "render_root_plist",
    "render_root_systemd_unit",
    "root_unit_path",
    "root_unit_status",
    "staged_rust_root_binary",
    "uninstall_root",
]
