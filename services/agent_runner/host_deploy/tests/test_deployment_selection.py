from __future__ import annotations

import inspect
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import pytest

from base.host.system.process_supervisor import ProcessSupervisor, ServiceRef
from services.agent_runner.host_deploy import (
    DeploymentMode,
    ImmutableOciRelease,
    LaunchdSupervisor,
    SystemdSupervisor,
    select_deployment,
)
from services.agent_runner.host_deploy.release_build import OCI_RELEASE_NOT_IMPLEMENTED

_SERVICE = ServiceRef("io.meiva.test", 501)
_OCI_METHODS = tuple(
    name
    for name, _ in inspect.getmembers(ImmutableOciRelease, inspect.isfunction)
    if not name.startswith("_")
)


def _run(
    args: Sequence[str], _env: dict[str, str] | None, /, *, cwd: Path | None = None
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
        ("darwin", DeploymentMode.OCI, ImmutableOciRelease),
        ("linux", DeploymentMode.OCI, ImmutableOciRelease),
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


def test_selected_stubs_fail_at_their_first_operation() -> None:
    systemd = _select("linux")
    assert isinstance(systemd, SystemdSupervisor)
    with pytest.raises(NotImplementedError, match="systemd supervision is not implemented yet"):
        _ = systemd.status(_SERVICE)

    oci = _select("linux", DeploymentMode.OCI)
    assert isinstance(oci, ImmutableOciRelease)
    with pytest.raises(NotImplementedError, match="immutable Docker OCI"):
        oci.activate(release_id="rel-1")


def _invoke_oci(release: ImmutableOciRelease, method: str) -> None:
    match method:
        case "build":
            _ = release.build(release_id="rel-1")
        case "activate":
            release.activate(release_id="rel-1")
        case _:
            pytest.fail(f"add OCI release method {method!r} to this test")


@pytest.mark.parametrize("method", _OCI_METHODS)
def test_oci_release_stub_raises_for_every_operation(method: str) -> None:
    release = ImmutableOciRelease()
    with pytest.raises(NotImplementedError) as raised:
        _invoke_oci(release, method)
    assert str(raised.value) == OCI_RELEASE_NOT_IMPLEMENTED
