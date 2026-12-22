"""Install one immutable Meiva Harness release and publish it locally."""

import shutil
from pathlib import Path

from pydantic import TypeAdapter

from base.host.env.process_lifecycle import DeployOperation
from base.host.env.processes import ProcessHomes
from base.native_process.loaded_commit import read_release_record
from base.paths import harness_root
from meiva_meta_harness.agent_host.invocation.host_runtime.config import read_bootstrap_config
from meiva_meta_harness.host_deploy import GitSha, install_unit_venv, run_harness_preflight
from meiva_meta_harness.host_deploy.contracts import SubprocessRunner
from meiva_meta_harness.host_deploy.fs_ops import atomic_symlink

_COMMIT: TypeAdapter[str] = TypeAdapter(GitSha)


def _check_source(source: Path, sha: str, run: SubprocessRunner) -> None:
    record = read_release_record(source)
    if record is not None:
        actual = record.commit
    else:
        code, output = run(
            ["git", "rev-parse", "HEAD"], None, cwd=source, operation=DeployOperation.GIT
        )
        if code:
            raise ValueError(f"Cannot determine the build source SHA: {output.strip()}")
        actual = output.strip()
        code, output = run(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            None,
            cwd=source,
            operation=DeployOperation.GIT,
        )
        if code or output.strip():
            raise ValueError("Meiva Harness install requires a clean source tree")
    if actual != sha:
        raise ValueError(f"Build source commit {actual} != {sha}")


def install_harness(
    *,
    source: Path,
    sha: str,
    host_home: Path,
    user_home: Path,
    run: SubprocessRunner,
) -> Path:
    """Publish the MH release after its wheel installs and reports the expected commit."""
    if not source.is_absolute() or not host_home.is_absolute():
        raise ValueError("Meiva Harness install requires absolute source and Host home paths")
    sha = _COMMIT.validate_python(sha)
    host_home = host_home.resolve()
    _check_source(source, sha, run)
    config_path = host_home / "host.json"
    host = read_bootstrap_config(config_path, home=host_home)
    deploy = host.deploy
    if deploy is None:
        raise ValueError("MH install requires host.json deploy configuration")
    homes = ProcessHomes(user_home, host_home, deploy.meiva_home_for(user_home=user_home))
    root = harness_root(homes.meiva_home)
    current = root / "current"
    selected = current / "bin/meiva-harness"
    if host.meiva_harness_executable != selected:
        raise ValueError(f"host.json meiva_harness_executable must be {selected}")
    release = root / "releases" / sha
    candidate = release / "bin/meiva-harness"
    created = current.resolve() != release.resolve()
    if created:
        release.mkdir(parents=True, mode=0o700)
    try:
        if created:
            _ = install_unit_venv(
                source=source,
                release_dir=release,
                unit="meiva-harness",
                config=deploy,
                homes=homes,
                run=run,
                expected_sha=sha,
            )
            atomic_symlink(candidate, Path("../.venv/bin/meiva-harness"))
        run_harness_preflight(candidate, sha, homes=homes, config=deploy, run_subprocess=run)
    except Exception:
        if created:
            shutil.rmtree(release)
        raise
    if created:
        atomic_symlink(current, release)
    return release
