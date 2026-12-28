"""Select the deployment implementation from explicit platform and mode inputs."""

from __future__ import annotations

from typing import Literal, overload

from meiva_meta_harness.host.system.process_supervisor import ProcessSupervisor
from meiva_meta_harness.host.system.systemd_supervisor import SystemdSupervisor

from .contracts import DeploymentMode, Monotonic, Sleep, SubprocessRunner
from .launchd import LaunchdSupervisor
from .release_build import ImmutableOciRelease


@overload
def select_deployment(
    platform: str,
    *,
    mode: Literal[DeploymentMode.PROCESS] = DeploymentMode.PROCESS,
    run_subprocess: SubprocessRunner,
    sleep: Sleep,
    monotonic: Monotonic,
) -> ProcessSupervisor: ...


@overload
def select_deployment(
    platform: str,
    *,
    mode: Literal[DeploymentMode.OCI],
    run_subprocess: SubprocessRunner,
    sleep: Sleep,
    monotonic: Monotonic,
) -> ImmutableOciRelease: ...


def select_deployment(
    platform: str,
    *,
    mode: DeploymentMode | str = DeploymentMode.PROCESS,
    run_subprocess: SubprocessRunner,
    sleep: Sleep,
    monotonic: Monotonic,
) -> ProcessSupervisor | ImmutableOciRelease:
    """Select the host deployment implementation from explicit platform and mode inputs.

    `darwin` selects `LaunchdSupervisor`; `linux` selects the reserved `SystemdSupervisor` stub;
    `DeploymentMode.OCI` selects the reserved immutable OCI release-mode stub, which raises
    `NotImplementedError` on either platform. Selecting a stub never falls back to launchd.
    """
    if platform not in ("darwin", "linux"):
        raise ValueError(f"unsupported host platform {platform!r}: expected 'darwin' or 'linux'")
    resolved_mode = DeploymentMode(mode)
    if resolved_mode is DeploymentMode.OCI:
        return ImmutableOciRelease()
    if platform == "darwin":
        return LaunchdSupervisor(
            run_subprocess=run_subprocess,
            sleep=sleep,
            monotonic=monotonic,
        )
    return SystemdSupervisor()
