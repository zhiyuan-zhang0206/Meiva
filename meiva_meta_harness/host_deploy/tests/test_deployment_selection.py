from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import cast

import pytest

from base.host.env.process_lifecycle import DeployOperation
from meiva_meta_harness.host.system.process_supervisor import ProcessSupervisor, ServiceRef
from meiva_meta_harness.host_deploy import (
    DeploymentMode,
    ImmutableOciRelease,
    LaunchdSupervisor,
    SystemdSupervisor,
    select_deployment,
)
from meiva_meta_harness.host_deploy.release_build import OCI_RELEASE_NOT_IMPLEMENTED

_SERVICE = ServiceRef("io.meiva.test", 501)


def _run(
    args: Sequence[str],
    _env: dict[str, str] | None,
    /,
    *,
    cwd: Path | None = None,
    operation: DeployOperation = DeployOperation.PREFLIGHT,
) -> tuple[int, str]:
    del args, cwd
    return 0, ""


def _sleep(seconds: float) -> None:
    del seconds


def _monotonic() -> float:
    return 0.0


def _select(
    platform: str,
    mode: DeploymentMode = DeploymentMode.PROCESS,
) -> ProcessSupervisor | ImmutableOciRelease:
    return select_deployment(
        platform=platform,
        mode=mode,
        run_subprocess=_run,
        sleep=_sleep,
        monotonic=_monotonic,
    )


@pytest.mark.parametrize(
    ("platform", "mode", "expected"),
    [
        ("darwin", DeploymentMode.PROCESS, LaunchdSupervisor),
        ("linux", DeploymentMode.PROCESS, SystemdSupervisor),
    ],
)
def test_select_deployment_maps_each_platform_and_mode(
    platform: str,
    mode: DeploymentMode,
    expected: type[ProcessSupervisor | ImmutableOciRelease],
) -> None:
    assert type(_select(platform, mode)) is expected


@pytest.mark.parametrize("platform", ["win32", "freebsd", ""])
def test_select_deployment_rejects_unknown_platform(platform: str) -> None:
    with pytest.raises(ValueError, match="unsupported host platform"):
        _ = _select(platform)


def test_select_deployment_rejects_unknown_mode() -> None:
    with pytest.raises(ValueError, match="DeploymentMode"):
        _ = _select("darwin", cast(DeploymentMode, "container"))


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_select_deployment_rejects_reserved_oci_mode_loudly(platform: str) -> None:
    with pytest.raises(NotImplementedError) as raised:
        _ = _select(platform, DeploymentMode.OCI)
    assert str(raised.value) == OCI_RELEASE_NOT_IMPLEMENTED


def test_selected_stubs_fail_at_their_first_operation() -> None:
    systemd = _select("linux")
    assert isinstance(systemd, SystemdSupervisor)
    with pytest.raises(NotImplementedError, match="systemd supervision is not implemented yet"):
        _ = systemd.status(_SERVICE)
