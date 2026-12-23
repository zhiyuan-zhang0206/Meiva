from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from base.host.env.process_lifecycle import DeployOperation
from meiva_meta_harness.host.system.process_supervisor import ProcessSupervisor
from meiva_meta_harness.host_deploy import (
    DeploymentMode,
    ImmutableOciRelease,
    LaunchdSupervisor,
    SystemdSupervisor,
    select_deployment,
)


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


def test_select_deployment_rejects_unknown_platform() -> None:
    with pytest.raises(ValueError, match="unsupported host platform"):
        _ = _select("win32")
