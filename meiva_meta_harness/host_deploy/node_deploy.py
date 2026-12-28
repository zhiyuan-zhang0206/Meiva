from __future__ import annotations

import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from base.host.env.process_lifecycle import DeployOperation, ProcessKind
from base.host.env.processes import ProcessHomes, process_environment

from .config import LocalDeployConfig, refused_fields
from .contracts import HostLayout, SubprocessRunner
from .host_units import HostUnits
from .release_package import release_package


def preflight_script(package: str) -> str:
    """What the staged interpreter runs to import a release whose top-level package is `package`."""
    return (
        "import pathlib, sys; "
        f"from {package}.fleet.config import read_fleet_bootstrap as read_bootstrap_config; "
        f"import {package}.deploy_tools.composition.host_runtime; "
        f"import {package}.browser_http.external_mcp.router; "
        "read_bootstrap_config(pathlib.Path(sys.argv[2]), home=pathlib.Path(sys.argv[1]))"
    )


_NO_UNITS: Final[str] = (
    "{release} does not say which services it runs ({why}). A release older than the meiva-root "
    "that would start it cannot: see 'Manual recovery' in docs/conventions/runbook.md"
)


def run_backend_preflight(
    *,
    venv_python: Path,
    release_dir: Path,
    home: Path,
    config_path: Path,
    user_home: Path,
    meiva_home: Path,
    path_env: str,
    run_subprocess: SubprocessRunner,
    network: Mapping[str, str] | None = None,
) -> None:
    resolved_release = release_dir.resolve()
    env = process_environment(
        ProcessKind.DEPLOY_CHILD,
        environ={**os.environ, **(network or {}), "PATH": path_env},
        homes=ProcessHomes(user_home.resolve(), home.resolve(), meiva_home.resolve()),
    )
    code, output = run_subprocess(
        [
            str(venv_python),
            "-I",
            "-B",
            "-X",
            "utf8",
            "-c",
            preflight_script(release_package(resolved_release)),
            str(home.resolve()),
            str(config_path.resolve()),
        ],
        env,
        cwd=resolved_release,
        operation=DeployOperation.PREFLIGHT,
    )
    if code != 0:
        raise RuntimeError(f"Release preflight failed (exit={code}): {output.strip()}")


def render_host_units(
    release_dir: Path,
    *,
    homes: ProcessHomes,
    path_env: str,
    network: Mapping[str, str],
    run_subprocess: SubprocessRunner,
) -> HostUnits:
    """Have `release_dir` check `host.json` and make its units from it. Changes nothing."""
    release = release_dir.resolve()
    staging = HostLayout(homes.host_home).deploy_staging_dir
    staging.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".units-", dir=staging) as scratch:
        out = Path(scratch) / "units.json"
        code, output = run_subprocess(
            [
                str(release / ".venv" / "bin" / "python"),
                "-I",
                "-B",
                "-X",
                "utf8",
                "-m",
                f"{release_package(release)}.deploy_tools",
                "host",
                "preflight",
                "--home",
                str(homes.host_home),
                "--out",
                str(out),
            ],
            process_environment(
                ProcessKind.DEPLOY_CHILD,
                environ={**os.environ, **network, "PATH": path_env},
                homes=ProcessHomes(homes.user_home, homes.host_home, Path(scratch) / "meiva"),
            ),
            cwd=release,
            operation=DeployOperation.PREFLIGHT,
        )
        if code != 0:
            lines = [line for line in output.strip().splitlines() if line.strip()]
            raise RuntimeError(f"host preflight failed: {lines[-1] if lines else f'exit={code}'}")
        try:
            units = HostUnits.model_validate_json(out.read_bytes())
        except OSError:
            raise RuntimeError(_NO_UNITS.format(release=release.name, why="no answer")) from None
        except ValidationError as error:
            why = refused_fields(error)
            raise RuntimeError(_NO_UNITS.format(release=release.name, why=why)) from None
        units.require_of_home(homes.host_home)
        return units


def run_harness_preflight(
    candidate: Path,
    sha: str,
    *,
    homes: ProcessHomes,
    config: LocalDeployConfig,
    run_subprocess: SubprocessRunner,
) -> None:
    """Start the installed Meiva Harness once and require it to report the release's own commit."""
    code, output = run_subprocess(
        [str(candidate), "--version"],
        process_environment(
            ProcessKind.DEPLOY_CHILD,
            environ={**os.environ, **config.env, "PATH": config.extra_path},
            homes=homes,
        ),
        cwd=candidate.parents[1],
        operation=DeployOperation.PREFLIGHT,
    )
    if code or output.strip() != f"Meiva Harness ARP 2 ({sha})":
        raise ValueError(f"MH version preflight failed: {output.strip()}")
